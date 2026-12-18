//! Native EasyTrader login — same hops as `collector/auth.py` + `collector/login.py`.
//!
//! Flow:
//!   1. PKCE S256 GET/POST `login.emofid.com/Login` (no auto-follow)
//!   2. Follow `Location` until `code=`
//!   3. POST `/connect/token` authorization_code
//!   4. GET `/connect/userinfo`
//!   5. POST `/easy/api/account/same-login` then GET `/easy/api/startsession`
//!
//! Does not read Python `data/sessions/`. Credentials come from `BROKER_USER` /
//! `BROKER_PASS` (optional env-file load at runtime). Never log those values.

use crate::auth::{SessionCache, DEFAULT_ORIGIN, DEFAULT_REFERER};
use crate::probe::MTS_BASE;
use crate::transport::{Response, Transport, TransportError};
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

pub const LOGIN_HOST: &str = "https://login.emofid.com";
pub const TOKEN_ENDPOINT: &str = "https://login.emofid.com/connect/token";
pub const USERINFO_ENDPOINT: &str = "https://login.emofid.com/connect/userinfo";
pub const AUTHORIZE_PATH: &str = "/connect/authorize/callback";
pub const REDIRECT_URI: &str = "https://d.easytrader.ir/auth-callback";
pub const CLIENT_ID: &str = "easy_pkce";
pub const PKCE_SCOPE: &str = "easy2_api mts_api openid profile login_delegation-api";
pub const ROPC_SCOPE: &str = "easy2_api mts_api openid profile offline_access";
pub const SAME_LOGIN_PATH: &str = "/easy/api/account/same-login";
pub const STARTSESSION_PATH: &str = "/easy/api/startsession";
pub const MOBILE_ORIGIN: &str = "https://m.easytrader.ir";
/// Session file used when the CLI is not given `--save` / `--token-cache`.
/// Under the user's state directory, never `/tmp` (shared and often wiped).
/// `/var/lib/sarkhati/session.json` when `HOME` is unset or empty.
pub fn default_session_path() -> PathBuf {
    match std::env::var_os("HOME") {
        Some(home) if !home.is_empty() => {
            PathBuf::from(home).join(".local/state/sarkhati/session.json")
        }
        _ => PathBuf::from("/var/lib/sarkhati/session.json"),
    }
}
pub const APP_BUILD_NO: &str = "47997";
pub const PLATFORM_INFO: &str =
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36";

const HTML_ACCEPT: &str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8";
const LOGIN_TIMEOUT_MS: i64 = 20_000;

#[derive(Clone)]
pub struct BrokerCreds {
    pub username: String,
    pub password: String,
}

impl std::fmt::Debug for BrokerCreds {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("BrokerCreds")
            .field("username", &"<redacted>")
            .field("password", &"<redacted>")
            .field("user_len", &self.username.len())
            .field("pass_len", &self.password.len())
            .finish()
    }
}

impl BrokerCreds {
    pub fn is_set(&self) -> bool {
        !self.username.is_empty() && !self.password.is_empty()
    }
}

#[derive(Debug)]
pub struct LoginError {
    pub message: String,
}

impl std::fmt::Display for LoginError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.message)
    }
}

impl std::error::Error for LoginError {}

impl From<TransportError> for LoginError {
    fn from(e: TransportError) -> Self {
        LoginError {
            message: format!("login transport: {e}"),
        }
    }
}

impl From<std::io::Error> for LoginError {
    fn from(e: std::io::Error) -> Self {
        LoginError {
            message: format!("login io: {e}"),
        }
    }
}

#[derive(Clone)]
pub struct LoginResult {
    pub session: SessionCache,
    pub expires_in: u64,
    pub device_uuid: String,
    pub user_type: Option<String>,
    pub two_factor: Option<Value>,
    pub same_login_status: Option<u32>,
    pub startsession_status: Option<u32>,
    pub grant_type: String,
    pub source: String,
    /// True when cookies live on this Transport's jar (do not also send Cookie).
    pub cookies_in_jar: bool,
}

impl std::fmt::Debug for LoginResult {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LoginResult")
            .field("expires_in", &self.expires_in)
            .field("cookie_n", &self.session.cookies.len())
            .field("device_uuid_prefix", &self.device_uuid.chars().take(8).collect::<String>())
            .field("user_type", &self.user_type)
            .field("same_login_status", &self.same_login_status)
            .field("startsession_status", &self.startsession_status)
            .field("grant_type", &self.grant_type)
            .finish()
    }
}

/// Load `BROKER_USER` / `BROKER_PASS`. Optional env file (python-dotenv override=True).
pub fn load_broker_creds(env_file: Option<&Path>) -> Result<BrokerCreds, LoginError> {
    if let Some(path) = env_file {
        apply_env_file(path)?;
    } else if let Some(path) = discover_env_file() {
        apply_env_file(&path)?;
    }
    let username = std::env::var("BROKER_USER").unwrap_or_default();
    let password = std::env::var("BROKER_PASS").unwrap_or_default();
    let creds = BrokerCreds { username, password };
    if !creds.is_set() {
        return Err(LoginError {
            message: "BROKER_USER and BROKER_PASS must be set (env or --env-file)".into(),
        });
    }
    Ok(creds)
}

fn discover_env_file() -> Option<PathBuf> {
    if let Ok(p) = std::env::var("SARKHATI_ENV") {
        let path = PathBuf::from(p);
        if path.is_file() {
            return Some(path);
        }
    }
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../.env");
    let candidates = [
        PathBuf::from("../.env"),
        PathBuf::from(".env"),
        manifest,
    ];
    candidates.into_iter().find(|p| p.is_file())
}

fn read_env_pairs(path: &Path) -> Result<Vec<(String, String)>, LoginError> {
    let text = fs::read_to_string(path).map_err(|_| LoginError {
        message: format!("env file not readable: {}", path.display()),
    })?;
    let mut pairs = Vec::new();
    for raw in text.lines() {
        let mut line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some(rest) = line.strip_prefix("export ") {
            line = rest.trim();
        }
        let Some((k, v)) = line.split_once('=') else {
            continue;
        };
        let key = k.trim();
        if key.is_empty() {
            continue;
        }
        let mut val = v.trim().to_string();
        if val.len() >= 2
            && ((val.starts_with('"') && val.ends_with('"'))
                || (val.starts_with('\'') && val.ends_with('\'')))
        {
            val = val[1..val.len() - 1].to_string();
        }
        pairs.push((key.to_string(), val));
    }
    Ok(pairs)
}

pub fn apply_env_file(path: &Path) -> Result<(), LoginError> {
    for (key, val) in read_env_pairs(path)? {
        std::env::set_var(key, val);
    }
    Ok(())
}

/// Last value of `key` in the env file, without touching the process environment.
pub fn env_file_var(path: &Path, key: &str) -> Result<Option<String>, LoginError> {
    Ok(read_env_pairs(path)?
        .into_iter()
        .rev()
        .find(|(k, _)| k == key)
        .map(|(_, v)| v))
}

pub fn pkce_pair() -> (String, String) {
    let verifier = token_urlsafe(64);
    let digest = Sha256::digest(verifier.as_bytes());
    let challenge = URL_SAFE_NO_PAD.encode(digest);
    (verifier, challenge)
}

fn token_urlsafe(nbytes: usize) -> String {
    let mut buf = vec![0u8; nbytes];
    let _ = getrandom::getrandom(&mut buf);
    URL_SAFE_NO_PAD.encode(buf)
}

fn token_hex(nbytes: usize) -> String {
    let mut buf = vec![0u8; nbytes];
    let _ = getrandom::getrandom(&mut buf);
    buf.iter().map(|b| format!("{b:02x}")).collect()
}

pub fn new_device_uuid() -> String {
    let mut b = [0u8; 16];
    let _ = getrandom::getrandom(&mut b);
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    format!(
        "{:02x}{:02x}{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}",
        b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7], b[8], b[9], b[10], b[11], b[12], b[13], b[14], b[15]
    )
}

/// Python `urllib.parse.quote_plus` with empty safe set.
pub fn quote_plus(s: &str) -> String {
    let mut out = String::new();
    for b in s.as_bytes() {
        match *b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                out.push(*b as char);
            }
            b' ' => out.push('+'),
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}

pub fn form_encode(pairs: &[(&str, &str)]) -> String {
    pairs
        .iter()
        .map(|(k, v)| format!("{}={}", quote_plus(k), quote_plus(v)))
        .collect::<Vec<_>>()
        .join("&")
}

pub fn csrf_from_html(html: &str) -> Option<String> {
    let lower = html.to_ascii_lowercase();
    let needle = "__requestverificationtoken";
    let pos = lower.find(needle)?;
    let tag_start = html[..pos].rfind('<')?;
    let tag_end_rel = html[pos..].find('>')?;
    let tag = &html[tag_start..pos + tag_end_rel];
    attr_quoted(tag, "value")
}

fn attr_quoted(tag: &str, attr: &str) -> Option<String> {
    let lower = tag.to_ascii_lowercase();
    let key = format!("{attr}=");
    let i = lower.find(&key)?;
    let rest = &tag[i + key.len()..];
    let quote = rest.chars().next()?;
    if quote != '"' && quote != '\'' {
        return None;
    }
    let rest = &rest[1..];
    let end = rest.find(quote)?;
    Some(rest[..end].to_string())
}

pub fn code_from_url(url: &str) -> Option<String> {
    if url.is_empty() {
        return None;
    }
    let after_q = url.split_once('?')?.1;
    let query = after_q.split_once('#').map(|(a, _)| a).unwrap_or(after_q);
    for part in query.split('&') {
        let (k, v) = match part.split_once('=') {
            Some(kv) => kv,
            None => continue,
        };
        if k == "code" && !v.is_empty() {
            return Some(query_decode(v));
        }
    }
    None
}

fn query_decode(s: &str) -> String {
    let mut out = Vec::new();
    let b = s.as_bytes();
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b'%' if i + 2 < b.len() => {
                let hex = &s[i + 1..i + 3];
                if let Ok(v) = u8::from_str_radix(hex, 16) {
                    out.push(v);
                    i += 3;
                } else {
                    out.push(b[i]);
                    i += 1;
                }
            }
            c => {
                out.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

pub fn urljoin(base: &str, loc: &str) -> String {
    let loc = loc.trim();
    if loc.starts_with("http://") || loc.starts_with("https://") {
        return loc.to_string();
    }
    if loc.starts_with("//") {
        if let Some(scheme_end) = base.find("://") {
            return format!("{}:{loc}", &base[..scheme_end]);
        }
        return format!("https:{loc}");
    }
    if loc.starts_with('/') {
        if let Some(idx) = base.find("://") {
            let rest = &base[idx + 3..];
            let host_end = rest.find('/').map(|i| idx + 3 + i).unwrap_or(base.len());
            return format!("{}{loc}", &base[..host_end]);
        }
        return loc.to_string();
    }
    let slash = base.rfind('/').unwrap_or(0);
    if slash == 0 {
        format!("{base}/{loc}")
    } else {
        format!("{}/{loc}", &base[..slash])
    }
}

pub fn same_login_already_in(status: u32, body: &str) -> bool {
    status == 400 && body.to_ascii_lowercase().contains("already logged in")
}

fn clip_secret(text: &str, secret: &str, n: usize) -> String {
    let cleaned = if secret.is_empty() {
        text.to_string()
    } else {
        text.replace(secret, "<redacted>")
    };
    cleaned.chars().take(n).collect()
}

fn is_transient(resp: &Response) -> bool {
    let Some(err) = &resp.error else {
        return false;
    };
    let m = err.to_ascii_lowercase();
    [
        "timed out",
        "timeout",
        "connection reset",
        "recv failure",
        "curl 28",
        "(28)",
        "(35)",
        "(56)",
        "(7)",
        "curl 35",
        "curl 56",
        "curl 7",
    ]
    .iter()
    .any(|n| m.contains(n))
}

fn hop(
    tx: &mut Transport,
    method: &str,
    url: &str,
    headers: &[(&str, &str)],
    body: Option<&[u8]>,
    follow: bool,
) -> Result<Response, LoginError> {
    tx.set_timeout_ms(LOGIN_TIMEOUT_MS);
    let mut last_err = String::from("login hop failed");
    for i in 0..3 {
        let resp = tx.request_ex(method, url, headers, body, follow)?;
        if resp.error.is_none() {
            return Ok(resp);
        }
        last_err = resp.error.clone().unwrap_or_else(|| "curl error".into());
        if !is_transient(&resp) {
            break;
        }
        thread::sleep(Duration::from_millis(400 * (i as u64 + 1)));
    }
    Err(LoginError {
        message: format!("login hop {method} failed: {last_err}"),
    })
}

fn html_headers() -> Vec<(&'static str, &'static str)> {
    vec![
        ("Accept", HTML_ACCEPT),
        ("Upgrade-Insecure-Requests", "1"),
    ]
}

fn authorize_return_url(state: &str, challenge: &str) -> String {
    let q = form_encode(&[
        ("client_id", CLIENT_ID),
        ("redirect_uri", REDIRECT_URI),
        ("response_type", "code"),
        ("scope", PKCE_SCOPE),
        ("state", state),
        ("code_challenge", challenge),
        ("code_challenge_method", "S256"),
    ]);
    format!("{AUTHORIZE_PATH}?{q}")
}

fn login_page_url(return_url: &str) -> String {
    format!(
        "{LOGIN_HOST}/Login?{}",
        form_encode(&[("ReturnUrl", return_url)])
    )
}

fn acquire_token_pkce(tx: &mut Transport, creds: &BrokerCreds) -> Result<(String, u64, String), LoginError> {
    let (verifier, challenge) = pkce_pair();
    let state = token_hex(16);
    let return_url = authorize_return_url(&state, &challenge);
    let login_url = login_page_url(&return_url);
    let html_h = html_headers();

    let get = hop(tx, "GET", &login_url, &html_h, None, false)?;
    let html = get.text();
    let csrf = csrf_from_html(&html);
    let mut resp;
    let mut current = login_url.clone();
    if get.status_code == 200 && csrf.is_some() {
        let csrf = csrf.unwrap();
        let form = form_encode(&[
            ("Username", creds.username.as_str()),
            ("Password", creds.password.as_str()),
            ("__RequestVerificationToken", csrf.as_str()),
        ]);
        let post_headers = [
            ("Accept", HTML_ACCEPT),
            ("Upgrade-Insecure-Requests", "1"),
            ("Content-Type", "application/x-www-form-urlencoded"),
            ("Origin", LOGIN_HOST),
            ("Referer", login_url.as_str()),
        ];
        resp = hop(
            tx,
            "POST",
            &login_url,
            &post_headers,
            Some(form.as_bytes()),
            false,
        )?;
    } else if get.header("Location").is_some() {
        resp = get;
    } else {
        let html = get.text();
        let waf = html.to_ascii_lowercase().contains("<title>waf</title>");
        return Err(LoginError {
            message: format!(
                "PKCE login page failed [{}]: no antiforgery token (len={} waf={})",
                get.status_code,
                get.body.len(),
                waf
            ),
        });
    }

    let post_status = resp.status_code;
    let mut code: Option<String> = None;
    for _ in 0..10 {
        if !resp.url.is_empty() {
            current = resp.url.clone();
        }
        code = code_from_url(&current).or(code);
        if let Some(loc) = resp.header("Location").map(|s| s.to_string()) {
            let abs = urljoin(
                if current.starts_with("http") {
                    current.as_str()
                } else {
                    LOGIN_HOST
                },
                &loc,
            );
            code = code_from_url(&abs).or(code);
            if code.is_some() {
                break;
            }
            current = abs;
            resp = hop(tx, "GET", &current, &html_h, None, false)?;
            continue;
        }
        break;
    }

    let Some(code) = code else {
        return Err(LoginError {
            message: format!("PKCE login did not yield an auth code (POST /Login [{post_status}])"),
        });
    };

    let token_form = form_encode(&[
        ("grant_type", "authorization_code"),
        ("redirect_uri", REDIRECT_URI),
        ("code", code.as_str()),
        ("code_verifier", verifier.as_str()),
        ("client_id", CLIENT_ID),
    ]);
    let token_headers = [
        ("Content-Type", "application/x-www-form-urlencoded"),
        ("Accept", "application/json"),
        ("Origin", "https://d.easytrader.ir"),
        ("Referer", "https://d.easytrader.ir/"),
    ];
    let token_resp = hop(
        tx,
        "POST",
        TOKEN_ENDPOINT,
        &token_headers,
        Some(token_form.as_bytes()),
        true,
    )?;
    parse_token_json(&token_resp, creds, "pkce-password-api", "authorization_code")
}

fn acquire_token_ropc(tx: &mut Transport, creds: &BrokerCreds) -> Result<(String, u64, String), LoginError> {
    let form = form_encode(&[
        ("grant_type", "password"),
        ("username", creds.username.as_str()),
        ("password", creds.password.as_str()),
        ("client_id", CLIENT_ID),
        ("scope", ROPC_SCOPE),
    ]);
    let headers = [
        ("Content-Type", "application/x-www-form-urlencoded"),
        ("Accept", "application/json"),
        ("Origin", MOBILE_ORIGIN),
        ("Referer", "https://m.easytrader.ir/"),
    ];
    let resp = hop(
        tx,
        "POST",
        TOKEN_ENDPOINT,
        &headers,
        Some(form.as_bytes()),
        true,
    )?;
    parse_token_json(&resp, creds, "ropc", "password")
}

fn parse_token_json(
    resp: &Response,
    creds: &BrokerCreds,
    source: &str,
    grant_type: &str,
) -> Result<(String, u64, String), LoginError> {
    let text = resp.text();
    let payload: Value = serde_json::from_str(&text).map_err(|_| LoginError {
        message: format!(
            "token response not JSON [{}]: {}",
            resp.status_code,
            clip_secret(&text, &creds.password, 200)
        ),
    })?;
    if resp.status_code != 200 || !payload.is_object() {
        return Err(LoginError {
            message: format!(
                "token request failed [{}]: {}",
                resp.status_code,
                clip_secret(&payload.to_string(), &creds.password, 200)
            ),
        });
    }
    let access = payload
        .get("access_token")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .ok_or_else(|| LoginError {
            message: "token missing access_token".into(),
        })?;
    let expires_in = payload
        .get("expires_in")
        .and_then(|v| v.as_u64().or_else(|| v.as_i64().map(|n| n.max(0) as u64)))
        .unwrap_or(0);
    Ok((access.to_string(), expires_in, format!("{source}|{grant_type}")))
}

fn acquire_token(tx: &mut Transport, creds: &BrokerCreds) -> Result<(String, u64, String, String), LoginError> {
    match acquire_token_pkce(tx, creds) {
        Ok((token, exp, tag)) => {
            let (source, grant) = split_tag(&tag);
            Ok((token, exp, source, grant))
        }
        Err(pkce_err) => match acquire_token_ropc(tx, creds) {
            Ok((token, exp, tag)) => {
                let (source, grant) = split_tag(&tag);
                Ok((token, exp, source, grant))
            }
            Err(_) => Err(pkce_err),
        },
    }
}

fn split_tag(tag: &str) -> (String, String) {
    match tag.split_once('|') {
        Some((a, b)) => (a.to_string(), b.to_string()),
        None => (tag.to_string(), String::new()),
    }
}

fn now_unix_s() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Full login on one Transport (cookie jar survives reset). Same-login 400
/// "already logged in" is success, matching Python.
pub fn login(
    tx: &mut Transport,
    creds: &BrokerCreds,
    bootstrap_api: bool,
) -> Result<LoginResult, LoginError> {
    if !creds.is_set() {
        return Err(LoginError {
            message: "BROKER_USER / BROKER_PASS not set".into(),
        });
    }
    let (access_token, expires_in, source, grant_type) = acquire_token(tx, creds)?;
    let bearer = format!("Bearer {access_token}");
    let userinfo_headers = [
        ("Authorization", bearer.as_str()),
        ("Accept", "application/json"),
        ("Origin", MOBILE_ORIGIN),
        ("Referer", "https://m.easytrader.ir/"),
    ];
    let ui = hop(tx, "GET", USERINFO_ENDPOINT, &userinfo_headers, None, true)?;
    if !ui.ok() {
        return Err(LoginError {
            message: format!("userinfo failed [{}]", ui.status_code),
        });
    }
    let ui_json = ui.json().unwrap_or(json!({}));
    let user_type = ui_json
        .get("userType")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let two_factor = ui_json.get("two_factor_enabled").cloned();

    let device_uuid = new_device_uuid();
    let mut same_login_status = None;
    let mut startsession_status = None;
    if bootstrap_api {
        let same_body = json!({
            "uuid": device_uuid,
            "appBuildNo": APP_BUILD_NO,
            "width": 960,
            "height": 959,
            "devicePlatform": "unknown",
            "platformInfo": PLATFORM_INFO,
        });
        let same_raw = same_body.to_string();
        let same_url = format!("{MTS_BASE}{SAME_LOGIN_PATH}");
        let same_headers = [
            ("Accept", "application/json, text/plain, */*"),
            ("Authorization", bearer.as_str()),
            ("Content-Type", "application/json"),
            ("Origin", MOBILE_ORIGIN),
            ("Referer", "https://m.easytrader.ir/"),
        ];
        let same = hop(
            tx,
            "POST",
            &same_url,
            &same_headers,
            Some(same_raw.as_bytes()),
            true,
        )?;
        same_login_status = Some(same.status_code);
        let same_text = same.text();
        if !same.ok() && !same_login_already_in(same.status_code, &same_text) {
            return Err(LoginError {
                message: format!(
                    "same-login failed [{}]: {}",
                    same.status_code,
                    clip_secret(&same_text, &creds.password, 300)
                ),
            });
        }

        let start_url = format!("{MTS_BASE}{STARTSESSION_PATH}");
        let start_headers = [
            ("Accept", "application/json, text/plain, */*"),
            ("Authorization", bearer.as_str()),
            ("Origin", MOBILE_ORIGIN),
            ("Referer", "https://m.easytrader.ir/"),
        ];
        let start = hop(tx, "GET", &start_url, &start_headers, None, true)?;
        startsession_status = Some(start.status_code);
        if !start.ok() {
            return Err(LoginError {
                message: format!(
                    "startsession failed [{}]: {}",
                    start.status_code,
                    clip_secret(&start.text(), &creds.password, 300)
                ),
            });
        }
    }

    let obtained = now_unix_s();
    let expires_at = (obtained as u64).saturating_mul(1000) + expires_in.saturating_mul(1000);
    let cookies = tx.cookie_map();
    let session = SessionCache {
        access_token,
        expires_at,
        cookies,
        origin: DEFAULT_ORIGIN.to_string(),
        referer: DEFAULT_REFERER.to_string(),
    };
    Ok(LoginResult {
        session,
        expires_in,
        device_uuid,
        user_type,
        two_factor,
        same_login_status,
        startsession_status,
        grant_type,
        source,
        cookies_in_jar: true,
    })
}

/// Where `login` writes the session. `--token-cache` wins over `--save`, so
/// several accounts on one host each keep their own file. Without
/// `--token-cache` the `--save` path is used. The CLI default is
/// `default_session_path()` (outside `/tmp`).
pub fn login_session_path(save: PathBuf, token_cache: Option<PathBuf>) -> PathBuf {
    token_cache.unwrap_or(save)
}

pub fn write_session_file(path: &Path, result: &LoginResult) -> Result<(), LoginError> {
    let obtained = now_unix_s();
    let cookies = serde_json::Map::from_iter(
        result
            .session
            .cookies
            .iter()
            .map(|(k, v)| (k.clone(), Value::String(v.clone()))),
    );
    let doc = json!({
        "access_token": result.session.access_token,
        "expires_at": result.session.expires_at,
        "cookies": cookies,
        "tokens": { "access_token": result.session.access_token },
        "variables": {
            "expires_in": result.expires_in,
            "token_obtained_at": obtained,
            "device_uuid": result.device_uuid,
            "source": result.source,
            "grant_type": result.grant_type,
            "user_type": result.user_type,
        }
    });
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() && !parent.exists() {
            fs::create_dir_all(parent)?;
        }
    }
    fs::write(path, serde_json::to_vec(&doc).map_err(|e| LoginError {
        message: format!("session json: {e}"),
    })?)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o600))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn csrf_name_then_value() {
        let html = r#"<form><input name="__RequestVerificationToken" type="hidden" value="abc+def==" /></form>"#;
        assert_eq!(csrf_from_html(html).as_deref(), Some("abc+def=="));
    }

    #[test]
    fn csrf_value_then_name() {
        let html = r#"<input value='tok-xyz' name='__RequestVerificationToken'>"#;
        assert_eq!(csrf_from_html(html).as_deref(), Some("tok-xyz"));
    }

    #[test]
    fn code_from_callback_query() {
        let url = "https://d.easytrader.ir/auth-callback?code=AbC.123&state=zz";
        assert_eq!(code_from_url(url).as_deref(), Some("AbC.123"));
        assert!(code_from_url("https://d.easytrader.ir/auth-callback?state=zz").is_none());
    }

    #[test]
    fn pkce_s256_lengths() {
        let (v, c) = pkce_pair();
        assert!(!v.contains('='));
        assert!(!c.contains('='));
        assert_eq!(c.len(), 43);
        assert!(v.len() >= 43);
        let digest = Sha256::digest(v.as_bytes());
        assert_eq!(URL_SAFE_NO_PAD.encode(digest), c);
    }

    #[test]
    fn quote_plus_matches_python_urlencode() {
        assert_eq!(quote_plus("easy2_api mts_api"), "easy2_api+mts_api");
        assert_eq!(
            quote_plus("/connect/authorize/callback?x=1"),
            "%2Fconnect%2Fauthorize%2Fcallback%3Fx%3D1"
        );
    }

    #[test]
    fn urljoin_absolute_and_path() {
        assert_eq!(
            urljoin("https://login.emofid.com/Login", "https://d.easytrader.ir/auth-callback?code=1"),
            "https://d.easytrader.ir/auth-callback?code=1"
        );
        assert_eq!(
            urljoin("https://login.emofid.com/Login?x=1", "/connect/authorize/callback"),
            "https://login.emofid.com/connect/authorize/callback"
        );
    }

    #[test]
    fn already_logged_in_is_ok() {
        assert!(same_login_already_in(400, r#"{"message":"Already logged in"}"#));
        assert!(!same_login_already_in(400, "bad request"));
        assert!(!same_login_already_in(200, "already logged in"));
    }

    #[test]
    fn creds_debug_redacts() {
        let c = BrokerCreds {
            username: "secret-user".into(),
            password: "secret-pass".into(),
        };
        let d = format!("{c:?}");
        assert!(!d.contains("secret-user"), "{d}");
        assert!(!d.contains("secret-pass"), "{d}");
    }

    #[test]
    fn apply_env_file_sets_keys() {
        let dir = std::env::temp_dir();
        let path = dir.join(format!("sarkhati-login-test-{}", std::process::id()));
        fs::write(&path, "BROKER_USER=u1\nBROKER_PASS=\"p 2\"\n").unwrap();
        apply_env_file(&path).unwrap();
        assert_eq!(std::env::var("BROKER_USER").unwrap(), "u1");
        assert_eq!(std::env::var("BROKER_PASS").unwrap(), "p 2");
        let _ = fs::remove_file(&path);
        std::env::remove_var("BROKER_USER");
        std::env::remove_var("BROKER_PASS");
    }

    fn fake_result(token: &str) -> LoginResult {
        LoginResult {
            session: SessionCache {
                access_token: token.into(),
                expires_at: 9,
                ..Default::default()
            },
            expires_in: 12,
            device_uuid: "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee".into(),
            user_type: Some("x".into()),
            two_factor: None,
            same_login_status: Some(200),
            startsession_status: Some(200),
            grant_type: "authorization_code".into(),
            source: "pkce-password-api".into(),
            cookies_in_jar: true,
        }
    }

    #[test]
    fn token_cache_wins_over_save_and_default_leaves_tmp() {
        let save = default_session_path();
        assert!(
            !save.starts_with("/tmp"),
            "default session must not live under /tmp: {}",
            save.display()
        );
        assert_eq!(
            save.file_name().and_then(|s| s.to_str()),
            Some("session.json")
        );
        assert_eq!(login_session_path(save.clone(), None), save);
        let own = PathBuf::from("/var/lib/sarkhati/acct-a.json");
        assert_eq!(login_session_path(save, Some(own.clone())), own);
    }

    #[test]
    fn written_session_file_is_mode_600() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("session.json");
        write_session_file(&path, &fake_result("token-a")).unwrap();
        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
    }

    #[test]
    fn two_logins_with_two_token_caches_write_two_files() {
        let dir = tempfile::tempdir().unwrap();
        let default = dir.path().join("default-session.json");
        let a = login_session_path(default.clone(), Some(dir.path().join("acct-a.json")));
        let b = login_session_path(default.clone(), Some(dir.path().join("acct-b.json")));
        assert_ne!(a, b);
        write_session_file(&a, &fake_result("token-a")).unwrap();
        write_session_file(&b, &fake_result("token-b")).unwrap();
        assert!(a.is_file());
        assert!(b.is_file());
        assert!(!default.exists(), "default path must stay untouched");
        let ja: Value = serde_json::from_slice(&fs::read(&a).unwrap()).unwrap();
        let jb: Value = serde_json::from_slice(&fs::read(&b).unwrap()).unwrap();
        assert_eq!(ja["access_token"], "token-a");
        assert_eq!(jb["access_token"], "token-b");
    }

    /// Shared-parser refactor must keep the same dotenv semantics for keys we
    /// already ship in `.env` (export prefix, quotes, comments, blanks).
    #[test]
    fn offset_fix_apply_env_file_preserves_existing_keys() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(".env");
        fs::write(
            &path,
            "\n\
             # credentials\n\
             BROKER_USER=0000000000\n\
             BROKER_PASS=\"test-pass\"\n\
             export OIDC_CLIENT_ID=easy_pkce\n\
             OIDC_SCOPE=easy2_api mts_api openid\n\
             SARKHATI_IMPERSONATE=chrome\n\
             SARKHATI_PROXY=\n\
             # SARKHATI_OFFSET_MS=99\n\
             SARKHATI_OFFSET_MS=0\n\
             TARGET_URL=https://login.emofid.com/Login\n\
             ",
        )
        .unwrap();
        let pairs = read_env_pairs(&path).unwrap();
        assert_eq!(
            pairs,
            vec![
                ("BROKER_USER".into(), "0000000000".into()),
                ("BROKER_PASS".into(), "test-pass".into()),
                ("OIDC_CLIENT_ID".into(), "easy_pkce".into()),
                ("OIDC_SCOPE".into(), "easy2_api mts_api openid".into()),
                ("SARKHATI_IMPERSONATE".into(), "chrome".into()),
                ("SARKHATI_PROXY".into(), "".into()),
                ("SARKHATI_OFFSET_MS".into(), "0".into()),
                ("TARGET_URL".into(), "https://login.emofid.com/Login".into()),
            ]
        );
        assert_eq!(
            env_file_var(&path, "SARKHATI_OFFSET_MS").unwrap().as_deref(),
            Some("0")
        );
        assert_eq!(env_file_var(&path, "MISSING").unwrap(), None);

        let keys = [
            "BROKER_USER",
            "BROKER_PASS",
            "OIDC_CLIENT_ID",
            "OIDC_SCOPE",
            "SARKHATI_IMPERSONATE",
            "SARKHATI_PROXY",
            "SARKHATI_OFFSET_MS",
            "TARGET_URL",
        ];
        let old: Vec<_> = keys
            .iter()
            .map(|k| (*k, std::env::var(k).ok()))
            .collect();
        apply_env_file(&path).unwrap();
        assert_eq!(std::env::var("BROKER_USER").unwrap(), "0000000000");
        assert_eq!(std::env::var("BROKER_PASS").unwrap(), "test-pass");
        assert_eq!(std::env::var("OIDC_CLIENT_ID").unwrap(), "easy_pkce");
        assert_eq!(std::env::var("OIDC_SCOPE").unwrap(), "easy2_api mts_api openid");
        assert_eq!(std::env::var("SARKHATI_IMPERSONATE").unwrap(), "chrome");
        assert_eq!(std::env::var("SARKHATI_PROXY").unwrap(), "");
        assert_eq!(std::env::var("SARKHATI_OFFSET_MS").unwrap(), "0");
        assert_eq!(
            std::env::var("TARGET_URL").unwrap(),
            "https://login.emofid.com/Login"
        );
        for (k, prev) in old {
            match prev {
                Some(v) => std::env::set_var(k, v),
                None => std::env::remove_var(k),
            }
        }
    }

    #[test]
    fn login_result_debug_hides_token() {
        let r = LoginResult {
            session: SessionCache {
                access_token: "live-token-value".into(),
                expires_at: 9,
                ..Default::default()
            },
            expires_in: 12,
            device_uuid: "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee".into(),
            user_type: Some("x".into()),
            two_factor: None,
            same_login_status: Some(200),
            startsession_status: Some(200),
            grant_type: "authorization_code".into(),
            source: "pkce-password-api".into(),
            cookies_in_jar: true,
        };
        let d = format!("{r:?}");
        assert!(!d.contains("live-token-value"), "{d}");
    }
}

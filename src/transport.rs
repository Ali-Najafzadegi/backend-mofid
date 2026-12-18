//! One-connection libcurl-impersonate session (Python `collector.client.Transport`).
//!
//! Does not send broker orders. Phase 2 is WAF-grade TLS/H2 + keep-alive +
//! primed POST. `FIRE_EARLY_MS` stays 0.

use crate::clock::CurlTiming;
use crate::curl_ffi as ffi;
use crate::impersonate::{resolve_impersonate_target, DEFAULT_ALIAS};
use std::collections::HashMap;
use std::ffi::{CStr, CString};
use std::path::{Path, PathBuf};
use std::ptr;
use std::sync::Once;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

static GLOBAL: Once = Once::new();

fn ensure_global() {
    GLOBAL.call_once(|| {
        let rc = unsafe { ffi::curl_global_init(ffi::CURL_GLOBAL_DEFAULT) };
        if rc != 0 {
            panic!("curl_global_init failed: {rc}");
        }
    });
}

pub fn libcurl_version() -> String {
    ensure_global();
    unsafe {
        let p = ffi::curl_version();
        if p.is_null() {
            return String::new();
        }
        CStr::from_ptr(p).to_string_lossy().into_owned()
    }
}

#[derive(Debug)]
pub struct TransportError {
    pub code: i32,
    pub message: String,
}

impl std::fmt::Display for TransportError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "curl {} ({})", self.message, self.code)
    }
}

impl std::error::Error for TransportError {}

fn curl_err(code: i32) -> TransportError {
    let msg = unsafe {
        let p = ffi::curl_easy_strerror(code);
        if p.is_null() {
            format!("code {code}")
        } else {
            CStr::from_ptr(p).to_string_lossy().into_owned()
        }
    };
    TransportError { code, message: msg }
}

fn check(code: i32) -> Result<(), TransportError> {
    if code == 0 {
        Ok(())
    } else {
        Err(curl_err(code))
    }
}

fn default_ca_file() -> Option<CString> {
    for candidate in [
        std::env::var("SSL_CERT_FILE").ok(),
        std::env::var("CURL_CA_BUNDLE").ok(),
        Some("/etc/ssl/certs/ca-certificates.crt".into()),
    ]
    .into_iter()
    .flatten()
    {
        if Path::new(&candidate).is_file() {
            return CString::new(candidate).ok();
        }
    }
    None
}

#[derive(Debug, Clone)]
pub struct Response {
    pub status_code: u32,
    pub url: String,
    pub method: String,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
    pub duration_ms: f64,
    pub curl_timing: CurlTiming,
    pub error: Option<String>,
    /// libcurl `CURLINFO_NUM_CONNECTS`. 0 means the TCP/H2 session was reused.
    pub num_connects: i64,
}

impl Response {
    pub fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).into_owned()
    }

    pub fn ok(&self) -> bool {
        self.error.is_none() && (200..300).contains(&self.status_code)
    }

    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.as_str())
    }

    pub fn json(&self) -> Option<serde_json::Value> {
        serde_json::from_slice(&self.body).ok()
    }
}

struct Primed {
    url: String,
    method: String,
}

pub struct Transport {
    handle: *mut std::ffi::c_void,
    impersonate: String,
    timeout_ms: i64,
    verify: bool,
    cafile: Option<CString>,
    body: Vec<u8>,
    url: Option<CString>,
    custom: Option<CString>,
    accept_enc: CString,
    cookie_jar: CString,
    cookie_jar_path: PathBuf,
    cookie_flush: CString,
    follow: bool,
    header_list: *mut ffi::CurlSlist,
    write_buf: Vec<u8>,
    header_buf: Vec<u8>,
    error_buf: Vec<u8>,
    primed: Option<Primed>,
}

fn new_cookie_jar() -> (PathBuf, CString) {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let mut path = std::env::temp_dir();
    path.push(format!(
        "sarkhati-curl-{}-{nanos}.cookies",
        std::process::id()
    ));
    let c = CString::new(path.to_string_lossy().as_bytes()).expect("cookie jar path");
    (path, c)
}

// libcurl easy handle is documented as not Sync; we stay single-threaded.
unsafe impl Send for Transport {}

impl Transport {
    pub fn new() -> Result<Self, TransportError> {
        Self::with_impersonate(DEFAULT_ALIAS)
    }

    pub fn with_impersonate(alias: &str) -> Result<Self, TransportError> {
        ensure_global();
        let handle = unsafe { ffi::curl_easy_init() };
        if handle.is_null() {
            return Err(TransportError {
                code: -1,
                message: "curl_easy_init returned null".into(),
            });
        }
        let (cookie_jar_path, cookie_jar) = new_cookie_jar();
        Ok(Self {
            handle,
            impersonate: alias.to_string(),
            timeout_ms: 15_000,
            verify: true,
            cafile: default_ca_file(),
            body: Vec::new(),
            url: None,
            custom: None,
            accept_enc: CString::new("gzip, deflate, br, zstd").unwrap(),
            cookie_jar,
            cookie_jar_path,
            cookie_flush: CString::new("FLUSH").unwrap(),
            follow: true,
            header_list: ptr::null_mut(),
            write_buf: Vec::new(),
            header_buf: Vec::new(),
            error_buf: vec![0u8; ffi::CURL_ERROR_SIZE],
            primed: None,
        })
    }

    pub fn impersonate_alias(&self) -> &str {
        &self.impersonate
    }

    pub fn impersonate_target(&self) -> &str {
        resolve_impersonate_target(&self.impersonate)
    }

    pub fn set_timeout_ms(&mut self, timeout_ms: i64) {
        self.timeout_ms = timeout_ms.max(0);
    }

    pub fn set_verify(&mut self, verify: bool) {
        self.verify = verify;
    }

    pub fn set_follow_location(&mut self, follow: bool) {
        self.follow = follow;
    }

    /// Netscape-style cookies currently in the jar (names/values only).
    pub fn cookie_map(&mut self) -> HashMap<String, String> {
        let mut from_handle = HashMap::new();
        let mut slist: *mut ffi::CurlSlist = ptr::null_mut();
        let rc = unsafe {
            ffi::curl_easy_getinfo(
                self.handle,
                ffi::CURLINFO_COOKIELIST,
                &mut slist as *mut *mut ffi::CurlSlist,
            )
        };
        if rc == 0 && !slist.is_null() {
            let mut cur = slist;
            while !cur.is_null() {
                unsafe {
                    if !(*cur).data.is_null() {
                        let line = CStr::from_ptr((*cur).data).to_string_lossy();
                        merge_cookie_line(&mut from_handle, &line);
                    }
                    cur = (*cur).next;
                }
            }
            unsafe {
                ffi::curl_slist_free_all(slist);
            }
        }
        if !from_handle.is_empty() {
            return from_handle;
        }
        std::fs::read_to_string(&self.cookie_jar_path)
            .map(|text| parse_netscape_cookies(&text))
            .unwrap_or_default()
    }

    fn flush_cookies(&mut self) {
        unsafe {
            let _ = ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_COOKIELIST,
                self.cookie_flush.as_ptr(),
            );
        }
    }

    pub fn is_fire_primed(&self) -> bool {
        self.primed.is_some()
    }

    pub fn clear_primed_fire(&mut self) {
        self.primed = None;
        self.reset_handle();
    }

    fn reset_handle(&mut self) {
        unsafe {
            ffi::curl_easy_reset(self.handle);
            if !self.header_list.is_null() {
                ffi::curl_slist_free_all(self.header_list);
                self.header_list = ptr::null_mut();
            }
        }
        self.body.clear();
        self.url = None;
        self.custom = None;
        self.write_buf.clear();
        self.header_buf.clear();
        self.error_buf = vec![0u8; ffi::CURL_ERROR_SIZE];
    }

    fn apply_common(
        &mut self,
        method: &str,
        url: &str,
        headers: &[(&str, &str)],
        body: Option<&[u8]>,
    ) -> Result<(), TransportError> {
        let target = CString::new(self.impersonate_target()).unwrap();
        unsafe {
            check(ffi::curl_easy_impersonate(self.handle, target.as_ptr(), 1))?;
        }

        let method_u = method.to_ascii_uppercase();
        if method_u == "POST" {
            unsafe {
                check(ffi::curl_easy_setopt(
                    self.handle,
                    ffi::CURLOPT_POST,
                    1 as ffi::c_long,
                ))?;
            }
        } else if method_u == "GET" {
            unsafe {
                check(ffi::curl_easy_setopt(
                    self.handle,
                    ffi::CURLOPT_HTTPGET,
                    1 as ffi::c_long,
                ))?;
            }
        } else {
            let c = CString::new(method_u.clone()).unwrap();
            unsafe {
                check(ffi::curl_easy_setopt(
                    self.handle,
                    ffi::CURLOPT_CUSTOMREQUEST,
                    c.as_ptr(),
                ))?;
            }
            self.custom = Some(c);
        }

        let url_c = CString::new(url).map_err(|_| TransportError {
            code: -1,
            message: "url contains NUL".into(),
        })?;
        unsafe {
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_URL,
                url_c.as_ptr(),
            ))?;
        }
        self.url = Some(url_c);

        self.body = body.unwrap_or(b"").to_vec();
        if method_u == "POST" || method_u == "PUT" || method_u == "PATCH" || !self.body.is_empty()
        {
            unsafe {
                check(ffi::curl_easy_setopt(
                    self.handle,
                    ffi::CURLOPT_POSTFIELDS,
                    self.body.as_ptr(),
                ))?;
                check(ffi::curl_easy_setopt(
                    self.handle,
                    ffi::CURLOPT_POSTFIELDSIZE,
                    self.body.len() as ffi::c_long,
                ))?;
            }
        }

        if !self.header_list.is_null() {
            unsafe {
                ffi::curl_slist_free_all(self.header_list);
            }
            self.header_list = ptr::null_mut();
        }
        // Disable 100-continue without sending an empty Expect header.
        // `Expect;` (semicolon) is a curl_cffi Python shorthand; as a raw slist
        // entry libcurl transmits `Expect:`, and Mofid's WAF returns a 5 KiB
        // `<title>WAF</title>` page. `Expect:` with no value strips it.
        let mut lines: Vec<CString> = vec![CString::new("Expect:").unwrap()];
        for (k, v) in headers {
            lines.push(CString::new(format!("{k}: {v}")).map_err(|_| TransportError {
                code: -1,
                message: "header contains NUL".into(),
            })?);
        }
        for line in &lines {
            let new_list = unsafe { ffi::curl_slist_append(self.header_list, line.as_ptr()) };
            if new_list.is_null() {
                return Err(TransportError {
                    code: -1,
                    message: "curl_slist_append failed".into(),
                });
            }
            self.header_list = new_list;
        }
        // CStrings must live until perform — leak into self via header_list owned
        // strings (curl copies). Dropping `lines` after append is OK.
        drop(lines);
        unsafe {
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_HTTPHEADER,
                self.header_list,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_ACCEPT_ENCODING,
                self.accept_enc.as_ptr(),
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_COOKIEFILE,
                self.cookie_jar.as_ptr(),
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_COOKIEJAR,
                self.cookie_jar.as_ptr(),
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_TIMEOUT_MS,
                self.timeout_ms as ffi::c_long,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_FOLLOWLOCATION,
                if self.follow { 1 } else { 0 } as ffi::c_long,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_MAXREDIRS,
                if self.follow { 30 } else { 0 } as ffi::c_long,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_NOSIGNAL,
                1 as ffi::c_long,
            ))?;
            let verify = if self.verify { 1 } else { 0 };
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_SSL_VERIFYPEER,
                verify as ffi::c_long,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_SSL_VERIFYHOST,
                if self.verify { 2 } else { 0 } as ffi::c_long,
            ))?;
            if let Some(ca) = &self.cafile {
                check(ffi::curl_easy_setopt(
                    self.handle,
                    ffi::CURLOPT_CAINFO,
                    ca.as_ptr(),
                ))?;
                check(ffi::curl_easy_setopt(
                    self.handle,
                    ffi::CURLOPT_PROXY_CAINFO,
                    ca.as_ptr(),
                ))?;
            }
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_ERRORBUFFER,
                self.error_buf.as_mut_ptr(),
            ))?;

            self.write_buf.clear();
            self.header_buf.clear();
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_WRITEFUNCTION,
                ffi::write_cb as *mut std::ffi::c_void,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_WRITEDATA,
                &mut self.write_buf as *mut Vec<u8>,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_HEADERFUNCTION,
                ffi::write_cb as *mut std::ffi::c_void,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_HEADERDATA,
                &mut self.header_buf as *mut Vec<u8>,
            ))?;

            // After impersonate, matching CURL_TCP_OPTIONS.
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_TCP_NODELAY,
                ffi::TCP_NODELAY,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_TCP_KEEPALIVE,
                ffi::TCP_KEEPALIVE,
            ))?;
            check(ffi::curl_easy_setopt(
                self.handle,
                ffi::CURLOPT_TCP_KEEPIDLE,
                ffi::TCP_KEEPIDLE,
            ))?;
        }
        Ok(())
    }

    pub fn request(
        &mut self,
        method: &str,
        url: &str,
        headers: &[(&str, &str)],
        body: Option<&[u8]>,
    ) -> Result<Response, TransportError> {
        self.request_ex(method, url, headers, body, true)
    }

    /// One hop. `follow=false` is required for PKCE (capture `Location` / `code=`).
    pub fn request_ex(
        &mut self,
        method: &str,
        url: &str,
        headers: &[(&str, &str)],
        body: Option<&[u8]>,
        follow: bool,
    ) -> Result<Response, TransportError> {
        if self.primed.is_some() {
            self.clear_primed_fire();
        }
        self.follow = follow;
        self.reset_handle();
        self.apply_common(method, url, headers, body)?;
        self.perform_now(method, url)
    }

    pub fn get(&mut self, url: &str, token: &str) -> Result<Response, TransportError> {
        let bearer = format!("Bearer {token}");
        self.request("GET", url, &[("Authorization", bearer.as_str())], None)
    }

    pub fn get_session(
        &mut self,
        url: &str,
        session: &crate::auth::SessionCache,
    ) -> Result<Response, TransportError> {
        let headers = session.request_headers();
        let refs: Vec<(&str, &str)> = headers.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
        self.request("GET", url, &refs, None)
    }

    pub fn prime_fire_post(
        &mut self,
        url: &str,
        headers: &[(&str, &str)],
        body: &[u8],
    ) -> Result<(), TransportError> {
        self.follow = true;
        self.reset_handle();
        self.apply_common("POST", url, headers, Some(body))?;
        self.primed = Some(Primed {
            url: url.to_string(),
            method: "POST".into(),
        });
        Ok(())
    }

    pub fn perform_primed_fire(&mut self, body: Option<&[u8]>) -> Result<Response, TransportError> {
        let primed = self.primed.take().ok_or(TransportError {
            code: -1,
            message: "perform_primed_fire called without prime_fire_post".into(),
        })?;
        if let Some(b) = body {
            self.body = b.to_vec();
            unsafe {
                check(ffi::curl_easy_setopt(
                    self.handle,
                    ffi::CURLOPT_POSTFIELDS,
                    self.body.as_ptr(),
                ))?;
                check(ffi::curl_easy_setopt(
                    self.handle,
                    ffi::CURLOPT_POSTFIELDSIZE,
                    self.body.len() as ffi::c_long,
                ))?;
            }
        }
        let result = self.perform_now(&primed.method, &primed.url);
        self.reset_handle();
        result
    }

    fn perform_now(&mut self, method: &str, url: &str) -> Result<Response, TransportError> {
        let t0 = Instant::now();
        let rc = unsafe { ffi::curl_easy_perform(self.handle) };
        let duration_ms = t0.elapsed().as_secs_f64() * 1000.0;
        let effective = effective_url(self.handle, url);
        if rc != 0 {
            let extra = CStr::from_bytes_until_nul(&self.error_buf)
                .ok()
                .map(|s| s.to_string_lossy().into_owned())
                .filter(|s| !s.is_empty());
            let mut err = curl_err(rc);
            if let Some(e) = extra {
                err.message = format!("{} ({})", err.message, e);
            }
            self.flush_cookies();
            return Ok(Response {
                status_code: 0,
                url: effective,
                method: method.to_ascii_uppercase(),
                headers: Vec::new(),
                body: std::mem::take(&mut self.write_buf),
                duration_ms,
                curl_timing: timings_from_handle(self.handle, duration_ms),
                error: Some(format!("{}: {}", std::any::type_name::<TransportError>(), err)),
                num_connects: num_connects_from_handle(self.handle),
            });
        }
        let mut status: ffi::c_long = 0;
        unsafe {
            let _ = ffi::curl_easy_getinfo(
                self.handle,
                ffi::CURLINFO_RESPONSE_CODE,
                &mut status as *mut ffi::c_long,
            );
        }
        self.flush_cookies();
        Ok(Response {
            status_code: status as u32,
            url: effective,
            method: method.to_ascii_uppercase(),
            headers: parse_header_block(&self.header_buf),
            body: std::mem::take(&mut self.write_buf),
            duration_ms,
            curl_timing: timings_from_handle(self.handle, duration_ms),
            error: None,
            num_connects: num_connects_from_handle(self.handle),
        })
    }
}

impl Drop for Transport {
    fn drop(&mut self) {
        unsafe {
            if !self.header_list.is_null() {
                ffi::curl_slist_free_all(self.header_list);
            }
            if !self.handle.is_null() {
                ffi::curl_easy_cleanup(self.handle);
            }
        }
        let _ = std::fs::remove_file(&self.cookie_jar_path);
    }
}

fn num_connects_from_handle(handle: *mut std::ffi::c_void) -> i64 {
    let mut n: ffi::c_long = -1;
    let rc = unsafe {
        ffi::curl_easy_getinfo(handle, ffi::CURLINFO_NUM_CONNECTS, &mut n as *mut ffi::c_long)
    };
    if rc == 0 {
        n as i64
    } else {
        -1
    }
}

fn effective_url(handle: *mut std::ffi::c_void, fallback: &str) -> String {
    let mut p: *mut ffi::c_char = ptr::null_mut();
    let rc = unsafe {
        ffi::curl_easy_getinfo(handle, ffi::CURLINFO_EFFECTIVE_URL, &mut p as *mut *mut ffi::c_char)
    };
    if rc == 0 && !p.is_null() {
        let s = unsafe { CStr::from_ptr(p) }.to_string_lossy().into_owned();
        if !s.is_empty() {
            return s;
        }
    }
    fallback.to_string()
}

pub(crate) fn parse_netscape_cookies(text: &str) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for line in text.lines() {
        merge_cookie_line(&mut map, line);
    }
    map
}

fn merge_cookie_line(map: &mut HashMap<String, String>, line: &str) {
    let mut line = line.trim();
    if line.is_empty() {
        return;
    }
    if let Some(rest) = line.strip_prefix("#HttpOnly_") {
        line = rest;
    } else if line.starts_with('#') {
        return;
    }
    let parts: Vec<&str> = line.split('\t').collect();
    if parts.len() < 7 {
        return;
    }
    let name = parts[5];
    let value = parts[6..].join("\t");
    if !name.is_empty() {
        map.insert(name.to_string(), value);
    }
}

fn getinfo_off_t(handle: *mut std::ffi::c_void, info: i32) -> Option<i64> {
    let mut v: i64 = 0;
    let rc = unsafe { ffi::curl_easy_getinfo(handle, info, &mut v as *mut i64) };
    if rc == 0 {
        Some(v)
    } else {
        None
    }
}

fn us_to_ms(us: i64) -> f64 {
    // curl TIME_T is microseconds; curl_cffi divides by 1000 and rounds to 3dp.
    ((us as f64 / 1000.0) * 1000.0).round() / 1000.0
}

/// TIME_T values are microseconds, same as curl_cffi `response.infos`.
pub fn curl_timing_from_time_t_us(
    namelookup: i64,
    connect: i64,
    appconnect: i64,
    pretransfer: i64,
    starttransfer: i64,
    total: i64,
) -> CurlTiming {
    CurlTiming {
        namelookup_ms: Some(us_to_ms(namelookup)),
        connect_ms: Some(us_to_ms(connect)),
        appconnect_ms: Some(us_to_ms(appconnect)),
        pretransfer_ms: Some(us_to_ms(pretransfer)),
        starttransfer_ms: Some(us_to_ms(starttransfer)),
        total_ms: Some(us_to_ms(total)),
    }
}

fn timings_from_handle(handle: *mut std::ffi::c_void, fallback_ms: f64) -> CurlTiming {
    let tot = getinfo_off_t(handle, ffi::CURLINFO_TOTAL_TIME_T);
    if tot.is_none() {
        return CurlTiming {
            namelookup_ms: None,
            connect_ms: None,
            appconnect_ms: None,
            pretransfer_ms: None,
            starttransfer_ms: None,
            total_ms: Some(((fallback_ms) * 1000.0).round() / 1000.0),
        };
    }
    curl_timing_from_time_t_us(
        getinfo_off_t(handle, ffi::CURLINFO_NAMELOOKUP_TIME_T).unwrap_or(0),
        getinfo_off_t(handle, ffi::CURLINFO_CONNECT_TIME_T).unwrap_or(0),
        getinfo_off_t(handle, ffi::CURLINFO_APPCONNECT_TIME_T).unwrap_or(0),
        getinfo_off_t(handle, ffi::CURLINFO_PRETRANSFER_TIME_T).unwrap_or(0),
        getinfo_off_t(handle, ffi::CURLINFO_STARTTRANSFER_TIME_T).unwrap_or(0),
        tot.unwrap_or(0),
    )
}

fn parse_header_block(raw: &[u8]) -> Vec<(String, String)> {
    let text = String::from_utf8_lossy(raw);
    let mut out = Vec::new();
    for line in text.split("\r\n") {
        if line.is_empty() || line.starts_with("HTTP/") {
            continue;
        }
        if let Some((k, v)) = line.split_once(':') {
            out.push((k.trim().to_string(), v.trim().to_string()));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn time_t_us_to_ms_matches_python() {
        let t = curl_timing_from_time_t_us(1200, 4500, 18000, 19000, 875000, 890000);
        assert_eq!(t.namelookup_ms, Some(1.2));
        assert_eq!(t.connect_ms, Some(4.5));
        assert_eq!(t.appconnect_ms, Some(18.0));
        assert_eq!(t.pretransfer_ms, Some(19.0));
        assert_eq!(t.starttransfer_ms, Some(875.0));
        assert_eq!(t.total_ms, Some(890.0));
    }

    #[test]
    fn expect_disable_uses_colon_not_semicolon() {
        // `Expect;` is sent as an empty header and trips Mofid WAF.
        let src = include_str!("transport.rs");
        assert!(src.contains("\"Expect:\""));
        assert!(!src.contains("\"Expect;\""));
    }

    #[test]
    fn tcp_option_values_match_curl_cffi() {
        assert_eq!(ffi::CURLOPT_TCP_NODELAY, 121);
        assert_eq!(ffi::CURLOPT_TCP_KEEPALIVE, 213);
        assert_eq!(ffi::CURLOPT_TCP_KEEPIDLE, 214);
        assert_eq!(ffi::TCP_KEEPIDLE, 30);
        assert_eq!(ffi::CURLOPT_COOKIEJAR, 10082);
        assert_eq!(ffi::CURLOPT_COOKIELIST, 10135);
        assert_eq!(ffi::CURLINFO_COOKIELIST, 0x400002);
        assert_eq!(ffi::CURLINFO_NUM_CONNECTS, 0x200000 + 55);
    }

    #[test]
    fn netscape_cookie_file_parses_httponly() {
        let text = "\
# Netscape HTTP Cookie File
#HttpOnly_.easytrader.ir\tTRUE\t/\tTRUE\t0\tsid\tabc
login.emofid.com\tFALSE\t/\tTRUE\t0\t.AspNetCore.Antiforgery\tx+y==\n";
        let map = parse_netscape_cookies(text);
        assert_eq!(map.get("sid").map(String::as_str), Some("abc"));
        assert_eq!(
            map.get(".AspNetCore.Antiforgery").map(String::as_str),
            Some("x+y==")
        );
    }

    #[test]
    fn response_header_is_case_insensitive() {
        let r = Response {
            status_code: 302,
            url: "https://login.emofid.com/Login".into(),
            method: "GET".into(),
            headers: vec![("Location".into(), "https://d.easytrader.ir/auth-callback?code=abc".into())],
            body: Vec::new(),
            duration_ms: 0.0,
            curl_timing: CurlTiming {
                namelookup_ms: None,
                connect_ms: None,
                appconnect_ms: None,
                pretransfer_ms: None,
                starttransfer_ms: None,
                total_ms: None,
            },
            error: None,
            num_connects: 0,
        };
        assert_eq!(
            r.header("location"),
            Some("https://d.easytrader.ir/auth-callback?code=abc")
        );
    }
}

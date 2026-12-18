//! Loopback HTTP/2 server for the book experiments. Binds 127.0.0.1 only.
//! Writes a local CA certificate (public) so it can be added to the system store.
//! The server private key stays in memory.

use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use bytes::Bytes;
use http::{Request, Response};
use rcgen::{
    BasicConstraints, CertificateParams, DistinguishedName, DnType, ExtendedKeyUsagePurpose, IsCa,
    KeyPair, KeyUsagePurpose, SanType,
};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use rustls::ServerConfig;
use tokio::net::TcpListener;
use tokio_rustls::TlsAcceptor;

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

fn now_us() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_micros() as i64)
        .unwrap_or(0)
}

/// Unset keeps the historical 50 ms headers + 100 ms body split.
/// Set replaces that split with one sleep of N ms after the request body is read,
/// then the full response is written.
fn answer_hold_ms() -> Option<u64> {
    let raw = std::env::var("LOOPBACK_ANSWER_HOLD_MS").ok()?;
    raw.parse().ok()
}

struct StreamGuard(Arc<AtomicUsize>);

impl Drop for StreamGuard {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

fn note(log: &Mutex<std::fs::File>, row: serde_json::Value) {
    use std::io::Write;
    if let Ok(mut f) = log.lock() {
        let _ = writeln!(f, "{row}");
        let _ = f.flush();
    }
}

fn certs(ca_path: &std::path::Path) -> (Vec<CertificateDer<'static>>, PrivateKeyDer<'static>) {
    let ca_key = KeyPair::generate().expect("ca key");
    let mut ca_params = CertificateParams::default();
    ca_params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
    ca_params.key_usages = vec![KeyUsagePurpose::KeyCertSign, KeyUsagePurpose::CrlSign];
    let mut ca_dn = DistinguishedName::new();
    ca_dn.push(DnType::CommonName, "sarkhati loopback ca");
    ca_params.distinguished_name = ca_dn;
    let ca = rcgen::CertifiedIssuer::self_signed(ca_params, ca_key).expect("ca");
    std::fs::write(ca_path, ca.pem()).expect("write ca");

    let leaf_key = KeyPair::generate().expect("leaf key");
    let mut leaf = CertificateParams::default();
    leaf.subject_alt_names = vec![
        SanType::IpAddress(std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST)),
        SanType::DnsName("localhost".try_into().expect("localhost")),
    ];
    leaf.key_usages = vec![KeyUsagePurpose::DigitalSignature];
    leaf.extended_key_usages = vec![ExtendedKeyUsagePurpose::ServerAuth];
    leaf.use_authority_key_identifier_extension = true;
    let mut leaf_dn = DistinguishedName::new();
    leaf_dn.push(DnType::CommonName, "127.0.0.1");
    leaf.distinguished_name = leaf_dn;
    let leaf_cert = leaf.signed_by(&leaf_key, &ca).expect("leaf");
    let chain = vec![
        CertificateDer::from(leaf_cert.der().to_vec()),
        CertificateDer::from(ca.der().to_vec()),
    ];
    let key = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(leaf_key.serialize_der()));
    (chain, key)
}

fn env_flag(name: &str) -> bool {
    std::env::var(name).ok().as_deref() == Some("1")
}

fn env_i64(name: &str, default: i64) -> i64 {
    std::env::var(name)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
}

/// ISINs quoted in a marketdata query or a symbols/some body.
fn isins_in(body: &[u8]) -> Vec<String> {
    let text = String::from_utf8_lossy(body);
    let mut out = Vec::new();
    let bytes = text.as_bytes();
    let mut i = 0;
    while i + 8 < bytes.len() {
        if bytes[i..].starts_with(b"IRO") {
            let start = i;
            let mut end = start;
            while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
                end += 1;
            }
            if end - start >= 8 {
                let isin = text[start..end].to_string();
                if !out.contains(&isin) {
                    out.push(isin);
                }
            }
            i = end;
            continue;
        }
        i += 1;
    }
    out
}

fn symbol_isin(body: &[u8]) -> String {
    let Ok(value) = serde_json::from_slice::<serde_json::Value>(body) else {
        return String::new();
    };
    value
        .get("order")
        .and_then(|order| order.get("symbolIsin"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string()
}

fn echo_market(body: &[u8]) -> Vec<u8> {
    let isins = isins_in(body);
    let price = env_i64("LOOPBACK_PRICE", 1000);
    if isins == ["IRO1TEST0001"] && std::env::var("LOOPBACK_PRICE").is_err() {
        return br#"{"data":{"marketData":[{"symbolIsin":"IRO1TEST0001","symbolName":"LAB","highAllowedPrice":1000,"lowAllowedPrice":1000}]}}"#.to_vec();
    }
    let rows: Vec<String> = isins
        .iter()
        .map(|isin| {
            let name = if isin == "IRO1TEST0001" { "LAB" } else { isin.as_str() };
            format!(
                r#"{{"symbolIsin":"{isin}","symbolName":"{name}","highAllowedPrice":{price},"lowAllowedPrice":{price}}}"#
            )
        })
        .collect();
    format!(r#"{{"data":{{"marketData":[{}]}}}}"#, rows.join(",")).into_bytes()
}

fn echo_symbols(body: &[u8]) -> Vec<u8> {
    let isins = isins_in(body);
    let volume = env_i64("LOOPBACK_VOLUME", 100000);
    if isins == ["IRO1TEST0001"] && std::env::var("LOOPBACK_VOLUME").is_err() {
        return br#"{"symbols":[{"symbolIsin":"IRO1TEST0001","symbolName":"LAB","maxValidBuyVolume":100000}]}"#.to_vec();
    }
    let rows: Vec<String> = isins
        .iter()
        .map(|isin| {
            let name = if isin == "IRO1TEST0001" { "LAB" } else { isin.as_str() };
            format!(
                r#"{{"symbolIsin":"{isin}","symbolName":"{name}","maxValidBuyVolume":{volume}}}"#
            )
        })
        .collect();
    format!(r#"{{"symbols":[{}]}}"#, rows.join(",")).into_bytes()
}

struct EvalClock {
    first: Option<i64>,
    last: Option<i64>,
    unique: u64,
    steps: std::collections::HashMap<String, usize>,
}

fn decide_order(isin: &str) -> (u16, Vec<u8>, String) {
    static CLOCK: std::sync::OnceLock<Mutex<EvalClock>> = std::sync::OnceLock::new();
    let clock = CLOCK.get_or_init(|| {
        Mutex::new(EvalClock {
            first: None,
            last: None,
            unique: 0,
            steps: std::collections::HashMap::new(),
        })
    });
    let mut clock = clock.lock().expect("clock");
    let evaluated = now_ms();
    if clock.first.is_none() {
        clock.first = Some(evaluated);
    }
    let interval = env_i64("LOOPBACK_INTERVAL_MS", 0);
    if interval > 0 {
        if let Some(last) = clock.last {
            if evaluated - last < interval {
                clock.last = Some(evaluated);
                let body = br#"{"isSuccessful":false,"omsError":"13021 OrderIntervalError"}"#;
                return (200, body.to_vec(), String::new());
            }
        }
        clock.last = Some(evaluated);
    }
    let accept_after = env_i64("LOOPBACK_ACCEPT_AFTER_MS", -1);
    if accept_after >= 0 {
        let first = clock.first.unwrap_or(evaluated);
        if evaluated - first < accept_after {
            let body = br#"{"isSuccessful":false,"omsError":"11000 GroupStateNotAllowError"}"#;
            return (200, body.to_vec(), String::new());
        }
    }
    let scripted = std::env::var("LOOPBACK_ISIN_KINDS").unwrap_or_default();
    if let Some(kind) = scripted_kind(&scripted, isin, &mut clock.steps) {
        return kind;
    }
    let order_id = if env_flag("LOOPBACK_UNIQUE_IDS") {
        clock.unique += 1;
        format!("LAB-{}", clock.unique)
    } else {
        "LAB".to_string()
    };
    let body = format!(r#"{{"isSuccessful":true,"id":"{order_id}"}}"#);
    (200, body.into_bytes(), order_id)
}

fn scripted_kind(
    spec: &str,
    isin: &str,
    steps: &mut std::collections::HashMap<String, usize>,
) -> Option<(u16, Vec<u8>, String)> {
    if spec.is_empty() {
        return None;
    }
    for part in spec.split(';') {
        let Some((name, kinds)) = part.split_once(':') else {
            continue;
        };
        if name != isin {
            continue;
        }
        let kinds: Vec<&str> = kinds.split(',').filter(|k| !k.is_empty()).collect();
        if kinds.is_empty() {
            return None;
        }
        let i = steps.get(isin).copied().unwrap_or(0);
        steps.insert(isin.to_string(), i + 1);
        let step = (i + 1) as u64;
        let kind = kinds[i.min(kinds.len() - 1)];
        let (status, body) = match kind {
            "11000" => (
                200u16,
                br#"{"isSuccessful":false,"omsError":"11000 GroupStateNotAllowError"}"#.to_vec(),
            ),
            "7002" => (
                200,
                br#"{"isSuccessful":false,"omsError":{"code":"7002","message":"MoneyBalance"}}"#
                    .to_vec(),
            ),
            "13021" => (
                200,
                br#"{"isSuccessful":false,"omsError":"13021 OrderIntervalError"}"#.to_vec(),
            ),
            _ => {
                let id = format!("LAB-{step}");
                (200, format!(r#"{{"isSuccessful":true,"id":"{id}"}}"#).into_bytes())
            }
        };
        return Some((status, body, if kind == "ok" { format!("LAB-{step}") } else { String::new() }));
    }
    None
}

fn payload(method: &str, path: &str, body: &[u8]) -> (u16, Vec<u8>, bool) {
    let path_only = path.split('?').next().unwrap_or(path);
    if path_only == "/health" {
        return (200, b"{}".to_vec(), false);
    }
    if path_only == "/easy/api/money" {
        if let Ok(bp) = std::env::var("LOOPBACK_BUYING_POWER") {
            let body = format!(r#"{{"buyPowerT0":{bp},"buyPowerT1":0,"buyPowerT2":0}}"#);
            return (200, body.into_bytes(), false);
        }
        let body = br#"{"buyPowerT0":100000000,"buyPowerT1":0,"buyPowerT2":0}"#;
        return (200, body.to_vec(), false);
    }
    if path_only == "/symbols/api/marketdata" {
        if env_flag("LOOPBACK_ECHO") {
            return (200, echo_market(body), false);
        }
        let body = br#"{"data":{"marketData":[{"symbolIsin":"IRO1TEST0001","symbolName":"LAB","highAllowedPrice":1000,"lowAllowedPrice":1000}]}}"#;
        return (200, body.to_vec(), false);
    }
    if path_only == "/symbols/api/symbols/some" {
        if env_flag("LOOPBACK_ECHO") {
            return (200, echo_symbols(body), false);
        }
        let body = br#"{"symbols":[{"symbolIsin":"IRO1TEST0001","symbolName":"LAB","maxValidBuyVolume":100000}]}"#;
        return (200, body.to_vec(), false);
    }
    if let Some(client) = path_only.strip_prefix("/easy/api/account/server-time/") {
        let client_ms: i64 = client.parse().unwrap_or_else(|_| now_ms());
        let body = format!(r#"{{"serverTimestamp":{client_ms},"diff":0}}"#);
        return (200, body.into_bytes(), false);
    }
    if path_only == "/core/api/order" || path_only.starts_with("/ms/api/MarketSheet/order-place") {
        return (200, b"[]".to_vec(), false);
    }
    if method == "POST" && path_only == "/core/api/v2/order" {
        let isin = symbol_isin(body);
        let (_status, bytes, _id) = decide_order(&isin);
        // `true` keeps the historical split delay on the order response.
        return (_status, bytes, true);
    }
    (200, b"{}".to_vec(), false)
}

async fn handle(
    req: Request<h2::RecvStream>,
    mut respond: h2::server::SendResponse<Bytes>,
    log: std::sync::Arc<Mutex<std::fs::File>>,
    peer_port: u16,
    streams_at_start: usize,
    _guard: StreamGuard,
) {
    let (parts, mut body) = req.into_parts();
    let mut buf = Vec::new();
    let t_first = now_ms();
    let t_first_us = now_us();
    while let Some(chunk) = body.data().await {
        let Ok(chunk) = chunk else { return };
        let n = chunk.len();
        buf.extend_from_slice(&chunk);
        let _ = body.flow_control().release_capacity(n);
    }
    let t_req = now_ms();
    let t_req_us = now_us();
    let (status, bytes, split) = payload(parts.method.as_str(), parts.uri.path(), &buf);
    let hold = answer_hold_ms();
    if split {
        note(
            &log,
            serde_json::json!({
                "ev": "order_in",
                "symbolIsin": symbol_isin(&buf),
                "conn": peer_port,
                "streams": streams_at_start,
                "t_first_byte_ms": t_first,
                "t_first_byte_us": t_first_us,
                "t_req_done_ms": t_req,
                "t_req_done_us": t_req_us,
                "req_len": buf.len(),
            }),
        );
        if let Some(ms) = hold {
            tokio::time::sleep(std::time::Duration::from_millis(ms)).await;
        } else {
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
    }
    let response = Response::builder()
        .status(status)
        .header("content-type", "application/json")
        .body(())
        .expect("response");
    let mut send = match respond.send_response(response, false) {
        Ok(s) => s,
        Err(_) => return,
    };
    let t_headers = now_ms();
    if split && hold.is_none() {
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    }
    if send.send_data(Bytes::from(bytes), true).is_err() {
        return;
    }
    let t_body = now_ms();
    if split {
        note(
            &log,
            serde_json::json!({
                "ev": "order_out",
                "symbolIsin": symbol_isin(&buf),
                "conn": peer_port,
                "t_headers_ms": t_headers,
                "t_body_ms": t_body,
            }),
        );
    }
}

#[tokio::main]
async fn main() {
    rustls::crypto::ring::default_provider()
        .install_default()
        .ok();
    let log_path = std::env::args()
        .nth(1)
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("loopback-h2.jsonl"));
    let ca_path = std::env::args()
        .nth(2)
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("loopback-ca.crt"));
    if let Some(parent) = log_path.parent() {
        if !parent.as_os_str().is_empty() {
            let _ = std::fs::create_dir_all(parent);
        }
    }
    if let Some(parent) = ca_path.parent() {
        if !parent.as_os_str().is_empty() {
            let _ = std::fs::create_dir_all(parent);
        }
    }
    let (chain, key) = certs(&ca_path);
    let mut server_cfg = ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(chain, key)
        .expect("tls");
    server_cfg.alpn_protocols = vec![b"h2".to_vec()];
    let acceptor = TlsAcceptor::from(std::sync::Arc::new(server_cfg));
    let listener = TcpListener::bind(SocketAddr::from(([127, 0, 0, 1], 0)))
        .await
        .expect("bind");
    let port = listener.local_addr().expect("addr").port();
    let log = std::sync::Arc::new(Mutex::new(
        std::fs::File::create(&log_path).expect("log"),
    ));
    println!("CA {}", ca_path.display());
    println!("PORT {port}");
    loop {
        let Ok((tcp, peer)) = listener.accept().await else {
            break;
        };
        if !peer.ip().is_loopback() {
            continue;
        }
        let _ = tcp.set_nodelay(true);
        let acceptor = acceptor.clone();
        let log = log.clone();
        tokio::spawn(async move {
            let Ok(tls) = acceptor.accept(tcp).await else {
                return;
            };
            let mut connection = match h2::server::handshake(tls).await {
                Ok(c) => c,
                Err(_) => return,
            };
            let live = Arc::new(AtomicUsize::new(0));
            while let Some(next) = connection.accept().await {
                let Ok((req, respond)) = next else { break };
                let log = log.clone();
                let n = live.fetch_add(1, Ordering::AcqRel) + 1;
                let guard = StreamGuard(live.clone());
                tokio::spawn(handle(req, respond, log, peer.port(), n, guard));
            }
        });
    }
}

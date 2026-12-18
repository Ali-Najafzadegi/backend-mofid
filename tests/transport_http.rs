//! Local HTTP tests for the libcurl-impersonate transport. No broker.

use sarkhati_fire_engine::{libcurl_version, Transport, DEFAULT_CHROME};
use std::io::{Read, Write};
use std::net::TcpListener;
use std::thread;
use std::time::Duration;

fn spawn_echo_server() -> (u16, thread::JoinHandle<()>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(false).unwrap();
    let port = listener.local_addr().unwrap().port();
    let handle = thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let mut buf = vec![0u8; 65536];
        let n = stream.read(&mut buf).unwrap_or(0);
        let req = String::from_utf8_lossy(&buf[..n]).into_owned();
        let ua = req
            .lines()
            .find(|l| l.to_ascii_lowercase().starts_with("user-agent:"))
            .map(|l| l.splitn(2, ':').nth(1).unwrap_or("").trim().to_string())
            .unwrap_or_default();
        let body_start = req.find("\r\n\r\n").map(|i| i + 4).unwrap_or(req.len());
        let posted = req[body_start..].to_string();
        let header_block = req[..body_start].replace('\r', "");
        let payload = format!("ua={ua}\nbody={posted}\n-----headers-----\n{header_block}");
        let resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
            payload.len()
        );
        let _ = stream.write_all(resp.as_bytes());
        let _ = stream.flush();
    });
    (port, handle)
}

#[test]
fn libcurl_version_is_impersonate_8_15() {
    let v = libcurl_version();
    assert!(
        v.contains("8.15.0-IMPERSONATE"),
        "expected curl_cffi 0.15.0 lib, got {v}"
    );
    assert!(v.contains("BoringSSL"), "{v}");
    assert!(v.contains("nghttp2"), "{v}");
}

#[test]
fn chrome_alias_sends_chrome146_user_agent() {
    let (port, server) = spawn_echo_server();
    let mut tx = Transport::new().unwrap();
    assert_eq!(tx.impersonate_target(), DEFAULT_CHROME);
    let url = format!("http://127.0.0.1:{port}/");
    let resp = tx.request("GET", &url, &[], None).unwrap();
    server.join().unwrap();
    assert!(resp.ok(), "status={} err={:?}", resp.status_code, resp.error);
    let text = resp.text();
    assert!(
        text.contains("Chrome/146"),
        "chrome146 UA missing: {text:?}"
    );
    assert!(
        text.to_ascii_lowercase().contains("sec-ch-ua:"),
        "impersonate default headers wiped by HTTPHEADER: {text:?}"
    );
    let echoed = text.to_ascii_lowercase();
    assert!(
        !echoed.contains("expect:"),
        "empty Expect header fingerprints WAF: {text:?}"
    );
    assert!(resp.curl_timing.total_ms.is_some());
}

#[test]
fn login_page_has_antiforgery_when_network_available() {
    use sarkhati_fire_engine::login::{csrf_from_html, LOGIN_HOST};
    let mut tx = Transport::new().unwrap();
    tx.set_timeout_ms(15_000);
    let url = format!("{LOGIN_HOST}/Login");
    let resp = match tx.request_ex(
        "GET",
        &url,
        &[
            (
                "Accept",
                "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            ),
            ("Upgrade-Insecure-Requests", "1"),
        ],
        None,
        false,
    ) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("skip live login page: {e}");
            return;
        }
    };
    if let Some(err) = &resp.error {
        eprintln!("skip live login page: {err}");
        return;
    }
    let text = resp.text();
    assert_eq!(resp.status_code, 200);
    assert!(
        csrf_from_html(&text).is_some(),
        "no CSRF (WAF?): len={} snip={:?}",
        resp.body.len(),
        text.chars().take(180).collect::<String>()
    );
}

#[test]
fn primed_post_sends_body() {
    let (port, server) = spawn_echo_server();
    let mut tx = Transport::new().unwrap();
    let url = format!("http://127.0.0.1:{port}/order");
    let body = br#"{"qty":1}"#;
    tx.prime_fire_post(&url, &[("Content-Type", "application/json")], body)
        .unwrap();
    assert!(tx.is_fire_primed());
    let resp = tx
        .perform_primed_fire(Some(br#"{"qty":2,"t":1}"#))
        .unwrap();
    server.join().unwrap();
    assert!(!tx.is_fire_primed());
    assert!(resp.ok(), "status={} err={:?}", resp.status_code, resp.error);
    assert!(resp.text().contains(r#"{"qty":2,"t":1}"#), "{}", resp.text());
}

#[test]
fn https_handshake_when_network_available() {
    let mut tx = Transport::new().unwrap();
    tx.set_timeout_ms(8_000);
    let resp = match tx.request("GET", "https://example.com/", &[], None) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("skip live TLS: {e}");
            return;
        }
    };
    if let Some(err) = &resp.error {
        eprintln!("skip live TLS: {err}");
        return;
    }
    assert!(resp.ok(), "status={}", resp.status_code);
    assert!(!resp.body.is_empty());
    assert!(resp.curl_timing.appconnect_ms.is_some());
}

//! Warm pool against lab/mock_oms and a local h2 server. No live broker.

use bytes::Bytes;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use rustls::{RootCertStore, ServerConfig};
use sarkhati_fire_engine::conn::{
    order_request_builder, request_builder, ConnPool, OrderNotice, PoolConfig, Roots,
};
use sarkhati_fire_engine::warm_probe::{measure_ntp_offset, run_warm_probe, WarmProbeOpts};
use std::net::TcpListener as StdTcp;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::net::TcpListener;

struct MockOms {
    child: Child,
    base: String,
    _park: sarkhati_fire_engine::barrage::TestPark,
}

impl Drop for MockOms {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("fire-engine parent")
        .to_path_buf()
}

fn free_port() -> u16 {
    StdTcp::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn spawn_mock(extra: &[&str]) -> MockOms {
    let _park = sarkhati_fire_engine::barrage::test_park();
    let port = free_port();
    let root = repo_root();
    let py = root.join(".venv/bin/python");
    let mut args = vec![
        "-m".into(),
        "lab.mock_oms".into(),
        "--no-latency".into(),
        "--port".into(),
        port.to_string(),
        "--t-open".into(),
        "23:59:59".into(),
        "--symbol".into(),
        "manjil".into(),
    ];
    for a in extra {
        args.push((*a).to_string());
    }
    let mut cmd = Command::new(if py.is_file() { py } else { PathBuf::from("python3") });
    cmd.current_dir(&root)
        .args(&args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let child = cmd.spawn().expect("spawn lab.mock_oms");
    let base = format!("http://127.0.0.1:{port}");
    let deadline = Instant::now() + Duration::from_secs(8);
    while Instant::now() < deadline {
        if std::net::TcpStream::connect_timeout(
            &format!("127.0.0.1:{port}").parse().unwrap(),
            Duration::from_millis(50),
        )
        .is_ok()
        {
            std::thread::sleep(Duration::from_millis(40));
            return MockOms { child, base, _park };
        }
        std::thread::sleep(Duration::from_millis(40));
    }
    panic!("mock_oms did not listen");
}

fn pool_cfg(base: &str, conns: usize) -> PoolConfig {
    PoolConfig {
        base_url: base.into(),
        warm_path: "/health".into(),
        bearer: None,
        extra_headers: Vec::new(),
        conns: Some(conns),
        keepalive_ms: 60_000,
        roots: Roots::Native,
        spare_conns: 0,
        inflight_budget: 0,
        stall_ms: 0,
    }
}

#[tokio::test]
async fn steady_loopback_opens_no_new_handshake() {
    let mock = spawn_mock(&[]);
    let report = run_warm_probe(WarmProbeOpts {
        base_url: mock.base.clone(),
        warm_path: "/health".into(),
        clock_path: Some("/easy/api/account/server-time/{client_ms}".into()),
        bearer: None,
        extra_headers: Vec::new(),
        conns: Some(2),
        duration_s: 1,
        interval_ms: 50,
        keepalive_ms: 60_000,
        idle_test: false,
        burst: false,
        spacing_us: 1000,
        burst_ms: 2000,
        ntp: false,
        ntp_samples: 30,
        ntp_spacing_ms: 200,
        report_path: std::env::temp_dir().join(format!(
            "sarkhati-warm-{}.json",
            std::process::id()
        )),
        roots: Roots::Native,
    })
    .await
    .expect("probe");
    assert_eq!(report["alpn"], "http/1.1");
    assert_eq!(report["new_tcp_connects"], 0);
    assert_eq!(report["new_tls_handshakes"], 0);
    assert!(report["warm"]["n"].as_u64().unwrap() >= 2);
    assert!(report["send_return_us"]["n"].as_u64().unwrap() >= 2);
    assert!(report["send_return_us"]["p99"].as_f64().unwrap() < 10_000.0);
    assert_eq!(report["clock"]["source"], "body.serverTimestamp");
    assert_eq!(report["clock"]["date_header_1s"], false);
    assert_eq!(report["clock"]["resolution"], "ms");
}

#[tokio::test]
async fn send_returns_before_slow_body() {
    let mock = spawn_mock(&[]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 1))
        .await
        .expect("pool");
    let req = request_builder(&mock.base, "GET", "/__test/slow", Bytes::new(), None, &[])
        .unwrap();
    let started = Instant::now();
    let handle = pool.send_on(0, req).await.expect("flush");
    let flushed_ms = started.elapsed().as_secs_f64() * 1000.0;
    assert!(
        flushed_ms < 200.0,
        "send_on waited for the body: {flushed_ms}ms"
    );
    assert!(!handle.is_finished(), "response read finished inside send_on");
    let resp = handle.await.unwrap().unwrap();
    assert_eq!(resp.status, 200);
    assert!(started.elapsed() >= Duration::from_millis(300));
}

#[tokio::test]
async fn send_returns_under_10ms_while_body_is_slow() {
    let mock = spawn_mock(&[]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 1))
        .await
        .expect("pool");
    let req = request_builder(&mock.base, "GET", "/__test/slow", Bytes::new(), None, &[])
        .unwrap();
    let started = Instant::now();
    let handle = pool.send(req).await.expect("flush");
    let flushed_ms = started.elapsed().as_secs_f64() * 1000.0;
    assert!(flushed_ms < 10.0, "send() returned in {flushed_ms} ms");
    assert!(!handle.is_finished());
    let again = request_builder(&mock.base, "GET", "/__test/slow", Bytes::new(), None, &[])
        .unwrap();
    let started = Instant::now();
    let err = pool.send(again).await.expect_err("second send must not wait");
    let reject_ms = started.elapsed().as_secs_f64() * 1000.0;
    assert!(err.is_saturated());
    assert!(reject_ms < 10.0, "saturated returned in {reject_ms} ms");
    assert_eq!(pool.saturated_count(), 1);
    let resp = handle.await.unwrap().unwrap();
    assert_eq!(resp.status, 200);
    assert!(started.elapsed() >= Duration::from_millis(300));
    let freed = request_builder(&mock.base, "GET", "/health", Bytes::new(), None, &[]).unwrap();
    let started = Instant::now();
    let again = pool.send(freed).await.expect("freed http/1.1 slot");
    assert!(started.elapsed() < Duration::from_millis(30));
    assert_eq!(again.await.unwrap().unwrap().status, 200);
    assert_eq!(pool.saturated_count(), 1);
}

#[tokio::test]
async fn burst_on_one_conn_counts_saturation() {
    let mock = spawn_mock(&[]);
    let report = run_warm_probe(WarmProbeOpts {
        base_url: mock.base.clone(),
        warm_path: "/__test/slow".into(),
        clock_path: None,
        bearer: None,
        extra_headers: Vec::new(),
        conns: Some(1),
        duration_s: 1,
        interval_ms: 1,
        keepalive_ms: 60_000,
        idle_test: false,
        burst: true,
        spacing_us: 1_000,
        burst_ms: 80,
        ntp: false,
        ntp_samples: 30,
        ntp_spacing_ms: 200,
        report_path: std::env::temp_dir().join(format!(
            "sarkhati-burst-{}.json",
            std::process::id()
        )),
        roots: Roots::Native,
    })
    .await
    .expect("burst");
    let saturated = report["burst"]["saturated_count"].as_u64().unwrap();
    assert!(saturated > 0, "burst never saturated: {report}");
    let flushed = report["send_return_us"]["n"].as_u64().unwrap();
    assert!(flushed >= 1);
    assert!(report["send_return_us"]["p99"].as_f64().unwrap() < 10_000.0);
}

#[tokio::test]
async fn ensure_ready_repairs_forced_close() {
    let mock = spawn_mock(&[]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 1))
        .await
        .expect("pool");
    let (tcp0, _) = pool.new_handshakes_after_warmup();
    assert_eq!(tcp0, 0);
    let req = request_builder(&mock.base, "GET", "/__test/drop", Bytes::new(), None, &[])
        .unwrap();
    let handle = pool.send_on(0, req).await.expect("flush drop");
    let resp = handle.await.unwrap().unwrap();
    assert_eq!(resp.status, 200);
    assert!(resp.connection_close);
    let deadline = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
        + 3_000;
    let repair = pool.ensure_ready(deadline, 0.0).await.expect("repair");
    assert!(
        repair.repaired.contains(&0),
        "expected slot 0 in {:?}",
        repair.repaired
    );
    let (tcp, tls) = pool.new_handshakes_after_warmup();
    assert!(tcp >= 1, "tcp={tcp}");
    assert_eq!(tls, 0);
    assert!(!pool.reconnects().is_empty());
}

#[tokio::test]
async fn idle_close_then_ensure_ready_reconnects() {
    let mock = spawn_mock(&["--idle-close-s", "1"]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 1))
        .await
        .expect("pool");
    pool.set_keepalive(false);
    tokio::time::sleep(Duration::from_millis(1500)).await;
    let deadline = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
        + 3_000;
    let repair = pool.ensure_ready(deadline, 0.0).await.expect("repair");
    assert!(
        !repair.repaired.is_empty(),
        "server idle timeout did not kill the connection"
    );
    let (tcp, _) = pool.new_handshakes_after_warmup();
    assert!(tcp >= 1);
}

#[tokio::test]
async fn h2_alpn_records_settings_and_stays_warm() {
    rustls::crypto::ring::default_provider()
        .install_default()
        .ok();
    let certified = rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
    let cert_der = CertificateDer::from(certified.cert.der().to_vec());
    let key = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(certified.signing_key.serialize_der()));
    let mut server_cfg = ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(vec![cert_der.clone()], key)
        .unwrap();
    server_cfg.alpn_protocols = vec![b"h2".to_vec()];
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server_cfg));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    tokio::spawn(async move {
        loop {
            let Ok((tcp, _)) = listener.accept().await else {
                break;
            };
            let acceptor = acceptor.clone();
            tokio::spawn(async move {
                let Ok(tls) = acceptor.accept(tcp).await else {
                    return;
                };
                let mut builder = h2::server::Builder::new();
                builder.max_concurrent_streams(7);
                let Ok(mut conn) = builder.handshake::<_, bytes::Bytes>(tls).await else {
                    return;
                };
                while let Some(incoming) = conn.accept().await {
                    let Ok((_req, mut respond)) = incoming else {
                        break;
                    };
                    let resp = http::Response::builder().status(200).body(()).unwrap();
                    if respond.send_response(resp, true).is_err() {
                        break;
                    }
                }
            });
        }
    });
    let mut roots = RootCertStore::empty();
    roots.add(cert_der).unwrap();
    let base = format!("https://localhost:{port}");
    let pool = ConnPool::establish(PoolConfig {
        base_url: base.clone(),
        warm_path: "/health".into(),
        bearer: None,
        extra_headers: Vec::new(),
        conns: Some(2),
        keepalive_ms: 60_000,
        roots: Roots::Custom(roots),
        spare_conns: 0,
        inflight_budget: 0,
        stall_ms: 0,
    })
    .await
    .expect("h2 pool");
    assert_eq!(pool.alpn(), "h2");
    assert_eq!(pool.max_concurrent_streams(), Some(7));
    let (tcp, tls) = pool.new_handshakes_after_warmup();
    assert_eq!((tcp, tls), (0, 0));
    for id in 0..2 {
        let req = request_builder(&base, "GET", "/health", Bytes::new(), None, &[]).unwrap();
        let handle = pool.send_on(id, req).await.unwrap();
        let resp = handle.await.unwrap().unwrap();
        assert_eq!(resp.status, 200);
    }
    let (tcp, tls) = pool.new_handshakes_after_warmup();
    assert_eq!((tcp, tls), (0, 0));
}

#[tokio::test]
async fn send_uses_the_other_connection_when_one_is_full() {
    let mock = spawn_mock(&[]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 2))
        .await
        .expect("pool");
    let req = request_builder(&mock.base, "GET", "/__test/slow", Bytes::new(), None, &[])
        .unwrap();
    let held = pool.send_on(0, req).await.expect("flush");
    let req = request_builder(&mock.base, "GET", "/__test/slow", Bytes::new(), None, &[])
        .unwrap();
    let other = pool.send(req).await.expect("second conn");
    assert_eq!(pool.saturated_count(), 0);
    assert_eq!(held.await.unwrap().unwrap().status, 200);
    assert_eq!(other.await.unwrap().unwrap().status, 200);
}

#[tokio::test]
async fn h2_eighth_stream_is_saturated() {
    rustls::crypto::ring::default_provider()
        .install_default()
        .ok();
    let certified = rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
    let cert_der = CertificateDer::from(certified.cert.der().to_vec());
    let key = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(certified.signing_key.serialize_der()));
    let mut server_cfg = ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(vec![cert_der.clone()], key)
        .unwrap();
    server_cfg.alpn_protocols = vec![b"h2".to_vec()];
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server_cfg));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    tokio::spawn(async move {
        loop {
            let Ok((tcp, _)) = listener.accept().await else {
                break;
            };
            let acceptor = acceptor.clone();
            tokio::spawn(async move {
                let Ok(tls) = acceptor.accept(tcp).await else {
                    return;
                };
                let mut builder = h2::server::Builder::new();
                builder.max_concurrent_streams(7);
                let Ok(mut conn) = builder.handshake::<_, bytes::Bytes>(tls).await else {
                    return;
                };
                while let Some(incoming) = conn.accept().await {
                    let Ok((_req, mut respond)) = incoming else {
                        break;
                    };
                    tokio::spawn(async move {
                        tokio::time::sleep(Duration::from_millis(250)).await;
                        let resp = http::Response::builder().status(200).body(()).unwrap();
                        let _ = respond.send_response(resp, true);
                    });
                }
            });
        }
    });
    let mut roots = RootCertStore::empty();
    roots.add(cert_der).unwrap();
    let base = format!("https://localhost:{port}");
    let pool = ConnPool::establish(PoolConfig {
        base_url: base.clone(),
        warm_path: "/health".into(),
        bearer: None,
        extra_headers: Vec::new(),
        conns: Some(1),
        keepalive_ms: 60_000,
        roots: Roots::Custom(roots),
        spare_conns: 0,
        inflight_budget: 0,
        stall_ms: 0,
    })
    .await
    .expect("h2 pool");
    assert_eq!(pool.max_concurrent_streams(), Some(7));
    let mut handles = Vec::new();
    for _ in 0..7 {
        let req = request_builder(&base, "GET", "/health", Bytes::new(), None, &[]).unwrap();
        let started = Instant::now();
        let handle = pool.send(req).await.expect("stream");
        assert!(
            started.elapsed() < Duration::from_millis(30),
            "send blocked {:?}",
            started.elapsed()
        );
        handles.push(handle);
    }
    let req = request_builder(&base, "GET", "/health", Bytes::new(), None, &[]).unwrap();
    let started = Instant::now();
    let err = pool.send(req).await.expect_err("cap");
    assert!(err.is_saturated());
    assert!(started.elapsed() < Duration::from_millis(10));
    assert_eq!(pool.saturated_count(), 1);
    for handle in handles {
        assert_eq!(handle.await.unwrap().unwrap().status, 200);
    }
    let req = request_builder(&base, "GET", "/health", Bytes::new(), None, &[]).unwrap();
    let started = Instant::now();
    let handle = pool.send(req).await.expect("freed h2 stream");
    assert!(
        started.elapsed() < Duration::from_millis(30),
        "send after free blocked {:?}",
        started.elapsed()
    );
    assert_eq!(handle.await.unwrap().unwrap().status, 200);
    assert_eq!(pool.saturated_count(), 1);
}

#[tokio::test]
async fn warm_send_refuses_the_order_path_and_handoff_does_not_wait_on_a_blocked_stream() {
    let mock = spawn_mock(&[]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 1))
        .await
        .expect("pool");
    assert_eq!(pool.alpn(), "http/1.1");
    assert_eq!(pool.max_concurrent_streams(), None);
    let order = order_request_builder(
        &mock.base,
        "POST",
        "/core/api/v2/order",
        Bytes::from_static(br#"{"isin":"x"}"#),
        Some("secret-token"),
        &[],
    )
    .unwrap();
    let err = pool.send(order).await.expect_err("warm send");
    let text = err.to_string();
    assert!(text.contains("refusing order endpoint"), "{text}");
    assert!(!text.contains("secret-token"));
    let slow = request_builder(&mock.base, "GET", "/__test/slow", Bytes::new(), None, &[])
        .unwrap();
    let held = pool.send(slow).await.expect("hold the only stream");
    let payload = Bytes::from_static(br#"{"isin":"x"}"#);
    let (parts, _) = order_request_builder(
        &mock.base,
        "POST",
        "/core/api/v2/order",
        payload.clone(),
        Some("secret-token"),
        &[],
    )
    .unwrap()
    .into_parts();
    let (tx, rx) = crossbeam_channel::unbounded();
    let started = Instant::now();
    let err = pool
        .try_submit_order_detached(1, parts, payload, 0.0, &tx)
        .expect_err("full http/1.1 slot");
    assert!(err.is_saturated());
    assert!(
        started.elapsed() < Duration::from_millis(20),
        "handoff waited {:?}",
        started.elapsed()
    );
    assert!(rx.try_recv().is_err());
    assert_eq!(held.await.unwrap().unwrap().status, 200);
    let payload = Bytes::from_static(br#"{"isin":"x"}"#);
    let (parts, _) = order_request_builder(
        &mock.base,
        "POST",
        "/core/api/v2/order",
        payload.clone(),
        Some("secret-token"),
        &[],
    )
    .unwrap()
    .into_parts();
    let started = Instant::now();
    let (id, _gen) = pool
        .try_submit_order_detached(2, parts, payload, 0.0, &tx)
        .expect("free slot");
    assert_eq!(id, 0);
    assert!(
        started.elapsed() < Duration::from_millis(20),
        "handoff flushed on the caller {:?}",
        started.elapsed()
    );
    assert!(
        rx.try_recv().is_err(),
        "flush notice was produced inside the hand-off"
    );
    let notice = tokio::task::spawn_blocking(move || rx.recv_timeout(Duration::from_secs(2)))
        .await
        .unwrap()
        .expect("lane task never wrote");
    match notice {
        OrderNotice::Flushed { shot, conn_id, .. } => {
            assert_eq!(shot, 2);
            assert_eq!(conn_id, 0);
        }
        OrderNotice::Finished { .. } | OrderNotice::Failed { .. } => {
            panic!("first notice was not the off-thread flush")
        }
    }
}

#[tokio::test]
async fn ntp_offset_on_an_already_warm_mock() {
    let mock = spawn_mock(&[]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 1))
        .await
        .expect("pool");
    let report = measure_ntp_offset(
        &pool,
        &mock.base,
        None,
        &[],
        8,
        Duration::from_millis(5),
    )
    .await
    .expect("ntp");
    assert_eq!(report["samples"], 8);
    let table = report["samples_table"].as_array().unwrap();
    assert_eq!(table.len(), 8);
    let min_rtt = report["min_rtt_ms"].as_f64().unwrap();
    let max_rtt = report["max_rtt_ms"].as_f64().unwrap();
    let chosen = report["offset_ms"].as_f64().unwrap();
    assert!((report["offset_at_min_rtt_ms"].as_f64().unwrap() - chosen).abs() < 1e-9);
    assert!((report["uncertainty_ms"].as_f64().unwrap() - min_rtt / 2.0).abs() < 1e-6);
    let idx = report["chosen_index"].as_u64().unwrap() as usize;
    assert!((table[idx]["rtt_ms"].as_f64().unwrap() - min_rtt).abs() < 1e-6);
    assert!((table[idx]["offset_ms"].as_f64().unwrap() - chosen).abs() < 1e-6);
    assert!(max_rtt + 1e-9 >= min_rtt);
    for row in table {
        let rtt = row["rtt_ms"].as_f64().unwrap();
        assert!(rtt + 1e-9 >= min_rtt);
        assert!(rtt <= max_rtt + 1e-9);
    }
    let jitter = &report["rtt_jitter"];
    assert!((jitter["min"].as_f64().unwrap() - min_rtt).abs() < 1e-6);
    assert!((jitter["max"].as_f64().unwrap() - max_rtt).abs() < 1e-6);
    assert!(jitter["p50"].as_f64().is_some());
    assert!(jitter["p99"].as_f64().is_some());
    assert!(jitter["stddev"].as_f64().unwrap() >= 0.0);
    assert!(report["single_diff_ms"].as_f64().is_some());
    assert_eq!(report["note"], "min-rtt sample only; not applied to cmd_fire");
}

#[tokio::test]
async fn ensure_ready_uses_server_time_not_wall_time() {
    let mock = spawn_mock(&[]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 1))
        .await
        .expect("pool");
    let drop_req = request_builder(&mock.base, "GET", "/__test/drop", Bytes::new(), None, &[])
        .unwrap();
    let resp = pool.send_on(0, drop_req).await.unwrap().await.unwrap().unwrap();
    assert!(resp.connection_close);
    let wall = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64;
    let repair = pool
        .ensure_ready(wall + 30_000, 0.0)
        .await
        .expect("wall offset repairs");
    assert!(repair.repaired.contains(&0), "{:?}", repair.repaired);
    let drop_req = request_builder(&mock.base, "GET", "/__test/drop", Bytes::new(), None, &[])
        .unwrap();
    let _ = pool.send_on(0, drop_req).await.unwrap().await.unwrap().unwrap();
    let err = pool
        .ensure_ready(wall + 30_000, 120_000.0)
        .await
        .expect_err("server clock is two minutes ahead");
    assert!(err.to_string().contains("ensure_ready deadline"), "{err}");
}

#[tokio::test]
async fn frozen_pool_drops_the_dead_conn_and_keeps_the_other() {
    let mock = spawn_mock(&[]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 2))
        .await
        .expect("pool");
    pool.freeze_reconnects();
    let drop_req = request_builder(&mock.base, "GET", "/__test/drop", Bytes::new(), None, &[])
        .unwrap();
    let resp = pool.send_on(0, drop_req).await.unwrap().await.unwrap().unwrap();
    assert!(resp.connection_close);
    let wall = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
        + 3_000;
    let repair = pool.ensure_ready(wall, 0.0).await.expect("frozen");
    assert!(repair.repaired.is_empty(), "{:?}", repair.repaired);
    let health = request_builder(&mock.base, "GET", "/health", Bytes::new(), None, &[]).unwrap();
    let resp = pool.send_on(1, health).await.unwrap().await.unwrap().unwrap();
    assert_eq!(resp.status, 200);
    assert_eq!(pool.connection_liveness(), (1, 2));
    assert!(!pool.majority_dead());
}

#[tokio::test]
async fn idle_without_keepalive_dies_at_the_server_boundary() {
    let mock = spawn_mock(&["--idle-close-s", "2"]);
    let pool = ConnPool::establish(pool_cfg(&mock.base, 1))
        .await
        .expect("pool");
    pool.set_keepalive(false);
    tokio::time::sleep(Duration::from_millis(800)).await;
    let health = request_builder(&mock.base, "GET", "/health", Bytes::new(), None, &[]).unwrap();
    let resp = pool.send_on(0, health).await.unwrap().await.unwrap().unwrap();
    assert_eq!(resp.status, 200);
    assert_eq!(pool.new_handshakes_after_warmup(), (0, 0));
    tokio::time::sleep(Duration::from_millis(2500)).await;
    let wall = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
        + 3_000;
    let repair = pool.ensure_ready(wall, 0.0).await.expect("repair");
    assert!(!repair.repaired.is_empty(), "idle close did not kill the conn");
}

#[tokio::test]
async fn warmup_stays_quiet_for_60s_with_keepalive() {
    rustls::crypto::ring::default_provider()
        .install_default()
        .ok();
    let certified = rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
    let cert_der = CertificateDer::from(certified.cert.der().to_vec());
    let key = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(certified.signing_key.serialize_der()));
    let mut server_cfg = ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(vec![cert_der.clone()], key)
        .unwrap();
    server_cfg.alpn_protocols = vec![b"h2".to_vec()];
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server_cfg));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    tokio::spawn(async move {
        loop {
            let Ok((tcp, _)) = listener.accept().await else {
                break;
            };
            let acceptor = acceptor.clone();
            tokio::spawn(async move {
                let Ok(tls) = acceptor.accept(tcp).await else {
                    return;
                };
                let Ok(mut conn) = h2::server::Builder::new()
                    .handshake::<_, bytes::Bytes>(tls)
                    .await
                else {
                    return;
                };
                while let Some(incoming) = conn.accept().await {
                    let Ok((_req, mut respond)) = incoming else {
                        break;
                    };
                    let resp = http::Response::builder().status(200).body(()).unwrap();
                    if respond.send_response(resp, true).is_err() {
                        break;
                    }
                }
            });
        }
    });
    let mut roots = RootCertStore::empty();
    roots.add(cert_der).unwrap();
    let pool = ConnPool::establish(PoolConfig {
        base_url: format!("https://localhost:{port}"),
        warm_path: "/health".into(),
        bearer: None,
        extra_headers: Vec::new(),
        conns: Some(2),
        keepalive_ms: 60_000,
        roots: Roots::Custom(roots),
        spare_conns: 0,
        inflight_budget: 0,
        stall_ms: 0,
    })
    .await
    .expect("h2 pool");
    assert_eq!(pool.alpn(), "h2");
    assert_eq!(pool.new_handshakes_after_warmup(), (0, 0));
    tokio::time::sleep(Duration::from_secs(60)).await;
    assert_eq!(pool.new_handshakes_after_warmup(), (0, 0));
    assert_eq!(pool.connection_liveness(), (0, 2));
}

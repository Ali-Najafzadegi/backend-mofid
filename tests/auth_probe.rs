//! Phase 4: token cache + min-filter. No live OMS. No data/sessions/.

use sarkhati_fire_engine::{
    min_filter, probe_one_way_at, std_dev, AuthToken, Transport, FIRE_EARLY_MS,
    ONE_WAY_JITTER_MAX_MS, PRE_QUEUE_MAX_MS, PRE_QUEUE_MIN_MS, RANK_PER_MS,
    RANK_UNCERTAINTY_PER_MS, RESYNC_SKIP_RTT_MS, WINDOW_OFFSETS_MS,
};
use serde_json::json;
use std::net::TcpListener;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

#[test]
fn python_session_cookies_redacted() {
    let tmp = tempfile::NamedTempFile::new().unwrap();
    serde_json::to_writer(
        &tmp,
        &json!({
            "access_token": "test_token_123",
            "expires_at": u64::MAX,
            "cookies": { "sid": "mock-cookie-value" }
        }),
    )
    .unwrap();
    let auth = AuthToken::from_python_cache(tmp.path()).unwrap();
    assert_eq!(auth.cookie_header(), "sid=mock-cookie-value");
    let dbg = format!("{auth:?}");
    assert!(!dbg.contains("mock-cookie-value"), "{dbg}");
}

#[test]
fn test_token_cache_read() {
    let tmp = tempfile::NamedTempFile::new().unwrap();
    serde_json::to_writer(
        &tmp,
        &json!({
            "access_token": "test_token_123",
            "expires_at": u64::MAX,
        }),
    )
    .unwrap();

    let auth = AuthToken::from_cache(tmp.path()).unwrap();
    assert_eq!(auth.access_token, "test_token_123");
    assert!(auth.is_valid());
}

#[test]
fn test_probe_min_filter() {
    let rtts = vec![100.0, 5.0, 6.0, 7.0, 200.0, 8.0];
    let best = min_filter(&rtts, 0.25);
    assert!(best.iter().all(|&r| r < 10.0), "{best:?}");
}

#[test]
fn phase4_policy_untouched() {
    assert_eq!(FIRE_EARLY_MS, 0.0);
    assert_eq!(WINDOW_OFFSETS_MS, [0, 350, 700]);
    assert_eq!(PRE_QUEUE_MIN_MS, 2200);
    assert_eq!(PRE_QUEUE_MAX_MS, 10_000);
    assert_eq!(RESYNC_SKIP_RTT_MS, 30.0);
    assert_eq!(ONE_WAY_JITTER_MAX_MS, 10.0);
    assert_eq!(RANK_PER_MS, 17.5);
    assert_eq!(RANK_UNCERTAINTY_PER_MS, 17.5);
    assert!(std_dev(&[1.0, 1.0, 1.0]) < 1e-9);
}

struct MockOms {
    child: Child,
    pub base: String,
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
    TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn spawn_mock() -> MockOms {
    let _park = sarkhati_fire_engine::barrage::test_park();
    let port = free_port();
    let root = repo_root();
    let py = root.join(".venv/bin/python");
    let mut cmd = Command::new(if py.is_file() {
        py
    } else {
        PathBuf::from("python3")
    });
    cmd.current_dir(&root)
        .args([
            "-m",
            "lab.mock_oms",
            "--no-latency",
            "--port",
            &port.to_string(),
            "--t-open",
            "08:45:00",
            "--symbol",
            "manjil",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let child = cmd.spawn().expect("spawn lab.mock_oms");
    let base = format!("http://127.0.0.1:{port}");
    let mock = MockOms {
        child,
        base: base.clone(),
        _park,
    };
    let deadline = Instant::now() + Duration::from_secs(8);
    let mut tx = Transport::new().unwrap();
    loop {
        if Instant::now() > deadline {
            panic!("mock_oms did not become healthy at {base}");
        }
        if let Ok(resp) = tx.request("GET", &format!("{base}/health"), &[], None) {
            if resp.status_code == 200 {
                break;
            }
        }
        thread::sleep(Duration::from_millis(80));
    }
    mock
}

#[test]
fn probe_one_way_against_mock_oms() {
    let mock = spawn_mock();
    let mut tx = Transport::new().unwrap();
    let r = probe_one_way_at(&mut tx, "test_token_123", 8, &mock.base, 0).unwrap();
    assert_eq!(r.n, 8);
    assert!(r.one_way_ms >= 0.0);
    assert!(r.one_way_jitter_ms >= 0.0);
    assert!(r.srtt_ms >= 0.0);
    assert!((r.fire_offset_ms - r.offset_ms).abs() < 1e-9);
    assert!((r.rank_uncertainty - r.one_way_jitter_ms * 17.5).abs() < 1e-9);
    assert!(
        r.note.contains("do_not_apply"),
        "one_way must stay report-only"
    );
    assert_eq!(FIRE_EARLY_MS, 0.0);
}

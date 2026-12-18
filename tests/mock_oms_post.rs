//! Phase 3: POST /core/api/v2/order against lab/mock_oms. No live broker.

use sarkhati_fire_engine::{
    fetch_order_details, fire_prepared_buy, order_create_datetime, prepare_lab_buy,
    prime_prepared_buy, walk_preopen_cadence, walk_prepared_buy, BuyFields, FireParams,
    MeasureNowOpts, OmsClass, SessionCache, Transport, FIRE_EARLY_MS,
};
use std::net::TcpListener;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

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

fn spawn_mock(t_open: &str) -> MockOms {
    let _park = sarkhati_fire_engine::barrage::test_park();
    let port = free_port();
    let root = repo_root();
    let py = root.join(".venv/bin/python");
    let mut cmd = Command::new(if py.is_file() { py } else { PathBuf::from("python3") });
    cmd.current_dir(&root)
        .args([
            "-m",
            "lab.mock_oms",
            "--no-latency",
            "--port",
            &port.to_string(),
            "--t-open",
            t_open,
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
fn mock_oms_open_sit_then_skip_burst() {
    let mock = spawn_mock("00:00:00");
    let mut tx = Transport::new().unwrap();
    let prepared = prepare_lab_buy(&mock.base, "tok-sit", &BuyFields::default());
    let cdt = order_create_datetime(None, 0.0);
    prime_prepared_buy(&mut tx, &prepared, &cdt).unwrap();
    assert!(tx.is_fire_primed());
    let sub = fire_prepared_buy(&mut tx, &prepared, &cdt).unwrap();
    assert!(sub.ok, "sit failed: {} {:?}", sub.message, sub.raw);
    assert!(sub.order_id.is_some());
    assert_eq!(sub.class, OmsClass::Ok);
    assert!(sub.rank.is_some());
}

#[test]
fn mock_oms_preopen_is_11000() {
    let mock = spawn_mock("23:59:00");
    let mut tx = Transport::new().unwrap();
    let health = tx
        .request("GET", &format!("{}/health", mock.base), &[], None)
        .unwrap();
    let text = health.text();
    if text.contains("\"state\":\"OPEN\"") {
        // Ran after 23:59 local — skip rather than flake.
        eprintln!("skip 11000: mock already OPEN ({text})");
        return;
    }
    let prepared = prepare_lab_buy(&mock.base, "tok-pre", &BuyFields::default());
    let sub = fire_prepared_buy(&mut tx, &prepared, "8/31/2026, 8:44:00 AM").unwrap();
    assert!(!sub.ok, "expected 11000, got {:?}", sub.raw);
    assert_eq!(sub.class, OmsClass::GroupClosed);
}

#[test]
fn mock_oms_second_shot_is_13021() {
    let mock = spawn_mock("00:00:00");
    let mut tx = Transport::new().unwrap();
    let prepared = prepare_lab_buy(&mock.base, "tok-gap", &BuyFields::default());
    let a = fire_prepared_buy(&mut tx, &prepared, "8/31/2026, 8:45:00 AM").unwrap();
    assert!(a.ok, "{}", a.message);
    let b = fire_prepared_buy(&mut tx, &prepared, "8/31/2026, 8:45:00 AM").unwrap();
    assert!(!b.ok, "expected 13021, got {:?}", b.raw);
    assert_eq!(b.class, OmsClass::Transient);
}

#[test]
fn mock_oms_qty_over_budget_is_7002() {
    let mock = spawn_mock("00:00:00");
    let mut tx = Transport::new().unwrap();
    let fields = BuyFields {
        quantity: 90_000,
        ..BuyFields::default()
    };
    let prepared = prepare_lab_buy(&mock.base, "tok-bp", &fields);
    let sub = fire_prepared_buy(&mut tx, &prepared, "8/31/2026, 8:45:00 AM").unwrap();
    assert!(!sub.ok, "expected 7002, got {:?}", sub.raw);
    assert_eq!(sub.class, OmsClass::Hard);
}

#[test]
fn mock_oms_walk_sits_on_w1_when_open() {
    let mock = spawn_mock("00:00:00");
    let mut tx = Transport::new().unwrap();
    let prepared = prepare_lab_buy(&mock.base, "tok-walk", &BuyFields::default());
    let gate_ms = sarkhati_fire_engine::server_now_ms(0.0) - 5_000;
    let walk = walk_prepared_buy(&mut tx, &prepared, gate_ms, 0.0);
    assert!(walk.sat, "{:?}", walk.attempts.iter().map(|a| &a.message).collect::<Vec<_>>());
    assert_eq!(walk.attempts.len(), 1);
    assert_eq!(walk.max_inflight, 1);
    assert_eq!(walk.sitting_qty, 100);
}

#[test]
fn mock_oms_health_keepalive_then_w1_sit() {
    let mock = spawn_mock("00:00:00");
    let mut tx = Transport::new().unwrap();
    let session = SessionCache {
        access_token: "tok-warm".into(),
        expires_at: u64::MAX,
        ..SessionCache::default()
    };
    let gate_ms = sarkhati_fire_engine::server_now_ms(0.0) + 800;
    let cfg = sarkhati_fire_engine::WaitConfig {
        fire_early_ms: FIRE_EARLY_MS,
        ..sarkhati_fire_engine::WaitConfig::default()
    };
    let pings = sarkhati_fire_engine::keep_oms_conn_until(
        &mut tx,
        &session,
        &mock.base,
        gate_ms,
        0.0,
        &cfg,
    );
    assert!(!pings.is_empty(), "expected GET /health before T0");
    assert!(pings.iter().all(|p| p.ok), "{pings:?}");
    let prepared = prepare_lab_buy(&mock.base, "tok-warm", &BuyFields::default());
    let walk = walk_prepared_buy(&mut tx, &prepared, gate_ms, 0.0);
    assert!(walk.sat);
    assert_eq!(walk.attempts.len(), 1);
    assert_eq!(FIRE_EARLY_MS, 0.0);
}

#[test]
fn mock_oms_order_list_has_create_datetime_and_rank() {
    let mock = spawn_mock("00:00:00");
    let mut tx = Transport::new().unwrap();
    let prepared = prepare_lab_buy(&mock.base, "tok-cdt", &BuyFields::default());
    let cdt = order_create_datetime(None, 0.0);
    let sub = fire_prepared_buy(&mut tx, &prepared, &cdt).unwrap();
    assert!(sub.ok, "{}", sub.message);
    let oid = sub.order_id.expect("sit id");
    let send_ms = sarkhati_fire_engine::server_now_ms(0.0);
    let session = SessionCache {
        access_token: "tok-cdt".into(),
        expires_at: u64::MAX,
        ..SessionCache::default()
    };
    let snap = fetch_order_details(&mut tx, &session, &mock.base, &oid, send_ms)
        .expect("GET order");
    assert!(
        snap.create_datetime.as_ref().map(|s| s.contains("T")).unwrap_or(false),
        "{:?}",
        snap.create_datetime
    );
    assert!(snap.rank.is_some(), "rank missing");
    assert!(snap.volume_ahead.is_some(), "volume_ahead missing");
    assert_eq!(FIRE_EARLY_MS, 0.0);
}

#[test]
fn mock_oms_server_time_has_diff() {
    let mock = spawn_mock("08:45:00");
    let mut tx = Transport::new().unwrap();
    let client_ms = sarkhati_fire_engine::server_now_ms(0.0);
    let url = format!("{}/easy/api/account/server-time/{client_ms}", mock.base);
    let resp = tx.request("GET", &url, &[], None).unwrap();
    assert!(resp.ok(), "{}", resp.text());
    let v: serde_json::Value = serde_json::from_slice(&resp.body).unwrap();
    assert!(v.get("serverTimestamp").is_some());
    assert!(v.get("diff").is_some());
}

#[test]
fn mock_oms_measure_now_fills_dynamic_keeps_policy() {
    let mock = spawn_mock("23:59:00");
    let mut tx = Transport::new().unwrap();
    let health = tx
        .request("GET", &format!("{}/health", mock.base), &[], None)
        .unwrap();
    if health.text().contains("\"state\":\"OPEN\"") {
        eprintln!("skip measure_now: mock already OPEN");
        return;
    }
    let session = SessionCache {
        access_token: "tok-measure".into(),
        expires_at: u64::MAX,
        ..SessionCache::default()
    };
    let params = FireParams::measure_now(
        &mut tx,
        &session,
        "IRO3MNJZ0001",
        "manjil",
        &mock.base,
        MeasureNowOpts {
            n_probe: 4,
            probe_oms_reject: true,
            use_bcc: false,
            pause_ms: 0,
            forced_offset: None,
        },
    )
    .expect("measure_now");
    assert_eq!(params.fire_early_ms, 0.0);
    assert_eq!(FIRE_EARLY_MS, 0.0);
    assert_eq!(params.w1_offset_ms, 0.0);
    assert_eq!(params.w2_offset_ms, 350.0);
    assert_eq!(params.w3_offset_ms, 700.0);
    assert_eq!(params.price, 24_770);
    assert_eq!(params.qty, 80_000);
    assert!(params.buying_power > 0);
    assert!(params.oms_reject_ms >= 0.0);
    assert_eq!(params.fire_offset_ms, params.drift_ms + params.one_way_ms);
}

#[test]
fn mock_oms_cadence_sits_then_skips_burst() {
    let mock = spawn_mock("00:00:00");
    let mut tx = Transport::new().unwrap();
    let prepared = prepare_lab_buy(&mock.base, "tok-cadence", &BuyFields::default());
    let disabled = walk_preopen_cadence(&mut tx, &prepared, 0, 0.0, 0, 310);
    assert!(!disabled.sat);
    assert_eq!(disabled.attempts, 0);
    let gate_ms = sarkhati_fire_engine::server_now_ms(0.0) + 2_000;
    let cad = walk_preopen_cadence(&mut tx, &prepared, gate_ms, 0.0, 1_500, 310);
    assert!(cad.sat, "{:?}", cad.last.as_ref().map(|s| &s.message));
    assert_eq!(cad.ok_count, 1);
    assert_eq!(cad.attempts, 1);
    assert!(!cad.hard_fail);
    assert_eq!(FIRE_EARLY_MS, 0.0);
}

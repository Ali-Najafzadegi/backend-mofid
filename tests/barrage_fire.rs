//! Barrage against lab/mock_oms. No live broker.

use sarkhati_fire_engine::barrage::{
    run_barrage, run_offhours_probe, BarrageConfig, OffhoursConfig, PumpMode, SplitOpts,
};
use sarkhati_fire_engine::buy::{prepare_lab_buy, BuyFields};
use sarkhati_fire_engine::clock::server_now_ms;
use sarkhati_fire_engine::conn::Roots;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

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
    std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn spawn_mock(extra: &[&str]) -> MockOms {
    let _park = sarkhati_fire_engine::barrage::test_park();
    static SPAWN: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let _guard = SPAWN.lock().expect("mock spawn");
    let port = free_port();
    let root = repo_root();
    let py = root.join(".venv/bin/python");
    let mut args = vec![
        "-m".into(),
        "lab.mock_oms".into(),
        "--no-latency".into(),
        "--port".into(),
        port.to_string(),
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
    panic!("mock did not accept connections");
}

fn prepared(base: &str) -> sarkhati_fire_engine::PreparedBuy {
    prepare_lab_buy(
        base,
        "tok",
        &BuyFields {
            isin: "IRO3MNJZ0001".into(),
            symbol_name: "منجیل".into(),
            price: 1000,
            quantity: 1,
        },
    )
}

fn cfg(base: &str, conns: usize, span_ms: i64, spacing_ms: i64) -> BarrageConfig {
    let now = server_now_ms(0.0);
    BarrageConfig {
        base_url: base.into(),
        warm_path: "/health".into(),
        bearer: Some("tok".into()),
        extra_headers: Vec::new(),
        conns,
        keepalive_ms: 60_000,
        roots: Roots::Native,
        prepared: prepared(base),
        burst_start_ms: now + 1200,
        burst_end_ms: now + 1200 + span_ms,
        spacing_ms,
        max_shots: 500,
        warm_ahead_ms: 60_000,
        ntp_ahead_ms: 0,
        ready_ahead_ms: 200,
        ntp_samples: 1,
        ntp_spacing_ms: 1,
        skip_ntp: true,
        fixed_offset_ms: 0.0,
        split: SplitOpts::fixed(1),
        allow_late: false,
        max_consecutive_unknown: 5,
        detach_writes: true,
        pin_scheduler_core: None,
        min_live_conns: None,
        spare_conns: 0,
        max_inflight: 0,
        stall_ms: 0,
        adaptive: None,
        forced_offset: None,
        read_delay_ms: 0,
        late_rank: None,
        late_limit: std::time::Duration::from_millis(1),
        scheduler_fifo: None,
        pump: PumpMode::Spin,
        io_cpus: "off".into(),
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn closed_gate_is_all_11000_and_t_open_is_null() {
    let mock = spawn_mock(&["--t-open", "23:59:59"]);
    let report = run_barrage(cfg(&mock.base, 2, 40, 5)).await.expect("barrage");
    assert_eq!(report["outcome"], "window_end");
    assert_eq!(report["ok_count"], 0);
    assert!(report["t_open"].is_null());
    let shots = report["shots"].as_array().unwrap();
    assert!(!shots.is_empty());
    for shot in shots {
        let class = shot["class"].as_str().unwrap();
        assert!(
            matches!(class, "11000" | "saturated" | "missed"),
            "{class}"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn post_sit_7002_is_a_sit_after_drain() {
    let mock = spawn_mock(&[
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "0",
        "--budget-shares",
        "1",
        "--hold-ms",
        "80",
    ]);
    let report = run_barrage(cfg(&mock.base, 4, 30, 1)).await.expect("barrage");
    assert_eq!(report["outcome"], "sit", "{report}");
    assert!(report["ok_count"].as_u64().unwrap() >= 1, "{report}");
    assert!(report["counts"]["post-sit"].as_u64().unwrap_or(0) >= 1);
    assert!(report["t_open"]["sent_ms"].is_number());
    assert!(report["t_open"]["note"]
        .as_str()
        .unwrap()
        .contains("half the RTT"));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn http_429_stops_the_burst() {
    let mock = spawn_mock(&["--t-open", "00:00:00", "--http-status", "429"]);
    let report = run_barrage(cfg(&mock.base, 2, 80, 1)).await.expect("barrage");
    assert_eq!(report["outcome"], "stopped", "{report}");
    assert_eq!(report["ok_count"], 0);
    assert!(report["counts"]["http_429"].as_u64().unwrap_or(0) >= 1);
    assert_eq!(report["stop_reason"], "http_429");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn saturated_shots_are_skipped_not_queued() {
    let mock = spawn_mock(&["--t-open", "23:59:59", "--hold-ms", "400"]);
    let report = run_barrage(cfg(&mock.base, 1, 40, 1)).await.expect("barrage");
    let saturated = report["saturated_count"].as_u64().unwrap();
    assert!(saturated > 5, "saturated {saturated}");
    let finished = report["shots"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|s| s["http_status"].is_number())
        .count();
    assert_eq!(finished, 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn interval_13021_is_counted_and_does_not_stop() {
    let mock = spawn_mock(&[
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "300",
        "--budget-shares",
        "1000",
        "--hold-ms",
        "60",
    ]);
    let report = run_barrage(cfg(&mock.base, 4, 25, 1)).await.expect("barrage");
    assert_eq!(report["outcome"], "sit", "{report}");
    assert!(report["count_13021"].as_u64().unwrap() >= 1, "{report}");
    assert!(report["first_13021_ms"].is_number());
    assert!(report["last_13021_ms"].is_number());
    assert_ne!(report["stop_reason"], "13021");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn offhours_probe_aborts_unless_the_first_shot_is_closed() {
    let open = spawn_mock(&["--t-open", "00:00:00", "--interval-ms", "0"]);
    let err = run_offhours_probe(OffhoursConfig {
        base_url: open.base.clone(),
        warm_path: "/health".into(),
        bearer: Some("tok".into()),
        extra_headers: Vec::new(),
        conns: 2,
        keepalive_ms: 60_000,
        roots: Roots::Native,
        prepared: prepared(&open.base),
        spacing_ms: 5,
        probe_duration_ms: 40,
        max_shots: 20,
        skip_window_check: true,
        gate_only: false,
        split: SplitOpts::fixed(1),
        allow_late: false,
        max_consecutive_unknown: 5,
        pin_scheduler_core: None,
        min_live_conns: None,
        spare_conns: 0,
        max_inflight: 0,
        stall_ms: 0,
        forced_offset: None,
    })
    .await
    .expect_err("open gate must abort");
    assert!(err.contains("aborted"), "{err}");

    let closed = spawn_mock(&["--t-open", "23:59:59"]);
    let report = run_offhours_probe(OffhoursConfig {
        base_url: closed.base.clone(),
        warm_path: "/health".into(),
        bearer: Some("tok".into()),
        extra_headers: Vec::new(),
        conns: 2,
        keepalive_ms: 60_000,
        roots: Roots::Native,
        prepared: prepared(&closed.base),
        spacing_ms: 5,
        probe_duration_ms: 40,
        max_shots: 30,
        skip_window_check: true,
        gate_only: false,
        split: SplitOpts::fixed(1),
        allow_late: false,
        max_consecutive_unknown: 5,
        pin_scheduler_core: None,
        min_live_conns: None,
        spare_conns: 0,
        max_inflight: 0,
        stall_ms: 0,
        forced_offset: None,
    })
    .await
    .expect("closed probe");
    assert_eq!(report["probe_gate"]["class"], "11000");
    assert_eq!(report["ok_count"], 0);
    assert!(report["count_13021"].is_number());
    assert!(report["send_return_us"]["p50"].is_number());
    assert!(report["send_return_us"]["p99"].is_number());
}

fn sized(base: &str, conns: usize, span_ms: i64) -> BarrageConfig {
    let mut cfg = cfg(base, conns, span_ms, 1);
    cfg.ready_ahead_ms = 900;
    cfg.split.measure = true;
    cfg.split.reserve = 0.0;
    cfg.split.isin = "IRO3MNJZ0001".into();
    cfg.split.symbol_name = "منجیل".into();
    cfg
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn equal_split_sits_five_then_7002() {
    let mock = spawn_mock(&[
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "0",
        "--buying-power-rials",
        "4000000000",
        "--max-volume",
        "300000",
        "--ceiling-price",
        "3050",
        "--hold-ms",
        "200",
    ]);
    let mut cfg = sized(&mock.base, 8, 40);
    cfg.split.reserve = 0.5;
    let report = run_barrage(cfg).await.expect("barrage");
    let (n, qty) = formula_auto(4_000_000_000.0, 3050.0, 300_000.0, 0.5);
    assert_eq!(report["size"]["n_orders"].as_u64().unwrap(), n, "{report}");
    assert_eq!(report["size"]["qty_each"].as_u64().unwrap(), qty, "{report}");
    assert_eq!(n, 5);
    assert_eq!(qty, 260_039);
    assert_eq!(report["ok_count"].as_u64().unwrap(), n, "{report}");
    assert!(
        report["counts"]["post-sit"].as_u64().unwrap_or(0) >= 1,
        "{report}"
    );
    assert_eq!(report["outcome"], "sit");
    let sits = report["sits"].as_array().unwrap();
    assert_eq!(sits.len(), n as usize);
    assert!(sits.iter().all(|sit| sit["qty"] == qty));
    assert_eq!(report["sit_qty_total"], n * qty);
    let tv = report["size"]["totalValue"].as_i64().unwrap();
    assert_eq!(report["sit_rials_committed"], (n as i64) * tv);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn forced_orders_cap_and_report_unused() {
    let mock = spawn_mock(&[
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "0",
        "--buying-power-rials",
        "4000000000",
        "--max-volume",
        "300000",
        "--ceiling-price",
        "3050",
        "--hold-ms",
        "200",
    ]);
    let mut cfg = sized(&mock.base, 3, 40);
    cfg.split.reserve = 0.5;
    cfg.split.orders = Some(3);
    let report = run_barrage(cfg).await.expect("barrage");
    assert_eq!(report["size"]["n_orders"], 3, "{report}");
    assert_eq!(report["size"]["qty_each"], 300_000, "{report}");
    assert_eq!(report["size"]["capped"], true, "{report}");
    assert_eq!(report["size"]["unused"], 1_245_030_160, "{report}");
    assert_eq!(report["ok_count"], 3, "{report}");
    assert_eq!(report["warn_ok_over_plan"], false, "{report}");
    assert!(report["sits"]
        .as_array()
        .unwrap()
        .iter()
        .all(|sit| sit["qty"] == 300_000));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn seven_thousand_two_before_any_ok_is_hard() {
    let mock = spawn_mock(&[
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "0",
        "--budget-shares",
        "0",
    ]);
    let mut cfg = cfg(&mock.base, 2, 80, 5);
    cfg.split.n_orders = 4;
    let report = run_barrage(cfg).await.expect("barrage");
    assert_eq!(report["outcome"], "hard", "{report}");
    assert_eq!(report["ok_count"], 0);
    assert_eq!(report["stop_reason"], "hard");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn burst_continues_until_the_nth_ok() {
    let mock = spawn_mock(&[
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "0",
        "--budget-shares",
        "100000",
    ]);
    let mut cfg = cfg(&mock.base, 1, 800, 10);
    cfg.split.n_orders = 3;
    cfg.split.max_sits = Some(1);
    let report = run_barrage(cfg).await.expect("barrage");
    assert_eq!(report["ok_count"], 3, "{report}");
    assert_eq!(report["stop_reason"], "sits", "{report}");
    assert_eq!(report["max_sits"], 1);
    assert_eq!(report["warn_ok_over_plan"], false);
}

fn unit_cost(price: f64) -> f64 {
    price * (1.0 + sarkhati_fire_engine::buy::DEFAULT_COMMISSION)
}

fn formula_auto(bp: f64, price: f64, max_qty: f64, reserve_pct: f64) -> (u64, u64) {
    let eff = bp * (1.0 - reserve_pct / 100.0);
    let n = (eff / (max_qty * unit_cost(price))).ceil() as u64;
    let qty = (eff / (n as f64 * unit_cost(price))).floor() as u64;
    (n, qty)
}

fn formula_orders(bp: f64, price: f64, reserve_pct: f64, n: u64) -> u64 {
    let eff = bp * (1.0 - reserve_pct / 100.0);
    (eff / (n as f64 * unit_cost(price))).floor() as u64
}

fn formula_qty_each(bp: f64, price: f64, reserve_pct: f64, qty: u64) -> u64 {
    let eff = bp * (1.0 - reserve_pct / 100.0);
    (eff / (qty as f64 * unit_cost(price))).floor() as u64
}

fn price_mock(price: &str) -> Vec<String> {
    [
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "0",
        "--buying-power-rials",
        "4000000000",
        "--max-volume",
        "300000",
        "--ceiling-price",
        price,
        "--hold-ms",
        "200",
    ]
    .into_iter()
    .map(str::to_string)
    .collect()
}

fn assert_exact(report: &serde_json::Value, n: u64, qty: u64) {
    assert_eq!(report["ok_count"].as_u64().unwrap(), n, "{report}");
    assert_eq!(report["size"]["n_orders"].as_u64().unwrap(), n, "{report}");
    assert_eq!(report["size"]["qty_each"].as_u64().unwrap(), qty, "{report}");
    let sits = report["sits"].as_array().unwrap();
    assert_eq!(sits.len(), n as usize, "{report}");
    assert!(sits.iter().all(|sit| sit["qty"] == qty), "{report}");
    assert!(
        report["counts"]["post-sit"].as_u64().unwrap_or(0) >= 1,
        "{report}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn auto_half_percent_sits_the_formula_count() {
    let args = price_mock("10000");
    let refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let mock = spawn_mock(&refs);
    let mut cfg = sized(&mock.base, 6, 40);
    cfg.split.reserve = 0.5;
    let report = run_barrage(cfg).await.expect("barrage");
    let (n, qty) = formula_auto(4_000_000_000.0, 10_000.0, 300_000.0, 0.5);
    assert_eq!((n, qty), (2, 198_279));
    assert_exact(&report, n, qty);
    assert_eq!(report["size"]["reserve_pct"], 0.5);
    assert_eq!(report["size"]["reserve_rials"], 20_000_000);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn five_orders_half_percent_sits_the_formula_qty() {
    let args = price_mock("10000");
    let refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let mock = spawn_mock(&refs);
    let mut cfg = sized(&mock.base, 8, 40);
    cfg.split.reserve = 0.5;
    cfg.split.orders = Some(5);
    let report = run_barrage(cfg).await.expect("barrage");
    let qty = formula_orders(4_000_000_000.0, 10_000.0, 0.5, 5);
    assert_eq!(qty, 79_311);
    assert_exact(&report, 5, qty);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn qty_each_sits_as_many_as_fit_and_prints_unused() {
    let args = price_mock("10000");
    let refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let mock = spawn_mock(&refs);
    let mut cfg = sized(&mock.base, 6, 40);
    cfg.split.reserve = 0.5;
    cfg.split.qty_each = Some(100_000);
    let report = run_barrage(cfg).await.expect("barrage");
    let n = formula_qty_each(4_000_000_000.0, 10_000.0, 0.5, 100_000);
    assert_eq!(n, 3);
    assert_exact(&report, n, 100_000);
    let tv = sarkhati_fire_engine::buy::calc_total_value(
        10_000,
        100_000,
        sarkhati_fire_engine::buy::DEFAULT_COMMISSION,
    );
    assert_eq!(
        report["size"]["unused"].as_i64().unwrap(),
        4_000_000_000 - (n as i64) * tv
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn orders_and_qty_each_together_refuse_when_they_do_not_fit() {
    let args = price_mock("10000");
    let refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let mock = spawn_mock(&refs);
    let mut cfg = sized(&mock.base, 2, 40);
    cfg.split.reserve = 0.5;
    cfg.split.orders = Some(5);
    cfg.split.qty_each = Some(100_000);
    let err = run_barrage(cfg).await.expect_err("must refuse");
    assert!(err.contains("3 orders of 100000 fit"), "{err}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn qty_each_above_max_volume_is_refused() {
    let args = price_mock("10000");
    let refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let mock = spawn_mock(&refs);
    let mut cfg = sized(&mock.base, 2, 40);
    cfg.split.reserve = 0.5;
    cfg.split.qty_each = Some(400_000);
    let err = run_barrage(cfg).await.expect_err("must refuse");
    assert!(err.contains("maxValidBuyVolume"), "{err}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn gate_only_stops_after_the_closed_shot() {
    let mock = spawn_mock(&["--t-open", "23:59:59"]);
    let report = run_offhours_probe(OffhoursConfig {
        base_url: mock.base.clone(),
        warm_path: "/health".into(),
        bearer: Some("tok".into()),
        extra_headers: Vec::new(),
        conns: 2,
        keepalive_ms: 60_000,
        roots: Roots::Native,
        prepared: prepared(&mock.base),
        spacing_ms: 5,
        probe_duration_ms: 500,
        max_shots: 50,
        skip_window_check: true,
        gate_only: true,
        split: SplitOpts::fixed(1),
        allow_late: false,
        max_consecutive_unknown: 5,
        pin_scheduler_core: None,
        min_live_conns: None,
        spare_conns: 0,
        max_inflight: 0,
        stall_ms: 0,
        forced_offset: None,
    })
    .await
    .expect("gate");
    assert_eq!(report["probe_gate"]["class"], "11000");
    assert_eq!(report["outcome"], "gate_only");
    assert_eq!(report["ok_count"], 0);
    assert!(report["shots"].is_null());
    assert!(report["gate_ms"].as_u64().unwrap() > 0);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ready_anchor_past_deadline_uses_warm_sizing() {
    let mock = spawn_mock(&[
        "--t-open",
        "23:59:59",
        "--interval-ms",
        "0",
        "--buying-power-rials",
        "4000000000",
        "--buying-power-later-rials",
        "1",
        "--max-volume",
        "300000",
        "--ceiling-price",
        "3050",
        "--size-hold-after",
        "3",
        "--size-hold-ms",
        "4000",
    ]);
    let now = server_now_ms(0.0);
    let mut cfg = sized(&mock.base, 4, 40);
    cfg.burst_start_ms = now + 1500;
    cfg.burst_end_ms = now + 1500 + 40;
    cfg.ready_ahead_ms = 1200;
    cfg.split.reserve = 0.0;
    let started = Instant::now();
    let report = run_barrage(cfg).await.expect("barrage");
    let elapsed = started.elapsed();
    assert!(
        elapsed < Duration::from_millis(6500),
        "burst waited on the ready read: {elapsed:?}"
    );
    assert_eq!(report["size_ready_fallback"], true, "{report}");
    assert!(report["size_read_warm_buying_ms"].as_u64().unwrap() < 2_000);
    assert!(report["size_read_ready_buying_ms"].is_null());
    let (n, qty) = formula_auto(4_000_000_000.0, 3050.0, 300_000.0, 0.0);
    assert_eq!(n, 5);
    assert_eq!(qty, 261_345);
    assert_eq!(report["size"]["n_orders"].as_u64().unwrap(), n, "{report}");
    assert_eq!(report["size"]["qty_each"].as_u64().unwrap(), qty, "{report}");
    assert!(report["drive"]["submitted"].as_u64().unwrap() > 0, "{report}");
    assert_eq!(report["ok_count"], 0);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn late_start_refuses_before_any_shot() {
    let mut cfg = cfg("http://127.0.0.1:9", 1, 200, 5);
    let now = server_now_ms(0.0);
    cfg.burst_start_ms = now - 5_000;
    cfg.burst_end_ms = now - 4_000;
    cfg.ready_ahead_ms = 200;
    cfg.allow_late = false;
    let err = run_barrage(cfg).await.expect_err("late");
    assert!(err.contains("past burst_start-ready_ahead"), "{err}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn allow_late_still_runs_a_window_already_in_the_past() {
    let mock = spawn_mock(&["--t-open", "23:59:59"]);
    let mut cfg = cfg(&mock.base, 1, 200, 5);
    let now = server_now_ms(0.0);
    cfg.burst_start_ms = now - 200;
    cfg.burst_end_ms = now - 50;
    cfg.ready_ahead_ms = 200;
    cfg.allow_late = true;
    let report = run_barrage(cfg).await.expect("override");
    assert!(report["drive"]["missed"].as_u64().unwrap() > 0, "{report}");
    assert_eq!(report["drive"]["submitted"], 0);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn http_401_and_403_stop() {
    for status in ["401", "403"] {
        let mock = spawn_mock(&["--t-open", "00:00:00", "--http-status", status]);
        let report = run_barrage(cfg(&mock.base, 2, 80, 1)).await.expect("barrage");
        assert_eq!(report["outcome"], "stopped", "{status} {report}");
        assert_eq!(report["ok_count"], 0);
        assert_eq!(report["stop_reason"], format!("http_{status}"));
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn unknown_streak_stops_at_the_limit() {
    let mock = spawn_mock(&[
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "0",
        "--reject-code",
        "9999",
    ]);
    let mut cfg = cfg(&mock.base, 1, 400, 20);
    cfg.max_consecutive_unknown = 5;
    cfg.split = SplitOpts::fixed(8);
    let report = run_barrage(cfg).await.expect("barrage");
    assert_eq!(report["stop_reason"], "unknown", "{report}");
    assert_eq!(report["outcome"], "hard", "{report}");
    assert_eq!(report["ok_count"], 0);
    assert!(report["counts"]["unknown"].as_u64().unwrap() >= 5, "{report}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn volume_7005_after_an_ok_is_post_sit() {
    let mock = spawn_mock(&[
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "0",
        "--budget-shares",
        "100000",
        "--reject-after",
        "1",
        "--reject-code",
        "7005",
    ]);
    let mut cfg = cfg(&mock.base, 1, 250, 40);
    cfg.split = SplitOpts::fixed(8);
    let report = run_barrage(cfg).await.expect("barrage");
    assert!(report["ok_count"].as_u64().unwrap() >= 1, "{report}");
    assert!(
        report["counts"]["post-sit"].as_u64().unwrap_or(0) >= 1,
        "{report}"
    );
    assert_eq!(report["outcome"], "sit", "{report}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn volume_7005_before_any_ok_is_hard() {
    let mock = spawn_mock(&[
        "--t-open",
        "00:00:00",
        "--interval-ms",
        "0",
        "--reject-code",
        "7005",
    ]);
    let mut cfg = cfg(&mock.base, 1, 80, 20);
    cfg.split = SplitOpts::fixed(4);
    let report = run_barrage(cfg).await.expect("barrage");
    assert_eq!(report["ok_count"], 0);
    assert_eq!(report["outcome"], "hard", "{report}");
    assert_eq!(report["stop_reason"], "hard");
    assert!(report["counts"]["7005"].as_u64().unwrap() >= 1, "{report}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn one_closed_conn_after_freeze_does_not_stop_the_burst() {
    let mock = spawn_mock(&["--t-open", "23:59:59", "--close-first", "1"]);
    let report = run_barrage(cfg(&mock.base, 4, 80, 5)).await.expect("barrage");
    assert!(report["drive"]["submitted"].as_u64().unwrap() > 1, "{report}");
    assert_ne!(report["stop_reason"], "majority_dead");
    assert_eq!(report["ok_count"], 0);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_only_conn_closing_stops_as_majority_dead() {
    let mock = spawn_mock(&["--t-open", "23:59:59", "--close-first", "1"]);
    let report = run_barrage(cfg(&mock.base, 1, 80, 5)).await.expect("barrage");
    assert_eq!(report["stop_reason"], "majority_dead", "{report}");
    assert_eq!(report["outcome"], "stopped");
    assert!(report["drive"]["submitted"].as_u64().unwrap() >= 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn goaway_with_an_error_code_stops() {
    rustls::crypto::ring::default_provider()
        .install_default()
        .ok();
    let certified = rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
    let cert_der = rustls::pki_types::CertificateDer::from(certified.cert.der().to_vec());
    let key = rustls::pki_types::PrivateKeyDer::Pkcs8(
        rustls::pki_types::PrivatePkcs8KeyDer::from(certified.signing_key.serialize_der()),
    );
    let mut server_cfg = rustls::ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(vec![cert_der.clone()], key)
        .unwrap();
    server_cfg.alpn_protocols = vec![b"h2".to_vec()];
    let acceptor = tokio_rustls::TlsAcceptor::from(std::sync::Arc::new(server_cfg));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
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
                let Ok(mut conn) = h2::server::handshake(tls).await else {
                    return;
                };
                while let Some(incoming) = conn.accept().await {
                    let Ok((req, mut respond)) = incoming else {
                        break;
                    };
                    if req.uri().path() == "/core/api/v2/order" {
                        conn.abrupt_shutdown(h2::Reason::INTERNAL_ERROR);
                        let _ = std::future::poll_fn(|cx| conn.poll_closed(cx)).await;
                        break;
                    }
                    let resp = http::Response::builder().status(200).body(()).unwrap();
                    if respond.send_response(resp, true).is_err() {
                        break;
                    }
                }
            });
        }
    });
    let mut roots = rustls::RootCertStore::empty();
    roots.add(cert_der).unwrap();
    let mut cfg = cfg(&format!("https://localhost:{port}"), 1, 80, 5);
    cfg.roots = Roots::Custom(roots);
    let report = run_barrage(cfg).await.expect("barrage");
    let reason = report["stop_reason"].as_str().unwrap_or("");
    assert!(reason.starts_with("goaway"), "{report}");
    assert_eq!(report["outcome"], "stopped");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn detached_write_is_the_default_path() {
    let mock = spawn_mock(&["--t-open", "23:59:59"]);
    let cfg = cfg(&mock.base, 2, 40, 5);
    assert!(cfg.detach_writes);
    let report = run_barrage(cfg).await.expect("detached");
    assert!(report["drive"]["submitted"].as_u64().unwrap() > 0, "{report}");
    assert!(report["handoff_us"]["n"].as_u64().unwrap() > 0, "{report}");
    assert!(report["flush_lag_ms"]["n"].as_u64().unwrap() > 0, "{report}");
}

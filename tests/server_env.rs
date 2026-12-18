//! Server environment checks. Offline tests always run.
//! Live reads are `#[ignore]` and refuse to start unless `LIVE_READONLY=1`.
//! They never pass `--confirm` and never request `/core/api/v2/order`.

use sarkhati_fire_engine::conn::reject_order_path;
use sarkhati_fire_engine::login::default_session_path;
use sarkhati_fire_engine::{libcurl_version, AuthToken, FIRE_EARLY_MS, WINDOW_OFFSETS_MS};
use chrono::{Datelike, TimeZone, Timelike, Utc};
use chrono_tz::Asia::Tehran;
use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

fn root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
}

fn release_bin() -> PathBuf {
    root().join("target/release/sarkhati-fire-engine")
}

fn walk_files(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(rd) = fs::read_dir(dir) else {
        return;
    };
    for ent in rd.flatten() {
        let path = ent.path();
        if path.is_dir() {
            walk_files(&path, out);
        } else {
            out.push(path);
        }
    }
}

/// Plan A is the morning barrage. Plan B is the legacy curl walk.
const PLAN_A: &[&str] = &[
    "--confirm",
    "--isin",
    "--symbol",
    "--conns",
    "--burst-start",
    "--burst-end",
    "--spacing-ms",
    "--max-shots",
    "--keepalive-ms",
    "--ready-ahead-ms",
    "--allow-late",
    "--report",
    "--print-size",
    "--reserve-pct",
];

const PLAN_B: &[&str] = &[
    "--legacy-fire",
    "--dry-run",
    "--gate",
    "--pre-queue-ms",
    "--cadence-ahead-ms",
    "--cadence-interval-ms",
    "--force",
];

#[test]
fn release_binary_is_newer_than_src_and_lists_plan_flags() {
    let bin = release_bin();
    let meta = fs::metadata(&bin).unwrap_or_else(|e| panic!("release binary missing: {e}"));
    let bin_time = meta.modified().unwrap();
    let mut src = Vec::new();
    walk_files(&root().join("src"), &mut src);
    assert!(!src.is_empty(), "src/ is empty");
    for path in &src {
        let t = fs::metadata(path).unwrap().modified().unwrap();
        assert!(
            bin_time >= t,
            "{} is newer than the release binary",
            path.display()
        );
    }
    let help = run_ro(&["fire", "--help"]);
    for flag in PLAN_A.iter().chain(PLAN_B.iter()) {
        assert!(help.contains(flag), "fire --help missing {flag}");
    }
}

#[test]
fn libcurl_impersonate_version_loads() {
    let v = libcurl_version();
    assert!(v.contains("8.15.0-IMPERSONATE"), "{v}");
    assert!(v.contains("BoringSSL"), "{v}");
    assert!(v.contains("nghttp2"), "{v}");
}

#[test]
fn policy_locks_stay_put() {
    assert_eq!(FIRE_EARLY_MS, 0.0);
    assert_eq!(WINDOW_OFFSETS_MS, [0, 350, 700]);
}

#[test]
fn order_path_is_rejected_as_warm_path() {
    assert!(reject_order_path("/core/api/v2/order").is_err());
    assert!(reject_order_path("/core/api/v2/order?x=1").is_err());
    assert!(reject_order_path("/health").is_ok());
}

#[test]
fn logs_and_reports_are_writable_and_disk_has_a_gigabyte() {
    for name in ["logs", "reports"] {
        let dir = root().join(name);
        assert!(dir.is_dir(), "{name}/ missing");
        let probe = dir.join(".write-probe");
        fs::write(&probe, b"ok").unwrap_or_else(|e| panic!("{name}/ not writable: {e}"));
        fs::remove_file(&probe).unwrap();
    }
    let out = Command::new("df")
        .args(["-B1", "--output=avail", "/"])
        .output()
        .expect("df");
    let text = String::from_utf8_lossy(&out.stdout);
    let avail: u64 = text
        .split_whitespace()
        .filter_map(|w| w.parse().ok())
        .next()
        .expect("df avail");
    assert!(avail > 1_000_000_000, "free bytes {avail}");
}

fn run_ro(args: &[&str]) -> String {
    assert!(
        args.iter().all(|a| *a != "--confirm" && *a != "--offhours-probe"),
        "read-only runner was given an order flag"
    );
    let out = Command::new(release_bin())
        .args(args)
        .output()
        .unwrap_or_else(|e| panic!("spawn {}: {e}", release_bin().display()));
    let text = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert!(
        out.status.success(),
        "command failed: {}\n{text}",
        args.join(" ")
    );
    assert!(
        !text.contains("/core/api/v2/order"),
        "order path showed up in output"
    );
    text
}

fn require_live() {
    match std::env::var("LIVE_READONLY") {
        Ok(v) if v == "1" => {}
        _ => panic!("live read refused: set LIVE_READONLY=1"),
    }
}

fn tehran_from_unix_ms(ms: i64) -> (u32, u32, u32) {
    let dt = Utc
        .timestamp_millis_opt(ms)
        .single()
        .expect("server timestamp")
        .with_timezone(&Tehran);
    (dt.hour(), dt.minute(), dt.second())
}

fn past_stop(hour: u32, minute: u32) -> bool {
    let mins = hour * 60 + minute;
    mins >= 8 * 60 + 30 && mins < 14 * 60
}

fn clock_probe(report: &Path) -> Value {
    let path = report.to_string_lossy().to_string();
    let _ = fs::remove_file(report);
    run_ro(&[
        "warm-probe",
        "--warm-path",
        "/health",
        "--clock-path",
        "/easy/api/account/server-time/{client_ms}",
        "--conns",
        "2",
        "--duration-s",
        "1",
        "--interval-ms",
        "1000",
        "--keepalive-ms",
        "60000",
        "--ntp",
        "--samples",
        "5",
        "--spacing-ms",
        "40",
        "--report",
        &path,
    ]);
    let raw = fs::read_to_string(report).expect("clock report");
    assert!(!raw.contains("/core/api/v2/order"));
    serde_json::from_str(&raw).expect("clock json")
}

/// One ignored test so the live reads stay in order and stop at 08:30 Tehran.
/// Covers server-time, the 20s h2 keepalive, buying power, symbol size, and chrony.
#[test]
#[ignore]
fn live_readonly_preflight() {
    require_live();
    let isin = std::env::var("ISIN").unwrap_or_else(|_| "IRO1FKHZ0001".into());
    let symbol = std::env::var("SYMBOL").unwrap_or_else(|_| "فخوز1".into());
    let report_dir = root().join("reports");
    let clock_path = report_dir.join("server-env-clock.json");
    let clock = clock_probe(&clock_path);
    let server_ms = clock["clock"]["server_timestamp"]
        .as_i64()
        .expect("serverTimestamp");
    let (hour, minute, second) = tehran_from_unix_ms(server_ms);
    println!("tehran={hour:02}:{minute:02}:{second:02} server_ms={server_ms}");
    let offset = clock["ntp"]["offset_ms"].as_f64().expect("offset_ms");
    let uncertainty = clock["ntp"]["uncertainty_ms"]
        .as_f64()
        .expect("uncertainty_ms");
    println!("offset_ms={offset} uncertainty_ms={uncertainty}");
    assert!(
        offset.abs() <= 200.0,
        "offset {offset} ms outside ±200"
    );
    assert!(clock["ntp"].get("min_rtt_ms").is_some());
    if past_stop(hour, minute) {
        panic!("stop: Tehran {hour:02}:{minute:02} is at or after 08:30");
    }
    let secs_to_stop = (8 * 60 + 30) * 60 - ((hour * 60 + minute) * 60 + second);
    if (0..25).contains(&secs_to_stop) {
        panic!("stop: {secs_to_stop}s left before 08:30, skipping the 20s keepalive");
    }

    let warm_path = report_dir.join("server-env-warm.json");
    let warm_s = warm_path.to_string_lossy().to_string();
    let _ = fs::remove_file(&warm_path);
    run_ro(&[
        "warm-probe",
        "--warm-path",
        "/health",
        "--conns",
        "2",
        "--duration-s",
        "20",
        "--interval-ms",
        "1000",
        "--keepalive-ms",
        "60000",
        "--report",
        &warm_s,
    ]);
    let warm: Value = serde_json::from_str(&fs::read_to_string(&warm_path).unwrap()).unwrap();
    assert!(!warm.to_string().contains("/core/api/v2/order"));
    assert_eq!(warm["alpn"].as_str(), Some("h2"));
    assert_eq!(warm["new_tcp_connects"].as_u64(), Some(0));
    assert_eq!(warm["new_tls_handshakes"].as_u64(), Some(0));
    let p50 = warm["warm"]["p50"].as_f64().unwrap();
    let p99 = warm["warm"]["p99"].as_f64().unwrap();
    println!("alpn=h2 handshakes=0 p50={p50} p99={p99}");
    assert!(p99 < 300.0, "health p99 {p99} ms");

    let auth = AuthToken::from_cache(&default_session_path()).expect("session");
    assert!(auth.is_valid(), "session token is not valid");
    let now = Utc::now().with_timezone(&Tehran);
    let nine = Tehran
        .with_ymd_and_hms(now.year(), now.month(), now.day(), 9, 0, 0)
        .single()
        .expect("09:00");
    println!(
        "token_valid=true expires_at_unix_ms={} nine_unix_ms={}",
        auth.expires_at,
        nine.timestamp_millis()
    );
    assert!(
        auth.expires_at as i64 > nine.timestamp_millis(),
        "token expires at {} before 09:00 Tehran",
        auth.expires_at
    );

    let size = run_ro(&[
        "fire",
        "--print-size",
        "--isin",
        &isin,
        "--symbol",
        &symbol,
    ]);
    println!("{size}");
    let size_line = size
        .lines()
        .find(|l| l.starts_with("size "))
        .expect("size line");
    let buying_power = field_u64(size_line, "buying_power");
    let price = field_u64(size_line, "price");
    let max_qty = field_u64(size_line, "max_qty");
    assert!(buying_power > 0, "buying power {buying_power}");
    assert!(price > 0, "ceiling {price}");
    assert!(max_qty > 0, "maxValidBuyVolume {max_qty}");
    let auto = size
        .lines()
        .find(|l| l.starts_with("auto "))
        .expect("auto plan");
    let n_orders = field_u64(auto, "n_orders");
    let qty_each = field_u64(auto, "qty_each");
    assert!(n_orders >= 1);
    assert!((1..=max_qty).contains(&qty_each), "qty_each {qty_each} max {max_qty}");

    let chrony = Command::new("chronyc")
        .arg("tracking")
        .output()
        .expect("chronyc");
    let chrony_text = String::from_utf8_lossy(&chrony.stdout).into_owned();
    println!("{chrony_text}");
    assert!(chrony.status.success(), "chronyc tracking failed");
    let leap = chrony_text
        .lines()
        .find(|l| l.contains("Leap status"))
        .unwrap_or("");
    assert!(
        leap.contains("Normal"),
        "leap status is not Normal: {leap}"
    );
    if let Some(ms) = system_time_offset_ms(&chrony_text) {
        println!("chrony_system_time_ms={ms}");
        if ms.abs() > 5.0 {
            println!("WARN chrony |offset| {ms} ms is above 5");
        }
    }
}

fn field_u64(line: &str, key: &str) -> u64 {
    line.split_whitespace()
        .find_map(|part| {
            let rest = part.strip_prefix(&format!("{key}="))?;
            let num = rest.trim_end_matches('%');
            num.parse().ok()
        })
        .unwrap_or_else(|| panic!("{key} missing in {line}"))
}

fn system_time_offset_ms(text: &str) -> Option<f64> {
    let line = text.lines().find(|l| l.contains("System time"))?;
    let secs: f64 = line.split_whitespace().find_map(|w| w.parse().ok())?;
    let ms = secs * 1000.0;
    if line.contains("fast") {
        Some(-ms)
    } else {
        Some(ms)
    }
}

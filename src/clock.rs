//! Clock / wait / offset — port of the pure parts of `collector/server_clock.py`
//! plus engine policy constants. No network.
//!
//! Wall clock for wait is CLOCK_REALTIME as disciplined by chrony, plus the
//! leftover `current_correction` from `chronyc -c tracking`. That residual is
//! **not** `FIRE_EARLY_MS` (stays 0) and is not Mofid `diff`.

use chrono::{DateTime, Datelike, Duration as ChronoDuration, TimeZone, Timelike};
use chrono_tz::{Asia::Tehran, Tz};
use std::process::Command;
use std::sync::atomic::{AtomicI64, Ordering};
use std::thread;
use std::time::{Duration, Instant};

/// Cached `chronyc tracking` system-time correction (ns). Added in `wall_time_ns`.
static CHRONY_RESIDUAL_NS: AtomicI64 = AtomicI64::new(0);

pub const CHRONY_NOTE: &str = "do_not_apply: chrony residual is CLOCK_REALTIME correction only. \
FIRE_EARLY_MS stays 0. Mofid diff remains the OMS wait offset.";
const CHRONY_RESIDUAL_CAP_NS: i64 = 50_000_000; // 50ms — never feed a step into the spin

pub use crate::policy::{
    FIRE_EARLY_MS, ONE_WAY_JITTER_MAX_MS, RANK_PER_MS, RANK_UNCERTAINTY_PER_MS, W1_OFFSET_MS,
    W2_OFFSET_MS, W3_OFFSET_MS, WINDOW_OFFSETS_MS,
};

/// Broker offsets on healthy runs sit inside ±10 ms and chrony keeps the local
/// clock under 1 ms. Anything past this is a slow probe, not a real offset.
pub const CLOCK_SANITY_MAX_MS: f64 = 50.0;
/// Manual offset override. CLI `--offset-ms` wins over this.
pub const OFFSET_ENV_VAR: &str = "SARKHATI_OFFSET_MS";

/// Short git SHA (and optional `-dirty`) baked in by `build.rs`.
pub fn engine_build() -> &'static str {
    option_env!("ENGINE_BUILD").unwrap_or("unknown")
}
pub const SEQUENTIAL_RESYNC_THRESHOLDS_S: [f64; 2] = [5.0, 0.3];
pub const RESYNC_SKIP_RTT_MS: f64 = 30.0;
/// Engine passes this into wait (not the 400ms helper default in server_clock.py).
pub const WAIT_RESYNC_BUDGET_MS: f64 = 200.0;
pub const LIVE_PAST_GATE_ABORT_MS: f64 = 2000.0;
pub const SPIN_REMAINING_MS: f64 = 20.0;
pub const MIN_INTERVAL_MS: i64 = W2_OFFSET_MS as i64;
const RTT_TRIM_P: f64 = 0.90;

#[derive(Clone, Debug, PartialEq)]
pub struct ClockSample {
    pub client_ms: i64,
    pub server_timestamp_ms: i64,
    pub diff_ms: i64,
    pub rtt_ms: f64,
    pub curl_timing: Option<CurlTiming>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct CurlTiming {
    pub namelookup_ms: Option<f64>,
    pub connect_ms: Option<f64>,
    pub appconnect_ms: Option<f64>,
    pub pretransfer_ms: Option<f64>,
    pub starttransfer_ms: Option<f64>,
    pub total_ms: Option<f64>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct InfraClockReport {
    pub n_samples: usize,
    pub min_index: usize,
    pub python_rtt_ms: f64,
    pub network_rtt_ms: f64,
    pub one_way_ms: f64,
    pub ntp_drift_ms: f64,
    pub mofid_diff_ms: f64,
    pub note: &'static str,
}

const INFRA_NOTE: &str = "observability only — ntp_drift is mofid diff minus one_way of the \
min-delay sample. Do NOT subtract one_way again from fire_early; \
the live offset already bundles one_way.";

#[derive(Debug, Clone)]
pub struct WaitConfig {
    pub fire_early_ms: f64,
    pub resync_thresholds_s: Vec<f64>,
    pub resync_budget_ms: f64,
    /// A forced offset pins every resync to the forced value.
    pub forced_offset: Option<ForcedOffset>,
}

impl Default for WaitConfig {
    fn default() -> Self {
        Self {
            fire_early_ms: FIRE_EARLY_MS,
            resync_thresholds_s: SEQUENTIAL_RESYNC_THRESHOLDS_S.to_vec(),
            resync_budget_ms: WAIT_RESYNC_BUDGET_MS,
            forced_offset: None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OffsetSource {
    Measured,
    Reprobe,
    Zeroed,
    Forced,
}

impl OffsetSource {
    pub fn as_str(self) -> &'static str {
        match self {
            OffsetSource::Measured => "measured",
            OffsetSource::Reprobe => "reprobe",
            OffsetSource::Zeroed => "zeroed",
            OffsetSource::Forced => "forced",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ForcedFrom {
    Cli,
    Env,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct ForcedOffset {
    pub ms: f64,
    pub from: ForcedFrom,
}

/// Output of `apply_sanitize_offset`. `final_ms` is the only value scheduling may use.
/// `reason` is set exactly when `final_ms` is not the raw measurement, or is forced.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct OffsetDecision {
    pub raw_ms: f64,
    pub reprobe_ms: Option<f64>,
    pub final_ms: f64,
    pub source: OffsetSource,
    pub reason: Option<&'static str>,
}

impl OffsetDecision {
    /// `clock_warning` report object, or `None` when the raw measurement was used as-is.
    pub fn warning_json(&self) -> Option<serde_json::Value> {
        let reason = self.reason?;
        Some(serde_json::json!({
            "raw_offset_ms": self.raw_ms,
            "reprobe_ms": self.reprobe_ms,
            "final_offset_ms": self.final_ms,
            "reason": reason,
            "limit_ms": CLOCK_SANITY_MAX_MS,
        }))
    }
}

/// One stderr line whenever an offset is rejected, zeroed or forced.
pub fn log_offset_decision(context: &str, d: &OffsetDecision) {
    let Some(reason) = d.reason else {
        return;
    };
    let reprobe = match d.reprobe_ms {
        Some(v) => format!(" reprobe={v:+.3}ms"),
        None => String::new(),
    };
    eprintln!(
        "CLOCK offset {context}: raw={:+.3}ms{reprobe} -> final={:+.3}ms source={} reason={reason} (limit ±{CLOCK_SANITY_MAX_MS}ms)",
        d.raw_ms,
        d.final_ms,
        d.source.as_str(),
    );
}

#[derive(Debug)]
pub enum ClockError {
    BadHms(String),
    EmptySamples,
    AmbiguousLocalTime,
}

impl std::fmt::Display for ClockError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ClockError::BadHms(s) => write!(f, "bad HMS {s}"),
            ClockError::EmptySamples => write!(f, "empty clock samples"),
            ClockError::AmbiguousLocalTime => write!(f, "ambiguous Tehran local time"),
        }
    }
}

impl std::error::Error for ClockError {}

#[derive(Clone, Debug, PartialEq)]
pub struct ChronyStatus {
    pub source: String,
    pub stratum: u32,
    pub residual_ns: i64,
    pub last_offset_ns: i64,
    pub rms_offset_ns: i64,
    pub leap: String,
    pub synced: bool,
    pub applied_residual_ns: i64,
    pub note: &'static str,
}

fn chrony_disabled() -> bool {
    matches!(
        std::env::var("SARKHATI_CHRONY").ok().as_deref(),
        Some("0") | Some("false") | Some("off")
    )
}

fn sec_to_ns(sec: f64) -> i64 {
    (sec * 1_000_000_000.0).round() as i64
}

/// Parse one `chronyc -n -c tracking` line.
///
/// Ubuntu 22.04 chrony 4.2 (14 fields): `refid,ip,stratum,reftime,system_time,...`
/// Older 13-field CSV: `refid,stratum,reftime,system_time,...`
/// `system_time` is `current_correction` seconds; positive → system clock slow of NTP.
pub fn parse_chronyc_tracking_csv(line: &str) -> Option<ChronyStatus> {
    let line = line.trim();
    if line.is_empty() {
        return None;
    }
    let parts: Vec<&str> = line.split(',').collect();
    if parts.len() < 13 {
        return None;
    }
    let leap = parts[parts.len() - 1].trim().to_string();
    let (source, stratum_s, residual_s, last_s, rms_s) = if parts.len() >= 14 {
        (
            parts[1].trim().to_string(),
            parts[2],
            parts[4],
            parts[5],
            parts[6],
        )
    } else {
        (parts[0].trim().to_string(), parts[1], parts[3], parts[4], parts[5])
    };
    let source = if source.is_empty() {
        parts[0].trim().to_string()
    } else {
        source
    };
    let stratum: u32 = stratum_s.trim().parse().ok()?;
    let residual_ns = sec_to_ns(residual_s.trim().parse().ok()?);
    let last_offset_ns = sec_to_ns(last_s.trim().parse().ok()?);
    let rms_offset_ns = sec_to_ns(rms_s.trim().parse().ok()?);
    let leap_ok = leap.eq_ignore_ascii_case("Normal");
    let synced = leap_ok && (1..16).contains(&stratum);
    Some(ChronyStatus {
        source,
        stratum,
        residual_ns,
        last_offset_ns,
        rms_offset_ns,
        leap,
        synced,
        applied_residual_ns: 0,
        note: CHRONY_NOTE,
    })
}

fn apply_chrony_residual(st: &mut ChronyStatus) {
    let mut apply = 0i64;
    if st.synced && st.residual_ns.abs() <= CHRONY_RESIDUAL_CAP_NS {
        apply = st.residual_ns;
    }
    st.applied_residual_ns = apply;
    CHRONY_RESIDUAL_NS.store(apply, Ordering::Relaxed);
}

fn skipped_chrony(reason: &str) -> ChronyStatus {
    CHRONY_RESIDUAL_NS.store(0, Ordering::Relaxed);
    ChronyStatus {
        source: reason.into(),
        stratum: 0,
        residual_ns: 0,
        last_offset_ns: 0,
        rms_offset_ns: 0,
        leap: "skipped".into(),
        synced: false,
        applied_residual_ns: 0,
        note: CHRONY_NOTE,
    }
}

/// Read `chronyc -n -c tracking` once (not in the T0 spin).
pub fn refresh_chrony_clock() -> ChronyStatus {
    if chrony_disabled() {
        return skipped_chrony("SARKHATI_CHRONY=0");
    }
    let output = Command::new("chronyc").args(["-n", "-c", "tracking"]).output();
    let output = match output {
        Ok(o) if o.status.success() => o,
        Ok(_) => return skipped_chrony("chronyc-tracking-failed"),
        Err(_) => return skipped_chrony("chronyc-missing"),
    };
    let stdout = String::from_utf8_lossy(&output.stdout);
    let line = stdout.lines().find(|l| !l.trim().is_empty());
    let mut st = match line.and_then(parse_chronyc_tracking_csv) {
        Some(s) => s,
        None => return skipped_chrony("chronyc-parse-failed"),
    };
    apply_chrony_residual(&mut st);
    st
}

pub fn print_chrony_status(st: &ChronyStatus) {
    println!("Chrony");
    println!("  source={}", st.source);
    println!("  stratum={}", st.stratum);
    println!("  leap={}", st.leap);
    println!("  synced={}", st.synced);
    println!("  residual_ms={:.6}", st.residual_ns as f64 / 1e6);
    println!(
        "  applied_residual_ms={:.6}",
        st.applied_residual_ns as f64 / 1e6
    );
    println!("  last_offset_ms={:.6}", st.last_offset_ns as f64 / 1e6);
    println!("  rms_offset_ms={:.6}", st.rms_offset_ns as f64 / 1e6);
    println!("  FIRE_EARLY_MS={} (unchanged)", FIRE_EARLY_MS);
    println!("  note={}", st.note);
}

/// Kernel `CLOCK_REALTIME` (chrony slews this). Residual is added in `wall_time_ns`.
pub fn clock_realtime_ns() -> i64 {
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    let rc = unsafe { libc::clock_gettime(libc::CLOCK_REALTIME, &mut ts) };
    if rc != 0 {
        panic!("clock_gettime(CLOCK_REALTIME) failed");
    }
    (ts.tv_sec as i64)
        .saturating_mul(1_000_000_000)
        .saturating_add(ts.tv_nsec as i64)
}

pub fn wall_time_ns() -> i64 {
    clock_realtime_ns().saturating_add(CHRONY_RESIDUAL_NS.load(Ordering::Relaxed))
}

/// `CLOCK_MONOTONIC` nanoseconds — same clock as `bpf_ktime_get_ns`.
pub fn monotonic_ns() -> i64 {
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    let rc = unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut ts) };
    if rc != 0 {
        panic!("clock_gettime(CLOCK_MONOTONIC) failed");
    }
    (ts.tv_sec as i64)
        .saturating_mul(1_000_000_000)
        .saturating_add(ts.tv_nsec as i64)
}

pub fn wall_time_ms() -> i64 {
    wall_time_ns() / 1_000_000
}

pub fn server_now_ms(offset_ms: f64) -> i64 {
    (wall_time_ms() as f64 + offset_ms.trunc()) as i64
}

pub fn server_now_ns(offset_ms: f64) -> i64 {
    wall_time_ns() + (offset_ms * 1_000_000.0).trunc() as i64
}

/// `int(target_server_ms) * 1_000_000 - int(fire_early_ms * 1_000_000)`.
pub fn fire_deadline_ns(target_server_ms: i64, fire_early_ms: f64) -> i64 {
    target_server_ms * 1_000_000 - (fire_early_ms * 1_000_000.0).trunc() as i64
}

pub fn w1_wait_target_ms(gate_ms: i64, fire_early_test_ms: i64) -> i64 {
    gate_ms - fire_early_test_ms.max(0)
}

pub fn should_skip_resync_rtt(rtt_ms: Option<f64>) -> bool {
    match rtt_ms {
        None => false,
        Some(rtt) => rtt > RESYNC_SKIP_RTT_MS,
    }
}

/// `valid` for Probe C: stable RTT *and* predictable one-way.
pub fn probe_metrics_valid(srtt_ms: f64, one_way_jitter_ms: f64) -> bool {
    srtt_ms < RESYNC_SKIP_RTT_MS && one_way_jitter_ms < ONE_WAY_JITTER_MAX_MS
}

pub fn rank_uncertainty_ms(one_way_jitter_ms: f64) -> f64 {
    one_way_jitter_ms * RANK_PER_MS
}

pub fn sample_median(samples: &[f64]) -> f64 {
    if samples.is_empty() {
        return 0.0;
    }
    median(samples)
}

pub fn sample_std_dev(samples: &[f64]) -> f64 {
    if samples.len() < 2 {
        return 0.0;
    }
    let mean = samples.iter().sum::<f64>() / samples.len() as f64;
    let var = samples.iter().map(|x| (x - mean).powi(2)).sum::<f64>() / (samples.len() - 1) as f64;
    var.sqrt()
}

pub fn should_abort_live_for_past_gate(
    lag_ms: f64,
    confirm: bool,
    practice: bool,
    dry_run: bool,
) -> bool {
    if !confirm || practice || dry_run {
        return false;
    }
    lag_ms > LIVE_PAST_GATE_ABORT_MS
}

fn offset_in_range(offset_ms: f64) -> bool {
    offset_ms.abs() <= CLOCK_SANITY_MAX_MS
}

/// The single gate every scheduling offset passes through.
///
/// `reprobe` is `Some(Ok(new))` after a successful extra probe, `Some(Err(()))`
/// if it failed, `None` if none was taken. `previous` is the decision in effect
/// before a resync; an out-of-range resync keeps it instead of zeroing.
///
/// Forced wins. Then an in-range raw value. Then an in-range reprobe. Then the
/// previous decision. Otherwise 0.0: the chrony-synced local clock.
pub fn apply_sanitize_offset(
    offset_ms: f64,
    reprobe: Option<Result<f64, ()>>,
    forced: Option<ForcedOffset>,
    previous: Option<&OffsetDecision>,
) -> OffsetDecision {
    let reprobe_ms = match reprobe {
        Some(Ok(v)) => Some(v),
        Some(Err(())) | None => None,
    };
    let decide = |final_ms, source, reason| OffsetDecision {
        raw_ms: offset_ms,
        reprobe_ms,
        final_ms,
        source,
        reason,
    };
    if let Some(f) = forced {
        let reason = match f.from {
            ForcedFrom::Cli => "forced_cli",
            ForcedFrom::Env => "forced_env",
        };
        return decide(f.ms, OffsetSource::Forced, Some(reason));
    }
    if offset_in_range(offset_ms) {
        return decide(offset_ms, OffsetSource::Measured, None);
    }
    if let Some(v) = reprobe_ms.filter(|v| offset_in_range(*v)) {
        return decide(v, OffsetSource::Reprobe, Some("reprobe_accepted"));
    }
    if let Some(prev) = previous {
        return decide(prev.final_ms, prev.source, Some("resync_rejected"));
    }
    decide(0.0, OffsetSource::Zeroed, Some("out_of_range_zeroed"))
}

pub fn offset_needs_reprobe(offset_ms: f64) -> bool {
    !offset_in_range(offset_ms)
}

/// CLI beats env. A missing key is measured. An empty / blank / non-finite
/// value is an error — never silently ignored.
pub fn resolve_forced_offset(
    cli_ms: Option<f64>,
    env_value: Option<&str>,
) -> Result<Option<ForcedOffset>, String> {
    if let Some(ms) = cli_ms {
        if !ms.is_finite() {
            return Err(format!("--offset-ms {ms} is not a finite number"));
        }
        return Ok(Some(ForcedOffset {
            ms,
            from: ForcedFrom::Cli,
        }));
    }
    let Some(raw) = env_value else {
        return Ok(None);
    };
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(format!(
            "{OFFSET_ENV_VAR} is set but empty; pass a finite number or unset the variable"
        ));
    }
    match trimmed.parse::<f64>() {
        Ok(ms) if ms.is_finite() => Ok(Some(ForcedOffset {
            ms,
            from: ForcedFrom::Env,
        })),
        _ => Err(format!("{OFFSET_ENV_VAR}={trimmed:?} is not a finite number")),
    }
}

/// `--env-file` (dotenv override semantics) beats the process environment.
/// Reads only `SARKHATI_OFFSET_MS`; the process environment is not modified.
pub fn forced_offset_from_env(
    cli_ms: Option<f64>,
    env_file: Option<&std::path::Path>,
) -> Result<Option<ForcedOffset>, String> {
    if cli_ms.is_some() {
        return resolve_forced_offset(cli_ms, None);
    }
    let from_file = match env_file {
        Some(path) => crate::login::env_file_var(path, OFFSET_ENV_VAR).map_err(|e| e.to_string())?,
        None => None,
    };
    let value = from_file.or_else(|| std::env::var(OFFSET_ENV_VAR).ok());
    resolve_forced_offset(None, value.as_deref())
}

/// Inverse of `server_now_ms`: the pure wall-clock ms behind a stamped server ms.
pub fn server_to_local_ms(server_ms: i64, offset_ms: f64) -> i64 {
    server_ms - offset_ms.trunc() as i64
}

fn parse_hms(hms: &str) -> Result<(u32, u32, u32, u32), ClockError> {
    let parts: Vec<&str> = hms.split(':').collect();
    if parts.len() < 2 || parts.len() > 3 {
        return Err(ClockError::BadHms(hms.to_string()));
    }
    let h: u32 = parts[0]
        .parse()
        .map_err(|_| ClockError::BadHms(hms.to_string()))?;
    let m: u32 = parts[1]
        .parse()
        .map_err(|_| ClockError::BadHms(hms.to_string()))?;
    let (s, millis) = if parts.len() == 3 {
        parse_sec_frac(hms, parts[2])?
    } else {
        (0, 0)
    };
    Ok((h, m, s, millis))
}

/// `59` → 0 ms. `.9` / `.90` / `.900` → 900 ms. Four or more fractional digits error.
fn parse_sec_frac(hms: &str, token: &str) -> Result<(u32, u32), ClockError> {
    let bad = || ClockError::BadHms(hms.to_string());
    let (sec_txt, frac) = match token.split_once('.') {
        Some((sec, frac)) => {
            if frac.is_empty() || frac.len() > 3 || !frac.bytes().all(|b| b.is_ascii_digit()) {
                return Err(ClockError::BadHms(format!(
                    "{hms}: fractional seconds take 1 to 3 digits"
                )));
            }
            (sec, Some(frac))
        }
        None => (token, None),
    };
    if sec_txt.is_empty() || !sec_txt.bytes().all(|b| b.is_ascii_digit()) {
        return Err(bad());
    }
    let s: u32 = sec_txt.parse().map_err(|_| bad())?;
    let millis = match frac {
        None => 0,
        Some(frac) => {
            let mut padded = [b'0'; 3];
            padded[..frac.len()].copy_from_slice(frac.as_bytes());
            let text = std::str::from_utf8(&padded).expect("ascii digits");
            text.parse::<u32>().map_err(|_| bad())?
        }
    };
    Ok((s, millis))
}

/// Tehran wall time of an epoch millisecond, including the millisecond field.
pub fn format_tehran_millis(ms: i64) -> String {
    let Some(utc) = DateTime::from_timestamp_millis(ms) else {
        return ms.to_string();
    };
    let dt = utc.with_timezone(&Tehran);
    format!(
        "{:04}-{:02}-{:02} {:02}:{:02}:{:02}.{:03}",
        dt.year(),
        dt.month(),
        dt.day(),
        dt.hour(),
        dt.minute(),
        dt.second(),
        dt.timestamp_subsec_millis()
    )
}

fn tehran_now() -> DateTime<Tz> {
    Tehran.from_utc_datetime(&chrono::Utc::now().naive_utc())
}

pub fn tehran_hms_to_server_ms(
    hms: &str,
    _offset_ms: f64,
    day: Option<DateTime<Tz>>,
) -> Result<i64, ClockError> {
    let (h, m, s, millis) = parse_hms(hms)?;
    let now = day.unwrap_or_else(tehran_now);
    let naive = now
        .date_naive()
        .and_hms_milli_opt(h, m, s, millis)
        .ok_or_else(|| ClockError::BadHms(hms.to_string()))?;
    let target = Tehran
        .from_local_datetime(&naive)
        .single()
        .ok_or(ClockError::AmbiguousLocalTime)?;
    Ok(target.timestamp_millis())
}

pub fn ms_past_tehran_hms(
    hms: &str,
    offset_ms: f64,
    now_ms: Option<i64>,
    day: Option<DateTime<Tz>>,
) -> Result<f64, ClockError> {
    let target = tehran_hms_to_server_ms(hms, offset_ms, day)?;
    let now = now_ms.unwrap_or_else(|| server_now_ms(offset_ms));
    Ok((now - target) as f64)
}

pub fn observe_gate_window_ms(
    from_hms: &str,
    until_hms: &str,
    now: Option<DateTime<Tz>>,
    next_session: bool,
) -> Result<(i64, i64), ClockError> {
    let now = now.unwrap_or_else(tehran_now);
    let mut start = tehran_hms_to_server_ms(from_hms, 0.0, Some(now))?;
    let mut end = tehran_hms_to_server_ms(until_hms, 0.0, Some(now))?;
    if start >= end {
        return Err(ClockError::BadHms(format!(
            "--from {from_hms} must be before --until {until_hms}"
        )));
    }
    let now_ms = now.timestamp_millis();
    if next_session && now_ms >= end {
        let nxt = now + ChronoDuration::days(1);
        start = tehran_hms_to_server_ms(from_hms, 0.0, Some(nxt))?;
        end = tehran_hms_to_server_ms(until_hms, 0.0, Some(nxt))?;
    }
    Ok((start, end))
}

fn percentile(samples: &[f64], p: f64) -> Result<f64, ClockError> {
    if samples.is_empty() {
        return Err(ClockError::EmptySamples);
    }
    let mut xs = samples.to_vec();
    xs.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    if xs.len() == 1 {
        return Ok(xs[0]);
    }
    let idx = (xs.len() - 1) as f64 * p;
    let lo = idx.floor() as usize;
    let hi = idx.ceil() as usize;
    if lo == hi {
        return Ok(xs[lo]);
    }
    let w = idx - lo as f64;
    Ok(xs[lo] * (1.0 - w) + xs[hi] * w)
}

fn median(samples: &[f64]) -> f64 {
    let mut xs = samples.to_vec();
    xs.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let n = xs.len();
    if n % 2 == 1 {
        xs[n / 2]
    } else {
        (xs[n / 2 - 1] + xs[n / 2]) / 2.0
    }
}

pub fn robust_offset_from_samples(
    batch: &[ClockSample],
) -> Result<(f64, f64, usize), ClockError> {
    if batch.is_empty() {
        return Err(ClockError::EmptySamples);
    }
    if batch.len() == 1 {
        let s = &batch[0];
        return Ok((s.diff_ms as f64, s.rtt_ms, 1));
    }
    let rtts: Vec<f64> = batch.iter().map(|s| s.rtt_ms).collect();
    let p90 = percentile(&rtts, RTT_TRIM_P)?;
    let kept: Vec<&ClockSample> = batch.iter().filter(|s| s.rtt_ms <= p90).collect();
    let kept = if kept.is_empty() {
        batch.iter().collect()
    } else {
        kept
    };
    let diffs: Vec<f64> = kept.iter().map(|s| s.diff_ms as f64).collect();
    let rtt_kept: Vec<f64> = kept.iter().map(|s| s.rtt_ms).collect();
    Ok((median(&diffs), median(&rtt_kept), kept.len()))
}

pub fn sample_network_rtt_ms(sample: &ClockSample) -> f64 {
    if let Some(ct) = &sample.curl_timing {
        if let (Some(start), Some(pre)) = (ct.starttransfer_ms, ct.pretransfer_ms) {
            return (start - pre).max(0.0);
        }
    }
    sample.rtt_ms
}

pub fn min_delay_sample(batch: &[ClockSample]) -> Result<&ClockSample, ClockError> {
    batch
        .iter()
        .min_by(|a, b| {
            sample_network_rtt_ms(a)
                .partial_cmp(&sample_network_rtt_ms(b))
                .unwrap_or(std::cmp::Ordering::Equal)
        })
        .ok_or(ClockError::EmptySamples)
}

pub fn infra_clock_from_samples(batch: &[ClockSample]) -> Result<InfraClockReport, ClockError> {
    let winner = min_delay_sample(batch)?;
    let min_index = batch
        .iter()
        .position(|s| std::ptr::eq(s, winner))
        .unwrap()
        + 1;
    let network = sample_network_rtt_ms(winner);
    let one_way = network / 2.0;
    Ok(InfraClockReport {
        n_samples: batch.len(),
        min_index,
        python_rtt_ms: round3(winner.rtt_ms),
        network_rtt_ms: round3(network),
        one_way_ms: round3(one_way),
        ntp_drift_ms: round3(winner.diff_ms as f64 - one_way),
        mofid_diff_ms: winner.diff_ms as f64,
        note: INFRA_NOTE,
    })
}

fn round3(x: f64) -> f64 {
    (x * 1000.0).round() / 1000.0
}

/// Block until estimated server time reaches `target - fire_early_ms`.
///
/// Local wall is chrony (`CLOCK_REALTIME` + leftover correction). `offset_ms`
/// is still Mofid `diff`. `fire_early_ms` stays 0 — residual is not early-fire.
/// Chrony is sampled once here, never inside the T0 spin.
///
/// `on_final_seconds(rem_s) -> Option<new_offset_ms>` mirrors Python.
pub fn wait_until_server_ms(
    target_server_ms: i64,
    offset_ms: f64,
    cfg: &WaitConfig,
    on_final_seconds: Option<&mut dyn FnMut(f64) -> Option<f64>>,
) -> (f64, f64) {
    wait_until_server_ms_with(
        target_server_ms,
        offset_ms,
        cfg,
        on_final_seconds,
        |offset| server_now_ns(offset),
        |d| thread::sleep(d),
    )
}

/// Same as `wait_until_server_ms`, with injectable clock and sleep for tests.
///
/// `now_ns(offset_ms)` must return estimated server time in nanoseconds, the
/// same contract as `server_now_ns`. Production passes wall+offset; tests pass
/// a fake timeline so the path stays deterministic (no real sleeps).
pub fn wait_until_server_ms_with(
    target_server_ms: i64,
    offset_ms: f64,
    cfg: &WaitConfig,
    mut on_final_seconds: Option<&mut dyn FnMut(f64) -> Option<f64>>,
    mut now_ns: impl FnMut(f64) -> i64,
    mut sleep_fn: impl FnMut(Duration),
) -> (f64, f64) {
    let _chrony = refresh_chrony_clock();
    let t0 = Instant::now();
    let mut current = OffsetDecision {
        raw_ms: offset_ms,
        reprobe_ms: None,
        final_ms: offset_ms,
        source: OffsetSource::Measured,
        reason: None,
    };
    let mut current_offset = offset_ms;
    let mut fired = vec![false; cfg.resync_thresholds_s.len()];
    loop {
        let deadline_ns = fire_deadline_ns(target_server_ms, cfg.fire_early_ms);
        let now = now_ns(current_offset);
        let remaining_ns = deadline_ns - now;
        if remaining_ns <= 0 {
            break;
        }
        let remaining_ms = remaining_ns as f64 / 1_000_000.0;
        if let Some(cb) = on_final_seconds.as_mut() {
            let sec_left = remaining_ms / 1000.0;
            for (i, thr) in cfg.resync_thresholds_s.iter().enumerate() {
                if fired[i] {
                    continue;
                }
                if sec_left > 0.0 && sec_left <= *thr {
                    fired[i] = true;
                    if remaining_ms < cfg.resync_budget_ms + 50.0 {
                        break;
                    }
                    if let Some(updated) = cb(sec_left) {
                        current = apply_sanitize_offset(
                            updated,
                            None,
                            cfg.forced_offset,
                            Some(&current),
                        );
                        log_offset_decision("resync", &current);
                        current_offset = current.final_ms;
                    }
                    break;
                }
            }
        }
        if remaining_ms > SPIN_REMAINING_MS {
            let sleep_s = (remaining_ms / 1000.0 - 0.015).min(0.05).max(0.0);
            sleep_fn(Duration::from_secs_f64(sleep_s));
        } else {
            while now_ns(current_offset) < deadline_ns {}
            break;
        }
    }
    (
        t0.elapsed().as_secs_f64() * 1000.0,
        current_offset,
    )
}

/// Helper for tests that need a Tehran civil datetime.
pub fn tehran_civil(
    year: i32,
    month: u32,
    day: u32,
    hour: u32,
    min: u32,
    sec: u32,
    micro: u32,
) -> DateTime<Tz> {
    let naive = chrono::NaiveDate::from_ymd_opt(year, month, day)
        .expect("date")
        .and_hms_micro_opt(hour, min, sec, micro)
        .expect("time");
    Tehran.from_local_datetime(&naive).single().expect("tz")
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    /// Serializes every test that reads or writes `SARKHATI_OFFSET_MS`.
    static OFFSET_ENV_LOCK: Mutex<()> = Mutex::new(());

    /// Sets (or clears) the env var for one test and restores the old value on drop.
    struct EnvGuard {
        old: Option<String>,
        _lock: std::sync::MutexGuard<'static, ()>,
    }

    impl EnvGuard {
        fn set(value: Option<&str>) -> Self {
            let lock = OFFSET_ENV_LOCK.lock().unwrap_or_else(|p| p.into_inner());
            let old = std::env::var(OFFSET_ENV_VAR).ok();
            match value {
                Some(v) => std::env::set_var(OFFSET_ENV_VAR, v),
                None => std::env::remove_var(OFFSET_ENV_VAR),
            }
            Self { old, _lock: lock }
        }
    }

    impl Drop for EnvGuard {
        fn drop(&mut self) {
            match &self.old {
                Some(v) => std::env::set_var(OFFSET_ENV_VAR, v),
                None => std::env::remove_var(OFFSET_ENV_VAR),
            }
        }
    }

    fn cli(ms: f64) -> Option<ForcedOffset> {
        Some(ForcedOffset {
            ms,
            from: ForcedFrom::Cli,
        })
    }

    #[test]
    fn sanity_limit_is_fifty_ms() {
        assert_eq!(CLOCK_SANITY_MAX_MS, 50.0);
        assert!(!offset_needs_reprobe(50.0));
        assert!(!offset_needs_reprobe(-50.0));
        assert!(offset_needs_reprobe(50.001));
        assert!(offset_needs_reprobe(f64::NAN));
    }

    #[test]
    fn sanitize_in_range_passes_through_with_no_warning() {
        for raw in [0.0, 3.8, -9.0, 50.0, -50.0] {
            let d = apply_sanitize_offset(raw, None, None, None);
            assert_eq!(d.final_ms, raw);
            assert_eq!(d.source, OffsetSource::Measured);
            assert_eq!(d.reason, None);
            assert!(d.warning_json().is_none());
        }
        // A reprobe is ignored when the first value is already sane.
        let d = apply_sanitize_offset(4.0, Some(Ok(-3.0)), None, None);
        assert_eq!(d.final_ms, 4.0);
        assert_eq!(d.source, OffsetSource::Measured);
    }

    #[test]
    fn sanitize_out_of_range_without_reprobe_zeroes() {
        let d = apply_sanitize_offset(582.0, None, None, None);
        assert_eq!(d.final_ms, 0.0);
        assert_eq!(d.raw_ms, 582.0);
        assert_eq!(d.source, OffsetSource::Zeroed);
        assert_eq!(d.reason, Some("out_of_range_zeroed"));
    }

    #[test]
    fn sanitize_out_of_range_with_failed_or_bad_reprobe_zeroes() {
        let failed = apply_sanitize_offset(582.0, Some(Err(())), None, None);
        assert_eq!(failed.final_ms, 0.0);
        assert_eq!(failed.reprobe_ms, None);
        assert_eq!(failed.reason, Some("out_of_range_zeroed"));

        // The old code took any reprobe; a still-huge one must not be accepted.
        let huge = apply_sanitize_offset(752.0, Some(Ok(611.0)), None, None);
        assert_eq!(huge.final_ms, 0.0);
        assert_eq!(huge.reprobe_ms, Some(611.0));
        assert_eq!(huge.source, OffsetSource::Zeroed);

        let nan = apply_sanitize_offset(582.0, Some(Ok(f64::NAN)), None, None);
        assert_eq!(nan.final_ms, 0.0);
    }

    #[test]
    fn sanitize_out_of_range_with_good_reprobe_takes_the_reprobe() {
        let d = apply_sanitize_offset(582.0, Some(Ok(-4.5)), None, None);
        assert_eq!(d.final_ms, -4.5);
        assert_eq!(d.raw_ms, 582.0);
        assert_eq!(d.reprobe_ms, Some(-4.5));
        assert_eq!(d.source, OffsetSource::Reprobe);
        assert_eq!(d.reason, Some("reprobe_accepted"));
    }

    #[test]
    fn sanitize_forced_wins_over_everything() {
        for (raw, reprobe) in [(3.0, None), (582.0, Some(Ok(2.0))), (582.0, None)] {
            let d = apply_sanitize_offset(raw, reprobe, cli(-7.0), None);
            assert_eq!(d.final_ms, -7.0);
            assert_eq!(d.raw_ms, raw);
            assert_eq!(d.source, OffsetSource::Forced);
            assert_eq!(d.reason, Some("forced_cli"));
        }
        // Forced is honoured even past the sanity limit, and even if equal to raw.
        let env = Some(ForcedOffset {
            ms: 120.0,
            from: ForcedFrom::Env,
        });
        let d = apply_sanitize_offset(120.0, None, env, None);
        assert_eq!(d.final_ms, 120.0);
        assert_eq!(d.reason, Some("forced_env"));
        assert!(d.warning_json().is_some());
    }

    #[test]
    fn sanitize_resync_rejection_keeps_the_previous_value() {
        let prev = apply_sanitize_offset(-3.2, None, None, None);
        let next = apply_sanitize_offset(582.0, None, None, Some(&prev));
        assert_eq!(next.final_ms, -3.2);
        assert_eq!(next.source, OffsetSource::Measured);
        assert_eq!(next.reason, Some("resync_rejected"));

        // A previously zeroed run stays at 0 and keeps saying so.
        let zeroed = apply_sanitize_offset(752.0, None, None, None);
        let next = apply_sanitize_offset(-700.0, None, None, Some(&zeroed));
        assert_eq!(next.final_ms, 0.0);
        assert_eq!(next.source, OffsetSource::Zeroed);
        assert_eq!(next.reason, Some("resync_rejected"));

        // A sane resync replaces the previous value.
        let next = apply_sanitize_offset(2.0, None, None, Some(&prev));
        assert_eq!(next.final_ms, 2.0);
        assert_eq!(next.reason, None);
    }

    #[test]
    fn sanitize_handles_negative_offsets() {
        let d = apply_sanitize_offset(-582.0, None, None, None);
        assert_eq!(d.final_ms, 0.0);
        assert_eq!(d.reason, Some("out_of_range_zeroed"));
        let d = apply_sanitize_offset(-582.0, Some(Ok(-8.9)), None, None);
        assert_eq!(d.final_ms, -8.9);
        assert_eq!(d.source, OffsetSource::Reprobe);
        let d = apply_sanitize_offset(-49.9, None, None, None);
        assert_eq!(d.final_ms, -49.9);
        assert_eq!(d.reason, None);
    }

    #[test]
    fn clock_warning_json_for_582_without_reprobe() {
        let d = apply_sanitize_offset(582.0, None, None, None);
        let w = d.warning_json().expect("warning");
        assert_eq!(w["raw_offset_ms"], 582.0);
        assert!(w["reprobe_ms"].is_null());
        assert_eq!(w["final_offset_ms"], 0.0);
        assert_eq!(w["reason"], "out_of_range_zeroed");
        assert_eq!(w["limit_ms"], 50.0);
    }

    #[test]
    fn forced_offset_precedence_cli_then_env() {
        assert_eq!(resolve_forced_offset(None, None).unwrap(), None);
        assert!(resolve_forced_offset(None, Some("")).is_err());
        assert!(resolve_forced_offset(None, Some("  ")).is_err());
        assert_eq!(resolve_forced_offset(Some(-2.5), Some("9")).unwrap(), cli(-2.5));
        assert_eq!(
            resolve_forced_offset(None, Some(" -4.25 ")).unwrap(),
            Some(ForcedOffset {
                ms: -4.25,
                from: ForcedFrom::Env
            })
        );
        assert!(resolve_forced_offset(None, Some("abc")).is_err());
        assert!(resolve_forced_offset(None, Some("NaN")).is_err());
        assert!(resolve_forced_offset(None, Some("inf")).is_err());
        assert!(resolve_forced_offset(Some(f64::INFINITY), None).is_err());
    }

    #[test]
    fn forced_offset_reads_process_env_and_cli_beats_it() {
        let _env = EnvGuard::set(Some("6"));
        let env = forced_offset_from_env(None, None).unwrap().unwrap();
        assert_eq!(env.ms, 6.0);
        assert_eq!(env.from, ForcedFrom::Env);
        assert_eq!(forced_offset_from_env(Some(1.0), None).unwrap(), cli(1.0));
    }

    #[test]
    fn forced_offset_unset_env_is_measured() {
        let _env = EnvGuard::set(None);
        assert_eq!(forced_offset_from_env(None, None).unwrap(), None);
    }

    #[test]
    fn forced_offset_env_file_beats_process_env_and_does_not_leak() {
        let _env = EnvGuard::set(Some("6"));
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(".env");
        std::fs::write(&path, "BROKER_USER=u\nexport SARKHATI_OFFSET_MS=\"-3.5\"\n").unwrap();
        let f = forced_offset_from_env(None, Some(&path)).unwrap().unwrap();
        assert_eq!(f.ms, -3.5);
        assert_eq!(f.from, ForcedFrom::Env);
        assert_eq!(std::env::var(OFFSET_ENV_VAR).unwrap(), "6");

        let without = dir.path().join("no-offset.env");
        std::fs::write(&without, "BROKER_USER=u\n").unwrap();
        let f = forced_offset_from_env(None, Some(&without)).unwrap().unwrap();
        assert_eq!(f.ms, 6.0);

        let bad = dir.path().join("bad.env");
        std::fs::write(&bad, "SARKHATI_OFFSET_MS=fast\n").unwrap();
        assert!(forced_offset_from_env(None, Some(&bad)).is_err());
        assert_eq!(forced_offset_from_env(Some(2.0), Some(&bad)).unwrap(), cli(2.0));
    }

    #[test]
    fn server_to_local_inverts_server_now() {
        for offset in [0.0, 582.588, -3.218, -0.9, 3.831] {
            let wall = wall_time_ms();
            let server = (wall as f64 + f64::trunc(offset)) as i64;
            assert_eq!(server_to_local_ms(server, offset), wall, "offset {offset}");
        }
    }

    #[test]
    fn probe_valid_requires_srtt_and_jitter() {
        assert!(probe_metrics_valid(20.0, 5.0));
        assert!(!probe_metrics_valid(30.0, 1.0));
        assert!(!probe_metrics_valid(10.0, 10.0));
        assert!(!probe_metrics_valid(31.0, 0.0));
        assert_eq!(FIRE_EARLY_MS, 0.0);
        assert_eq!(ONE_WAY_JITTER_MAX_MS, 10.0);
        assert_eq!(RANK_PER_MS, 17.5);
        assert_eq!(RANK_UNCERTAINTY_PER_MS, RANK_PER_MS);
        assert!((rank_uncertainty_ms(2.0) - 35.0).abs() < 1e-9);
    }

    #[test]
    fn chrony_csv_normal_applies_small_residual() {
        let line = "1.ir.pool.ntp.org,2,1789800000.5,0.000012345,-0.000001000,0.000002000,3.2,0.01,0.05,0.001,0.002,64.0,Normal";
        let mut st = parse_chronyc_tracking_csv(line).expect("csv");
        assert_eq!(st.source, "1.ir.pool.ntp.org");
        assert_eq!(st.stratum, 2);
        assert!(st.synced);
        assert!((st.residual_ns - 12_345).abs() < 2);
        apply_chrony_residual(&mut st);
        assert_eq!(st.applied_residual_ns, st.residual_ns);
        assert_eq!(FIRE_EARLY_MS, 0.0);
        CHRONY_RESIDUAL_NS.store(0, Ordering::Relaxed);
    }

    #[test]
    fn chrony_csv_ubuntu_4_2_fourteen_fields() {
        let line = "C2E19619,194.225.150.25,3,1789808970.392110304,-0.000638095,0.007409510,0.007409510,-18.496,35.444,1000000.000,0.077488989,2.671509266,0.0,Normal";
        let mut st = parse_chronyc_tracking_csv(line).expect("csv14");
        assert_eq!(st.source, "194.225.150.25");
        assert_eq!(st.stratum, 3);
        assert!(st.synced);
        assert_eq!(st.leap, "Normal");
        assert!((st.residual_ns + 638_095).abs() < 20);
        apply_chrony_residual(&mut st);
        assert_eq!(st.applied_residual_ns, st.residual_ns);
        assert_eq!(FIRE_EARLY_MS, 0.0);
        CHRONY_RESIDUAL_NS.store(0, Ordering::Relaxed);
    }

    #[test]
    fn chrony_csv_unsynced_does_not_apply() {
        let line = "00000000,0,0.0,1.234,-0.1,0.2,0.0,0.0,0.0,0.0,0.0,0.0,Not synchronised";
        let mut st = parse_chronyc_tracking_csv(line).expect("csv");
        assert!(!st.synced);
        apply_chrony_residual(&mut st);
        assert_eq!(st.applied_residual_ns, 0);
        CHRONY_RESIDUAL_NS.store(0, Ordering::Relaxed);
    }

    #[test]
    fn chrony_csv_caps_huge_residual() {
        let line = "0.ir.pool.ntp.org,2,1.0,2.0,0.0,0.0,0.0,0.0,0.0,0.0,0.0,64.0,Normal";
        let mut st = parse_chronyc_tracking_csv(line).expect("csv");
        assert!(st.synced);
        assert!(st.residual_ns.abs() > CHRONY_RESIDUAL_CAP_NS);
        apply_chrony_residual(&mut st);
        assert_eq!(st.applied_residual_ns, 0);
        CHRONY_RESIDUAL_NS.store(0, Ordering::Relaxed);
    }

    #[test]
    fn fire_wall_clock_adds_chrony_residual_not_fire_early() {
        assert_eq!(FIRE_EARLY_MS, 0.0);
        let residual = 5_000_000i64;
        CHRONY_RESIDUAL_NS.store(residual, Ordering::Relaxed);
        let realtime = clock_realtime_ns();
        let wall = wall_time_ns();
        let delta = wall - realtime;
        CHRONY_RESIDUAL_NS.store(0, Ordering::Relaxed);
        assert!(
            (delta - residual).abs() < 2_000_000,
            "wall-realtime={delta} want ~{residual}"
        );
        let t0 = 1_788_153_300_000i64;
        assert_eq!(fire_deadline_ns(t0, FIRE_EARLY_MS), t0 * 1_000_000);
    }

    #[test]
    fn wait_samples_chrony_then_keeps_mofid_offset() {
        assert_eq!(FIRE_EARLY_MS, 0.0);
        let past = wall_time_ms() - 5_000;
        let cfg = WaitConfig {
            fire_early_ms: FIRE_EARLY_MS,
            ..WaitConfig::default()
        };
        let (elapsed, offset) = wait_until_server_ms(past, 21.5, &cfg, None);
        assert_eq!(offset, 21.5);
        assert!(elapsed >= 0.0);
        assert_eq!(FIRE_EARLY_MS, 0.0);
    }

    #[test]
    fn tehran_unix_crosses_the_open_and_the_civil_day_by_one_millisecond() {
        let prev = tehran_civil(2026, 8, 31, 8, 44, 59, 999_000);
        let open = tehran_civil(2026, 8, 31, 8, 45, 0, 0);
        assert_eq!(open.timestamp_millis(), 1_788_153_300_000);
        assert_eq!(prev.timestamp_millis(), open.timestamp_millis() - 1);
        assert_eq!(
            tehran_hms_to_server_ms("08:45:00", 0.0, Some(open)).unwrap(),
            open.timestamp_millis()
        );
        assert_eq!(
            tehran_hms_to_server_ms("08:44:59", 0.0, Some(prev)).unwrap(),
            prev.timestamp_millis() - 999
        );

        let end = tehran_civil(2026, 8, 31, 23, 59, 59, 999_000);
        let next = tehran_civil(2026, 9, 1, 0, 0, 0, 0);
        assert_eq!(next.timestamp_millis() - end.timestamp_millis(), 1);
        assert_eq!(next.timestamp_millis(), 1_788_208_200_000);
        assert_eq!(
            tehran_hms_to_server_ms("00:00:00", 0.0, Some(next)).unwrap(),
            next.timestamp_millis()
        );
        assert_eq!(
            tehran_hms_to_server_ms("23:59:59", 0.0, Some(end)).unwrap(),
            end.timestamp_millis() - 999
        );

        let nye = tehran_civil(2025, 12, 31, 23, 59, 59, 999_000);
        let nyd = tehran_civil(2026, 1, 1, 0, 0, 0, 0);
        assert_eq!(nyd.timestamp_millis() - nye.timestamp_millis(), 1);
        assert_eq!(
            nyd.naive_utc(),
            chrono::NaiveDate::from_ymd_opt(2025, 12, 31)
                .unwrap()
                .and_hms_opt(20, 30, 0)
                .unwrap()
        );
        assert_eq!(
            nye.naive_utc(),
            chrono::NaiveDate::from_ymd_opt(2025, 12, 31)
                .unwrap()
                .and_hms_micro_opt(20, 29, 59, 999_000)
                .unwrap()
        );
        assert_eq!(
            tehran_hms_to_server_ms("00:00:00", 0.0, Some(nyd)).unwrap(),
            nyd.timestamp_millis()
        );
        assert!(tehran_hms_to_server_ms("nope", 0.0, Some(open)).is_err());
        assert!(tehran_hms_to_server_ms("25:99:99", 0.0, Some(open)).is_err());
    }

    #[test]
    fn fractional_hms_is_milliseconds_and_four_digits_error() {
        let day = tehran_civil(2026, 8, 31, 12, 0, 0, 0);
        let whole = tehran_hms_to_server_ms("08:44:59", 0.0, Some(day)).unwrap();
        let open = tehran_hms_to_server_ms("08:45:00", 0.0, Some(day)).unwrap();
        assert_eq!(whole, 1_788_153_299_000);
        assert_eq!(open, 1_788_153_300_000);
        assert_eq!(open - whole, 1000);
        for text in ["08:44:59.9", "08:44:59.90", "08:44:59.900"] {
            let ms = tehran_hms_to_server_ms(text, 0.0, Some(day)).unwrap();
            assert_eq!(ms, whole + 900, "{text}");
            assert_eq!(ms % 1000, 900, "{text}");
            assert_eq!(format_tehran_millis(ms), "2026-08-31 08:44:59.900");
        }
        let tip = tehran_hms_to_server_ms("08:44:59.999", 0.0, Some(day)).unwrap();
        assert_eq!(tip, whole + 999);
        assert_eq!(format_tehran_millis(tip), "2026-08-31 08:44:59.999");
        let err = tehran_hms_to_server_ms("08:44:59.9000", 0.0, Some(day)).unwrap_err();
        let text = err.to_string();
        assert!(text.contains("1 to 3"), "{text}");
        assert!(tehran_hms_to_server_ms("08:44:59.", 0.0, Some(day)).is_err());
    }

    #[test]
    fn server_now_ms_truncates_positive_and_negative_offsets() {
        fn delta(offset_ms: f64) -> i64 {
            for _ in 0..8 {
                let before = wall_time_ms();
                let now = server_now_ms(offset_ms);
                if wall_time_ms() == before {
                    return now - before;
                }
            }
            panic!("wall millisecond moved on every sample");
        }
        let rows = [
            (0.0, 0),
            (250.9, 250),
            (-80.2, -80),
            (-0.9, 0),
            (1.0, 1),
        ];
        for (offset, want) in rows {
            assert_eq!(delta(offset), want, "offset {offset}");
        }
        for offset in [250.9_f64, -80.2, 0.0, -0.9] {
            let want = (offset * 1_000_000.0).trunc() as i64;
            let before = wall_time_ns();
            let now = server_now_ns(offset);
            let after = wall_time_ns();
            let applied = now - before;
            assert!(
                applied >= want && applied <= want + (after - before),
                "offset {offset} applied {applied} want {want}"
            );
        }
    }

    fn csv13(source: &str, stratum: &str, residual: &str, leap: &str) -> String {
        format!("{source},{stratum},1.0,{residual},0.0,0.0,0.0,0.0,0.0,0.0,0.0,64.0,{leap}")
    }

    #[test]
    fn chrony_table_synced_unsynced_and_residual_cap() {
        assert!(parse_chronyc_tracking_csv("").is_none());
        assert!(parse_chronyc_tracking_csv("only,three,fields").is_none());

        let cases = [
            ("src", "2", "0.000012345", "Normal", true, true),
            ("src", "1", "0.000001", "normal", true, true),
            ("src", "15", "-0.000001", "Normal", true, true),
            ("src", "0", "0.000001", "Normal", false, false),
            ("src", "16", "0.000001", "Normal", false, false),
            ("src", "2", "0.000001", "Not synchronised", false, false),
            ("src", "2", "2.0", "Normal", true, false),
            ("src", "2", "-2.0", "Normal", true, false),
            ("src", "2", "0.05", "Normal", true, true),
            ("src", "2", "-0.05", "Normal", true, true),
            ("src", "2", "0.050000001", "Normal", true, false),
        ];
        for (source, stratum, residual, leap, synced, applied) in cases {
            let st = parse_chronyc_tracking_csv(&csv13(source, stratum, residual, leap))
                .unwrap_or_else(|| panic!("parse {stratum} {residual} {leap}"));
            assert_eq!(st.synced, synced, "{stratum} {leap}");
            let eligible = st.synced && st.residual_ns.abs() <= CHRONY_RESIDUAL_CAP_NS;
            assert_eq!(eligible, applied, "{residual}");
        }
    }

    fn sample_at(diff: i64, rtt: f64, pre: f64, start: f64) -> ClockSample {
        ClockSample {
            client_ms: 1_000_000,
            server_timestamp_ms: 1_000_000 + diff,
            diff_ms: diff,
            rtt_ms: rtt,
            curl_timing: Some(CurlTiming {
                namelookup_ms: Some(0.0),
                connect_ms: Some(0.0),
                appconnect_ms: Some(0.0),
                pretransfer_ms: Some(pre),
                starttransfer_ms: Some(start),
                total_ms: Some(rtt),
            }),
        }
    }

    #[test]
    fn min_delay_tie_keeps_the_first_sample_and_ignores_the_spike() {
        assert!(min_delay_sample(&[]).is_err());
        let batch = vec![
            sample_at(11, 40.0, 1.0, 11.0),
            sample_at(99, 40.0, 1.0, 11.0),
            sample_at(1, 200.0, 1.0, 81.0),
        ];
        let winner = min_delay_sample(&batch).unwrap();
        assert_eq!(winner.diff_ms, 11);
        let report = infra_clock_from_samples(&batch).unwrap();
        assert_eq!(report.min_index, 1);
        assert_eq!(report.mofid_diff_ms, 11.0);
        assert!((report.network_rtt_ms - 10.0).abs() < 1e-9);
    }

    #[test]
    fn robust_offset_averages_an_even_tie_and_drops_the_spike() {
        let batch = [
            sample(1, 10.0),
            sample(3, 10.0),
            sample(100, 20.0),
            sample(104, 20.0),
            sample(999, 1000.0),
        ];
        let (offset, rtt, n_kept) = robust_offset_from_samples(&batch).unwrap();
        assert_eq!(n_kept, 4);
        assert_eq!(offset, 51.5);
        assert_eq!(rtt, 15.0);
        assert_eq!(sample_median(&[]), 0.0);
        assert_eq!(sample_median(&[4.0]), 4.0);
        assert_eq!(sample_median(&[10.0, 20.0]), 15.0);
        assert_eq!(sample_std_dev(&[]), 0.0);
        assert_eq!(sample_std_dev(&[7.0]), 0.0);
        assert!((sample_std_dev(&[0.0, 2.0]) - 2.0_f64.sqrt()).abs() < 1e-9);
    }

    fn sample(diff: i64, rtt: f64) -> ClockSample {
        ClockSample {
            client_ms: 0,
            server_timestamp_ms: diff,
            diff_ms: diff,
            rtt_ms: rtt,
            curl_timing: None,
        }
    }

    fn assert_decision(
        d: &OffsetDecision,
        final_ms: f64,
        source: OffsetSource,
        reason: Option<&'static str>,
    ) {
        assert_eq!(d.final_ms, final_ms, "final_ms");
        assert_eq!(d.source, source, "source");
        assert_eq!(d.reason, reason, "reason");
    }

    #[test]
    fn offset_fix_sanitize_matrix_edges_and_sources() {
        for raw in [0.0, 12.0, -12.0, 50.0, -50.0] {
            let d = apply_sanitize_offset(raw, None, None, None);
            assert_decision(&d, raw, OffsetSource::Measured, None);
            assert!(d.warning_json().is_none());
        }
        for raw in [50.1, -50.1, 582.0, -582.0] {
            let d = apply_sanitize_offset(raw, None, None, None);
            assert_decision(&d, 0.0, OffsetSource::Zeroed, Some("out_of_range_zeroed"));
            assert_eq!(d.raw_ms, raw);
        }
        let failed = apply_sanitize_offset(582.0, Some(Err(())), None, None);
        assert_decision(&failed, 0.0, OffsetSource::Zeroed, Some("out_of_range_zeroed"));
        assert!(failed.reprobe_ms.is_none());

        let nan = apply_sanitize_offset(582.0, Some(Ok(f64::NAN)), None, None);
        assert_decision(&nan, 0.0, OffsetSource::Zeroed, Some("out_of_range_zeroed"));

        let bad_reprobe = apply_sanitize_offset(582.0, Some(Ok(50.1)), None, None);
        assert_decision(
            &bad_reprobe,
            0.0,
            OffsetSource::Zeroed,
            Some("out_of_range_zeroed"),
        );
        assert_eq!(bad_reprobe.reprobe_ms, Some(50.1));

        let good = apply_sanitize_offset(582.0, Some(Ok(-4.5)), None, None);
        assert_decision(&good, -4.5, OffsetSource::Reprobe, Some("reprobe_accepted"));

        let forced = apply_sanitize_offset(
            582.0,
            Some(Ok(-4.5)),
            Some(ForcedOffset {
                ms: 0.0,
                from: ForcedFrom::Cli,
            }),
            None,
        );
        assert_decision(&forced, 0.0, OffsetSource::Forced, Some("forced_cli"));

        let prev = apply_sanitize_offset(3.0, None, None, None);
        let rejected = apply_sanitize_offset(600.0, None, None, Some(&prev));
        assert_decision(
            &rejected,
            3.0,
            OffsetSource::Measured,
            Some("resync_rejected"),
        );

        let forced_prev = apply_sanitize_offset(
            3.0,
            None,
            Some(ForcedOffset {
                ms: -7.0,
                from: ForcedFrom::Env,
            }),
            None,
        );
        let forced_resync = apply_sanitize_offset(
            600.0,
            None,
            Some(ForcedOffset {
                ms: -7.0,
                from: ForcedFrom::Env,
            }),
            Some(&forced_prev),
        );
        assert_decision(&forced_resync, -7.0, OffsetSource::Forced, Some("forced_env"));
    }

    #[test]
    fn offset_fix_forced_resolution_values_and_invalid() {
        let _env = EnvGuard::set(None);
        assert_eq!(resolve_forced_offset(None, Some("0")).unwrap().unwrap().ms, 0.0);
        assert_eq!(resolve_forced_offset(None, Some(" 0 ")).unwrap().unwrap().ms, 0.0);
        // Quoted digits are stripped by the env-file parser, not here.
        assert!(resolve_forced_offset(None, Some("\"0\"")).is_err());
        assert_eq!(
            resolve_forced_offset(None, Some("-7.5")).unwrap().unwrap().ms,
            -7.5
        );
        for bad in ["", "  ", "abc", "NaN", "nan", "inf", "+inf", "-inf"] {
            let err = resolve_forced_offset(None, Some(bad)).unwrap_err();
            assert!(
                err.contains(OFFSET_ENV_VAR) || err.contains("empty"),
                "bad={bad:?} err={err}"
            );
        }
        assert!(resolve_forced_offset(None, None).unwrap().is_none());
    }

    #[test]
    fn offset_fix_forced_env_file_precedence_cli_file_process() {
        let _env = EnvGuard::set(Some("9"));
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join(".env");
        std::fs::write(
            &path,
            "BROKER_USER=u\n# SARKHATI_OFFSET_MS=99\nSARKHATI_OFFSET_MS=\"0\"\n",
        )
        .unwrap();
        let from_file = forced_offset_from_env(None, Some(&path)).unwrap().unwrap();
        assert_eq!(from_file.ms, 0.0);
        assert_eq!(from_file.from, ForcedFrom::Env);
        assert_eq!(std::env::var(OFFSET_ENV_VAR).unwrap(), "9");

        let cli_wins = forced_offset_from_env(Some(-12.5), Some(&path)).unwrap().unwrap();
        assert_eq!(cli_wins.ms, -12.5);
        assert_eq!(cli_wins.from, ForcedFrom::Cli);

        let missing = dir.path().join("missing.env");
        std::fs::write(&missing, "BROKER_USER=u\n# SARKHATI_OFFSET_MS=-7.5\n").unwrap();
        let from_process = forced_offset_from_env(None, Some(&missing)).unwrap().unwrap();
        assert_eq!(from_process.ms, 9.0);

        let empty = dir.path().join("empty.env");
        std::fs::write(&empty, "SARKHATI_OFFSET_MS=\n").unwrap();
        assert!(forced_offset_from_env(None, Some(&empty)).is_err());

        let spaced = dir.path().join("spaced.env");
        std::fs::write(&spaced, "SARKHATI_OFFSET_MS= 0 \n").unwrap();
        assert_eq!(
            forced_offset_from_env(None, Some(&spaced)).unwrap().unwrap().ms,
            0.0
        );

        let neg = dir.path().join("neg.env");
        std::fs::write(&neg, "SARKHATI_OFFSET_MS=-7.5\n").unwrap();
        assert_eq!(
            forced_offset_from_env(None, Some(&neg)).unwrap().unwrap().ms,
            -7.5
        );
    }

    #[test]
    fn offset_fix_scheduler_uses_final_not_raw_for_burst_start() {
        let day = tehran_civil(2026, 10, 5, 12, 0, 0, 0);
        let burst = tehran_hms_to_server_ms("08:44:59.550", 0.0, Some(day)).unwrap();
        assert_eq!(format_tehran_millis(burst), "2026-10-05 08:44:59.550");

        let zeroed = apply_sanitize_offset(582.0, None, None, None);
        assert_decision(&zeroed, 0.0, OffsetSource::Zeroed, Some("out_of_range_zeroed"));
        let local = server_to_local_ms(burst, zeroed.final_ms);
        assert_eq!(format_tehran_millis(local), "2026-10-05 08:44:59.550");

        let forced = apply_sanitize_offset(
            582.0,
            None,
            Some(ForcedOffset {
                ms: 0.0,
                from: ForcedFrom::Cli,
            }),
            None,
        );
        assert_decision(&forced, 0.0, OffsetSource::Forced, Some("forced_cli"));
        let local = server_to_local_ms(burst, forced.final_ms);
        assert_eq!(format_tehran_millis(local), "2026-10-05 08:44:59.550");

        // The bug: scheduling on the raw +582 ms fires 582 ms early.
        let wrong = server_to_local_ms(burst, 582.0);
        assert_eq!(format_tehran_millis(wrong), "2026-10-05 08:44:58.968");
    }

    #[test]
    fn offset_fix_wait_resync_keeps_final_with_injected_clock() {
        let target = 1_000_000_i64;
        let deadline_ns = fire_deadline_ns(target, 0.0);
        let mut calls = 0_u32;
        let mut now = |_offset: f64| -> i64 {
            calls += 1;
            if calls == 1 {
                // 4.5 s left → fires the 5.0 s resync threshold.
                deadline_ns - 4_500_000_000
            } else {
                deadline_ns + 1
            }
        };
        let mut slept = false;
        let mut sleep_fn = |_d: Duration| {
            slept = true;
        };
        let cfg = WaitConfig {
            fire_early_ms: 0.0,
            resync_thresholds_s: vec![5.0],
            resync_budget_ms: 0.0,
            forced_offset: None,
        };
        let mut cb = |_rem: f64| Some(600.0);
        let (_, offset) = wait_until_server_ms_with(
            target,
            0.0,
            &cfg,
            Some(&mut cb),
            &mut now,
            &mut sleep_fn,
        );
        assert_eq!(offset, 0.0, "out-of-range resync must keep the previous final");
        assert!(calls >= 2);
        assert!(slept, "the long-wait branch must call the injected sleep");

        let mut calls = 0_u32;
        let mut now = |_offset: f64| -> i64 {
            calls += 1;
            if calls == 1 {
                deadline_ns - 4_500_000_000
            } else {
                deadline_ns + 1
            }
        };
        let cfg = WaitConfig {
            fire_early_ms: 0.0,
            resync_thresholds_s: vec![5.0],
            resync_budget_ms: 0.0,
            forced_offset: Some(ForcedOffset {
                ms: 0.0,
                from: ForcedFrom::Cli,
            }),
        };
        let mut cb = |_rem: f64| Some(600.0);
        let (_, offset) = wait_until_server_ms_with(
            target,
            0.0,
            &cfg,
            Some(&mut cb),
            &mut now,
            |_| {},
        );
        assert_eq!(offset, 0.0, "forced final must survive resync");
    }

    #[test]
    fn offset_fix_engine_build_is_non_empty() {
        assert!(!engine_build().is_empty());
        assert_ne!(engine_build(), "");
    }
}

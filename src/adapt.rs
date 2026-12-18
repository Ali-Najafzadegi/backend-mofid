//! Adaptive shadow and active modes. Both fit the pre-open server wait `w(t)`
//! from probe (non-key) responses and solve `s + w(s) = T_OPEN_MS + AIM_MS`.
//!
//! Shadow only logs `ADAPT …` and stamps the report. Active uses that same `s*`
//! and may retime the key shot (and the next safety shot if it would land
//! closer than 340 ms). Peer-dir I/O stays on this thread; the send path only
//! pushes a message.
//!
//! Times are milliseconds relative to the gate (`--gate`, default 08:45:00
//! Tehran) so points from every account on the host share one axis.

use chrono::{DateTime, NaiveDate, Utc};
use chrono_tz::Asia::Tehran;
use crossbeam_channel::{unbounded, Sender};
use serde_json::{json, Value};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::str::FromStr;
use std::sync::atomic::{AtomicI64, AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::JoinHandle;
use std::time::Duration;

/// Baseline network round trip removed from `d` to leave the server wait.
pub const BASE_RTT_MS: f64 = 14.0;
/// `T_OPEN_MS` env default: the engine opens this long after the nominal gate.
pub const T_OPEN_MS_DEFAULT: f64 = 70.0;
/// `AIM_MS` env default: aim this far past `T_OPEN_MS`.
pub const AIM_MS_DEFAULT: f64 = 10.0;
pub const SLOPE_MIN: f64 = 0.0;
pub const SLOPE_MAX: f64 = 1.5;
pub const T_OPEN_MS_ENV: &str = "T_OPEN_MS";
pub const AIM_MS_ENV: &str = "AIM_MS";

fn env_f64(name: &str, default: f64) -> f64 {
    std::env::var(name)
        .ok()
        .and_then(|v| v.trim().parse::<f64>().ok())
        .filter(|v| v.is_finite())
        .unwrap_or(default)
}

pub fn t_open_ms() -> f64 {
    env_f64(T_OPEN_MS_ENV, T_OPEN_MS_DEFAULT)
}

pub fn aim_ms() -> f64 {
    env_f64(AIM_MS_ENV, AIM_MS_DEFAULT)
}

/// `T_OPEN_MS + AIM_MS` from the environment (defaults 70 + 10).
pub fn target_ms() -> f64 {
    t_open_ms() + aim_ms()
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AdaptiveMode {
    Off,
    Shadow,
    /// Move only the key shot (and the safety shot if it would be closer than 340 ms).
    Active,
}

impl AdaptiveMode {
    pub fn as_str(&self) -> &'static str {
        match self {
            AdaptiveMode::Off => "off",
            AdaptiveMode::Shadow => "shadow",
            AdaptiveMode::Active => "active",
        }
    }
}

impl FromStr for AdaptiveMode {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_ascii_lowercase().as_str() {
            "off" | "" => Ok(AdaptiveMode::Off),
            "shadow" => Ok(AdaptiveMode::Shadow),
            "active" => Ok(AdaptiveMode::Active),
            other => Err(format!(
                "--adaptive {other}: only `shadow`, `active`, or `off` is implemented"
            )),
        }
    }
}

/// One probe response. `d = resp - send`; `w_est = d - 14`.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct ProbePoint {
    pub send_rel_ms: f64,
    pub resp_rel_ms: f64,
    pub d: f64,
}

impl ProbePoint {
    pub fn from_abs(gate_ms: i64, send_ms: i64, resp_ms: i64) -> Self {
        Self {
            send_rel_ms: (send_ms - gate_ms) as f64,
            resp_rel_ms: (resp_ms - gate_ms) as f64,
            d: (resp_ms - send_ms) as f64,
        }
    }

    pub fn w_est(&self) -> f64 {
        self.d - BASE_RTT_MS
    }

    pub fn to_json(&self) -> Value {
        json!({
            "send_rel_ms": self.send_rel_ms,
            "resp_rel_ms": self.resp_rel_ms,
            "d": self.d,
        })
    }

    pub fn from_json(v: &Value) -> Option<Self> {
        let f = |k: &str| v.get(k).and_then(Value::as_f64).filter(|x| x.is_finite());
        Some(Self {
            send_rel_ms: f("send_rel_ms")?,
            resp_rel_ms: f("resp_rel_ms")?,
            d: f("d")?,
        })
    }
}

/// `w(t) = intercept + slope * t`, `t` in ms relative to the gate.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct WFit {
    pub intercept: f64,
    pub slope: f64,
    pub n: usize,
}

impl WFit {
    pub fn w_at(&self, t_ms: f64) -> f64 {
        self.intercept + self.slope * t_ms
    }
}

/// Ordinary least squares on `(send_rel_ms, w_est)`. The slope is clamped to
/// `[SLOPE_MIN, SLOPE_MAX]` and the intercept re-solved for the clamped slope.
/// One point, or points all at the same `t`, give a flat fit.
pub fn fit_w(points: &[ProbePoint]) -> Option<WFit> {
    if points.is_empty() {
        return None;
    }
    let n = points.len() as f64;
    let t_mean = points.iter().map(|p| p.send_rel_ms).sum::<f64>() / n;
    let w_mean = points.iter().map(|p| p.w_est()).sum::<f64>() / n;
    let mut sxx = 0.0;
    let mut sxy = 0.0;
    for p in points {
        let dt = p.send_rel_ms - t_mean;
        sxx += dt * dt;
        sxy += dt * (p.w_est() - w_mean);
    }
    let raw = if sxx > 0.0 { sxy / sxx } else { 0.0 };
    let slope = if raw.is_finite() {
        raw.clamp(SLOPE_MIN, SLOPE_MAX)
    } else {
        SLOPE_MIN
    };
    Some(WFit {
        intercept: w_mean - slope * t_mean,
        slope,
        n: points.len(),
    })
}

/// `s + intercept + slope * s = target` → `s* = (target - intercept) / (1 + slope)`.
/// With `slope >= 0` the denominator is never zero.
pub fn solve_s_star(fit: &WFit, target_ms: f64) -> f64 {
    (target_ms - fit.intercept) / (1.0 + fit.slope)
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct AdaptiveEstimate {
    pub s_star_ms: f64,
    /// Latest `resp_rel_ms` among the points used: when this `s*` was knowable.
    pub known_at_ms: f64,
    pub n_points: usize,
    pub slope: f64,
    pub intercept: f64,
}

pub fn estimate(points: &[ProbePoint], target_ms: f64) -> Option<AdaptiveEstimate> {
    let fit = fit_w(points)?;
    let known_at_ms = points
        .iter()
        .map(|p| p.resp_rel_ms)
        .fold(f64::NEG_INFINITY, f64::max);
    Some(AdaptiveEstimate {
        s_star_ms: solve_s_star(&fit, target_ms),
        known_at_ms,
        n_points: fit.n,
        slope: fit.slope,
        intercept: fit.intercept,
    })
}

pub fn adapt_log_line(est: &AdaptiveEstimate) -> String {
    format!(
        "ADAPT s_star={:.1} known_at={:.0} n_points={}",
        est.s_star_ms, est.known_at_ms, est.n_points
    )
}

/// Six characters after the `1121` broker prefix, e.g. `FfsEDn` in `1121FfsEDn…`.
pub fn account_prefix_from_order_id(order_id: &str) -> Option<&str> {
    let rest = order_id.strip_prefix("1121")?;
    if rest.len() < 6 || !rest.is_char_boundary(6) {
        return None;
    }
    let tag = &rest[..6];
    if tag.chars().all(|c| !c.is_whitespace() && c != '/') {
        Some(tag)
    } else {
        None
    }
}

fn shot_w(shot: &Value) -> Option<f64> {
    let sent = shot.get("sent_ms")?.as_i64()?;
    let resp = shot.get("response_ms")?.as_i64()?;
    Some((resp - sent) as f64 - BASE_RTT_MS)
}

/// Probe responses that may enter the fit and `w_probe*`. `13021` and every
/// other non-`11000`/`ok` class are dropped.
pub fn probe_class_usable(class: &str) -> bool {
    class == "11000" || class == "ok"
}

fn shot_class(shot: &Value) -> Option<&str> {
    shot.get("class").and_then(Value::as_str)
}

/// Probe-role indexes whose class is not usable for the fit / `w_probe*`.
pub fn probes_excluded(shots: &[Value], key_shot: Option<u64>) -> Vec<u64> {
    let mut out: Vec<u64> = shots
        .iter()
        .filter_map(|shot| {
            let index = shot.get("index").and_then(Value::as_u64)?;
            if shot_role(index, key_shot) != ShotRole::Probe {
                return None;
            }
            let class = shot_class(shot).unwrap_or("");
            if probe_class_usable(class) {
                None
            } else {
                Some(index)
            }
        })
        .collect();
    out.sort_unstable();
    out.dedup();
    out
}

/// One block after the burst: timings already on the report, plus `w = d − RTT`.
/// Does not change any scheduled time. Only `11000`/`ok` probes feed `w_probe*`.
pub fn stamp_rich_record(report: &mut Value, key_shot: Option<u64>) {
    let shots = report
        .get("shots")
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();
    let excluded = probes_excluded(&shots, key_shot);
    let mut recorded = Vec::new();
    let mut prefix: Option<String> = None;
    for shot in &shots {
        if prefix.is_none() {
            if let Some(id) = shot.get("order_id").and_then(|v| v.as_str()) {
                prefix = account_prefix_from_order_id(id).map(str::to_string);
            }
        }
        let sent = shot.get("sent_ms").and_then(|v| v.as_i64());
        let resp = shot.get("response_ms").and_then(|v| v.as_i64());
        let d = sent.zip(resp).map(|(send, response)| response - send);
        let w = shot_w(shot);
        let mut row = json!({
            "index": shot.get("index").cloned().unwrap_or(Value::Null),
            "send_ms": sent,
            "response_ms": resp,
            "d": d,
            "class": shot.get("class").cloned().unwrap_or(Value::Null),
            "conn_id": shot.get("conn_id").cloned().unwrap_or(Value::Null),
            "w": w,
        });
        // Single-symbol shots have no `leg`. Those rows stay the historical keys.
        // Leg shots share an index, so the row also carries leg, isin, and symbol.
        if shot.get("leg").is_some() {
            row["leg"] = shot.get("leg").cloned().unwrap_or(Value::Null);
            row["isin"] = shot.get("isin").cloned().unwrap_or(Value::Null);
            row["symbol"] = shot.get("symbol").cloned().unwrap_or(Value::Null);
        }
        recorded.push(row);
    }
    let w_at = |index: u64| -> Option<f64> {
        let mut best: Option<(u64, f64)> = None;
        for shot in &recorded {
            if shot["index"].as_u64() != Some(index) {
                continue;
            }
            let Some(w) = shot["w"].as_f64() else {
                continue;
            };
            let leg = shot["leg"].as_u64().unwrap_or(0);
            match best {
                None => best = Some((leg, w)),
                Some((have, _)) if leg < have => best = Some((leg, w)),
                _ => {}
            }
        }
        best.map(|(_, w)| w)
    };
    let mut usable: Vec<u64> = recorded
        .iter()
        .filter_map(|shot| {
            let index = shot["index"].as_u64()?;
            if shot_role(index, key_shot) != ShotRole::Probe {
                return None;
            }
            let class = shot["class"].as_str().unwrap_or("");
            if probe_class_usable(class) {
                Some(index)
            } else {
                None
            }
        })
        .collect();
    usable.sort_unstable();
    let (probe_a, probe_b) = (usable.first().copied(), usable.get(1).copied());
    let key_index = key_shot;
    let copy = |k: &str| report.get(k).cloned().unwrap_or(Value::Null);
    report["record"] = json!({
        "shots": recorded,
        "size_read_warm_buying_ms": copy("size_read_warm_buying_ms"),
        "size_read_warm_symbol_ms": copy("size_read_warm_symbol_ms"),
        "size_read_ready_buying_ms": copy("size_read_ready_buying_ms"),
        "size_read_ready_symbol_ms": copy("size_read_ready_symbol_ms"),
        "raw_offset_ms": copy("raw_offset_ms"),
        "handoff_us": copy("handoff_us"),
        "account_prefix": prefix,
        "w_probe1": probe_a.and_then(w_at),
        "w_probe2": probe_b.and_then(w_at),
        "w_key": key_index.and_then(w_at),
    });
    report["adaptive_probes_excluded"] = json!(excluded);
}

/// `adaptive_s_star` / `adaptive_known_at` / `adaptive_n_points` on the report.
pub fn stamp_report(report: &mut Value, mode: AdaptiveMode, est: Option<&AdaptiveEstimate>) {
    report["adaptive_mode"] = json!(mode.as_str());
    report["adaptive_s_star"] = est.map(|e| json!(e.s_star_ms)).unwrap_or(Value::Null);
    report["adaptive_known_at"] = est.map(|e| json!(e.known_at_ms)).unwrap_or(Value::Null);
    report["adaptive_n_points"] = est.map(|e| json!(e.n_points)).unwrap_or(Value::Null);
    report["adaptive_slope"] = est.map(|e| json!(e.slope)).unwrap_or(Value::Null);
    report["adaptive_intercept"] = est.map(|e| json!(e.intercept)).unwrap_or(Value::Null);
    report["adaptive_target_ms"] = json!(target_ms());
    report["adaptive_moved_shots"] = json!(0);
}

/// Active mode keeps the shadow fit and only then decides whether the key moves.
pub const ACTIVE_BASE_KEY_MS: i64 = -200;
pub const ACTIVE_CLAMP_MIN_MS: i64 = -215;
pub const ACTIVE_CLAMP_MAX_MS: i64 = -110;
pub const ACTIVE_KNOWN_GAP_MS: f64 = 30.0;
pub const ACTIVE_PROBE_GAP_MS: i64 = 320;
pub const ACTIVE_SAFETY_GAP_MS: i64 = 340;

/// Unclamped least-squares slope. The fit used for `s*` still clamps to `[0, 1.5]`.
pub fn raw_slope(points: &[ProbePoint]) -> f64 {
    if points.len() < 2 {
        return 0.0;
    }
    let n = points.len() as f64;
    let t_mean = points.iter().map(|p| p.send_rel_ms).sum::<f64>() / n;
    let w_mean = points.iter().map(|p| p.w_est()).sum::<f64>() / n;
    let mut sxx = 0.0;
    let mut sxy = 0.0;
    for p in points {
        let dt = p.send_rel_ms - t_mean;
        sxx += dt * dt;
        sxy += dt * (p.w_est() - w_mean);
    }
    if sxx > 0.0 {
        sxy / sxx
    } else {
        0.0
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct ActivePlan {
    /// Key time relative to the gate, after clamp or fallback.
    pub key_rel_ms: i64,
    /// Set only when the safety shot must move to stay 340 ms behind the key.
    pub safety_rel_ms: Option<i64>,
    pub reason: &'static str,
    pub s_star_ms: Option<f64>,
    pub slope: Option<f64>,
}

fn fallback_plan(
    reason: &'static str,
    base_key_rel: i64,
    base_safety_rel: Option<i64>,
    s_star_ms: Option<f64>,
    slope: Option<f64>,
) -> ActivePlan {
    let key = ACTIVE_BASE_KEY_MS;
    let safety = safety_shift(key, base_safety_rel);
    let _ = base_key_rel;
    ActivePlan {
        key_rel_ms: key,
        safety_rel_ms: safety,
        reason,
        s_star_ms,
        slope,
    }
}

/// `Some(new)` when the safety shot would be closer than 340 ms after `key`.
pub fn safety_shift(key_rel_ms: i64, base_safety_rel: Option<i64>) -> Option<i64> {
    let base = base_safety_rel?;
    let earliest = key_rel_ms + ACTIVE_SAFETY_GAP_MS;
    if base < earliest {
        Some(earliest)
    } else {
        None
    }
}

pub fn moved_shot_count(base_key_rel: i64, plan: &ActivePlan) -> u64 {
    let mut n = 0u64;
    if plan.key_rel_ms != base_key_rel {
        n += 1;
    }
    if plan.safety_rel_ms.is_some() {
        n += 1;
    }
    n
}

pub fn active_log_line(moved_from: i64, moved_to: i64, reason: &str) -> String {
    format!("ADAPT_ACTIVE moved_from={moved_from} moved_to={moved_to} reason={reason}")
}

/// Two local probes, shadow `s*`, then the fallback rules. Formula is `estimate`.
pub fn plan_active(
    probes: &[ProbePoint],
    base_key_rel: i64,
    base_safety_rel: Option<i64>,
    target_ms: f64,
) -> ActivePlan {
    plan_decision(
        probes,
        base_key_rel,
        base_safety_rel,
        target_ms,
        AdaptiveModel::Linear,
        None,
    )
}

/// `linear` solves `s + w(s) = target`. `calibrated` uses `w_key = a + b·w_probe2 + c·w_probe1`
/// and `key = target − w_key`, then the same clamp and fallback guards.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AdaptiveModel {
    Linear,
    Calibrated,
}

impl AdaptiveModel {
    pub fn as_str(self) -> &'static str {
        match self {
            AdaptiveModel::Linear => "linear",
            AdaptiveModel::Calibrated => "calibrated",
        }
    }
}

impl FromStr for AdaptiveModel {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_ascii_lowercase().as_str() {
            "linear" | "shadow" | "current" => Ok(AdaptiveModel::Linear),
            "calibrated" => Ok(AdaptiveModel::Calibrated),
            other => Err(format!(
                "--adaptive-model {other}: only `linear` or `calibrated`"
            )),
        }
    }
}

/// Daily fit `w_key = a + b·w_probe2 + c·w_probe1`. `w_probe1` is the earlier send.
#[derive(Clone, Copy, Debug, Default)]
pub struct WouldKeys {
    pub linear: Option<f64>,
    pub jump: Option<f64>,
    pub prior: Option<f64>,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct CalibratedCoeffs {
    pub a: f64,
    pub b: f64,
    pub c: f64,
}

impl CalibratedCoeffs {
    pub fn w_key(self, w_probe1: f64, w_probe2: f64) -> f64 {
        self.a + self.b * w_probe2 + self.c * w_probe1
    }
}

pub fn params_sha256(bytes: &[u8]) -> String {
    use sha2::{Digest, Sha256};
    let dig = Sha256::digest(bytes);
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(dig.len() * 2);
    for byte in dig {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0xf) as usize] as char);
    }
    out
}

/// `would_key_jump = 80 − (w2 + J)`. `w2` is `d − RTT` of the later probe.
pub fn would_key_jump(w_probe2: f64, j: f64) -> f64 {
    80.0 - (w_probe2 + j)
}

/// Point key from a prior wait estimate. `interval80` is recorded beside it.
pub fn would_key_prior(w_star_hat: f64) -> f64 {
    80.0 - w_star_hat
}

/// Last `11000` send and first `ok` send in this run. Response times are ignored.
pub fn own_send_bounds(report: &Value) -> (Option<i64>, Option<i64>) {
    let Some(shots) = report.get("shots").and_then(|v| v.as_array()) else {
        return (None, None);
    };
    let mut left: Option<i64> = None;
    let mut right: Option<i64> = None;
    for shot in shots {
        let Some(send) = shot.get("sent_ms").and_then(|v| v.as_i64()) else {
            continue;
        };
        match shot.get("class").and_then(|v| v.as_str()) {
            Some("11000") => left = Some(left.map_or(send, |prev| prev.max(send))),
            Some("ok") => right = Some(right.map_or(send, |prev| prev.min(send))),
            _ => {}
        }
    }
    (left, right)
}

fn would_slot(v: Option<f64>) -> Value {
    match v {
        Some(x) if x.is_finite() => json!(x),
        _ => json!("none"),
    }
}

pub fn stamp_would(
    report: &mut Value,
    would: &WouldKeys,
    params_sha256: Option<&str>,
    prior_sha256: Option<&str>,
    interval80: Option<&Value>,
) {
    report["adaptive_would_linear"] = would_slot(would.linear);
    report["adaptive_would_jump"] = would_slot(would.jump);
    report["adaptive_would_prior"] = would_slot(would.prior);
    report["adaptive_params_sha256"] = match params_sha256 {
        Some(sha) => json!(sha),
        None => json!("none"),
    };
    report["adaptive_prior_sha256"] = match prior_sha256 {
        Some(sha) => json!(sha),
        None => json!("none"),
    };
    report["adaptive_interval80"] = interval80.cloned().unwrap_or(json!("none"));
    let (own_l, own_r) = own_send_bounds(report);
    report["adaptive_own_l"] = own_l.map(|ms| json!(ms)).unwrap_or(json!("none"));
    report["adaptive_own_r"] = own_r.map(|ms| json!(ms)).unwrap_or(json!("none"));
}

pub fn would_log_line(linear: Option<f64>, jump: Option<f64>, prior: Option<f64>) -> String {
    fn slot(v: Option<f64>) -> String {
        match v {
            Some(x) if x.is_finite() => format!("{x:.1}"),
            _ => "none".into(),
        }
    }
    format!(
        "ADAPT_WOULD linear={} jump={} prior={}",
        slot(linear),
        slot(jump),
        slot(prior)
    )
}

/// `Ok(None)` when the path is absent. A present file must contain finite `J`.
pub fn load_jump_j(path: &Path) -> Result<Option<(f64, String)>, String> {
    if !path.is_file() {
        return Ok(None);
    }
    let bytes = fs::read(path).map_err(|e| format!("adaptive params {}: {e}", path.display()))?;
    let sha = params_sha256(&bytes);
    let v: Value = serde_json::from_slice(&bytes)
        .map_err(|e| format!("adaptive params {}: {e}", path.display()))?;
    let Some(raw) = v.get("J") else {
        return Ok(None);
    };
    let j = raw.as_f64().filter(|x| x.is_finite()).ok_or_else(|| {
        format!("adaptive params {}: `J` must be a finite number", path.display())
    })?;
    Ok(Some((j, sha)))
}

#[derive(Clone, Debug)]
pub struct PriorFile {
    pub w_star_hat: f64,
    pub interval80: Value,
    pub sha256: String,
}

/// `Ok(None)` when the path is absent. A present file needs `W_star_hat` and `interval80`.
pub fn load_prior_file(path: &Path) -> Result<Option<PriorFile>, String> {
    if !path.is_file() {
        return Ok(None);
    }
    let bytes = fs::read(path).map_err(|e| format!("adaptive prior {}: {e}", path.display()))?;
    let sha = params_sha256(&bytes);
    let v: Value = serde_json::from_slice(&bytes)
        .map_err(|e| format!("adaptive prior {}: {e}", path.display()))?;
    let w = v
        .get("W_star_hat")
        .and_then(Value::as_f64)
        .filter(|x| x.is_finite())
        .ok_or_else(|| {
            format!(
                "adaptive prior {}: `W_star_hat` must be a finite number",
                path.display()
            )
        })?;
    let interval = v.get("interval80").cloned().ok_or_else(|| {
        format!("adaptive prior {}: `interval80` is required", path.display())
    })?;
    Ok(Some(PriorFile {
        w_star_hat: w,
        interval80: interval,
        sha256: sha,
    }))
}

pub fn load_calibrated_params(path: &Path) -> Result<(CalibratedCoeffs, String), String> {
    let bytes = fs::read(path).map_err(|e| format!("adaptive params {}: {e}", path.display()))?;
    let sha = params_sha256(&bytes);
    let v: Value = serde_json::from_slice(&bytes)
        .map_err(|e| format!("adaptive params {}: {e}", path.display()))?;
    let num = |k: &str| -> Result<f64, String> {
        v.get(k)
            .and_then(Value::as_f64)
            .filter(|x| x.is_finite())
            .ok_or_else(|| format!("adaptive params {}: `{k}` must be a finite number", path.display()))
    };
    Ok((
        CalibratedCoeffs {
            a: num("a")?,
            b: num("b")?,
            c: num("c")?,
        },
        sha,
    ))
}

pub fn plan_decision(
    probes: &[ProbePoint],
    base_key_rel: i64,
    base_safety_rel: Option<i64>,
    target_ms: f64,
    model: AdaptiveModel,
    coeffs: Option<&CalibratedCoeffs>,
) -> ActivePlan {
    if probes.len() < 2 {
        return fallback_plan("few_probes", base_key_rel, base_safety_rel, None, None);
    }
    let slope = raw_slope(probes);
    // A non-positive slope is a light queue for the linear fit. `estimate`
    // clamps it to 0. Only a raw slope above 1 is rejected, for both models.
    if slope > 1.0 {
        let s_star = estimate(probes, target_ms).map(|e| e.s_star_ms);
        return fallback_plan("slope", base_key_rel, base_safety_rel, s_star, Some(slope));
    }
    let (s_star, known_at) = match model {
        AdaptiveModel::Linear => {
            let Some(est) = estimate(probes, target_ms) else {
                return fallback_plan(
                    "few_probes",
                    base_key_rel,
                    base_safety_rel,
                    None,
                    Some(slope),
                );
            };
            (est.s_star_ms, est.known_at_ms)
        }
        AdaptiveModel::Calibrated => {
            let Some(coeffs) = coeffs else {
                return fallback_plan("coeffs", base_key_rel, base_safety_rel, None, Some(slope));
            };
            let mut ordered = probes.to_vec();
            ordered.sort_by(|p, q| {
                p.send_rel_ms
                    .partial_cmp(&q.send_rel_ms)
                    .unwrap_or(std::cmp::Ordering::Equal)
            });
            let w_hat = coeffs.w_key(ordered[0].w_est(), ordered[ordered.len() - 1].w_est());
            if !w_hat.is_finite() || !target_ms.is_finite() {
                return fallback_plan("coeffs", base_key_rel, base_safety_rel, None, Some(slope));
            }
            let known_at = probes
                .iter()
                .map(|p| p.resp_rel_ms)
                .fold(f64::NEG_INFINITY, f64::max);
            (target_ms - w_hat, known_at)
        }
    };
    if s_star - known_at < ACTIVE_KNOWN_GAP_MS {
        return fallback_plan(
            "known_at_gap",
            base_key_rel,
            base_safety_rel,
            Some(s_star),
            Some(slope),
        );
    }
    let clamped = s_star
        .clamp(ACTIVE_CLAMP_MIN_MS as f64, ACTIVE_CLAMP_MAX_MS as f64)
        .round() as i64;
    let probe2_send = probes
        .iter()
        .map(|p| p.send_rel_ms)
        .fold(f64::NEG_INFINITY, f64::max);
    if (clamped as f64) - probe2_send < ACTIVE_PROBE_GAP_MS as f64 {
        return fallback_plan(
            "probe_key_gap",
            base_key_rel,
            base_safety_rel,
            Some(s_star),
            Some(slope),
        );
    }
    ActivePlan {
        key_rel_ms: clamped,
        safety_rel_ms: safety_shift(clamped, base_safety_rel),
        reason: "s_star",
        s_star_ms: Some(s_star),
        slope: Some(slope),
    }
}

/// Absolute shot times the scheduler reads. Active mode updates the key and,
/// when needed, the following safety shot. Shadow never touches this.
pub struct ShotClock {
    gate_ms: i64,
    times: Vec<AtomicI64>,
    mu: Mutex<()>,
    cv: Condvar,
    moved: AtomicUsize,
    reason: Mutex<String>,
}

impl ShotClock {
    pub fn from_grid(gate_ms: i64, start_ms: i64, end_ms: i64, spacing_ms: i64, max_shots: u64) -> Self {
        let mut times = Vec::new();
        if spacing_ms > 0 && max_shots > 0 {
            let mut index = 0u64;
            while index < max_shots {
                let scheduled = start_ms.saturating_add(index as i64 * spacing_ms);
                if scheduled >= end_ms {
                    break;
                }
                times.push(AtomicI64::new(scheduled));
                index += 1;
            }
        }
        Self {
            gate_ms,
            times,
            mu: Mutex::new(()),
            cv: Condvar::new(),
            moved: AtomicUsize::new(0),
            reason: Mutex::new(String::new()),
        }
    }

    pub fn len(&self) -> u64 {
        self.times.len() as u64
    }

    pub fn load(&self, index: u64) -> Option<i64> {
        self.times.get(index as usize).map(|t| t.load(Ordering::Acquire))
    }

    pub fn rel(&self, index: u64) -> Option<i64> {
        self.load(index).map(|ms| ms - self.gate_ms)
    }

    pub fn moved(&self) -> u64 {
        self.moved.load(Ordering::Acquire) as u64
    }

    pub fn reason(&self) -> String {
        self.reason.lock().expect("adapt reason").clone()
    }

    pub fn lock(&self) -> std::sync::MutexGuard<'_, ()> {
        self.mu.lock().expect("adapt clock")
    }

    pub fn wait_timeout<'a>(
        &'a self,
        guard: std::sync::MutexGuard<'a, ()>,
        timeout: Duration,
    ) -> std::sync::MutexGuard<'a, ()> {
        self.cv
            .wait_timeout(guard, timeout)
            .expect("adapt wait")
            .0
    }

    pub fn set_reason(&self, reason: &str) {
        let _guard = self.mu.lock().expect("adapt reason");
        *self.reason.lock().expect("adapt reason") = reason.to_string();
    }

    /// Apply a plan once. The mutex is held across the store and the wake so
    /// the scheduler cannot sleep through the new deadline.
    pub fn apply(&self, key_index: u64, base_key_rel: i64, plan: &ActivePlan) {
        let _guard = self.mu.lock().expect("adapt apply");
        let mut changed = 0usize;
        if let Some(slot) = self.times.get(key_index as usize) {
            let next = self.gate_ms + plan.key_rel_ms;
            let prev = slot.swap(next, Ordering::AcqRel);
            if prev != next {
                changed += 1;
            }
        }
        if let Some(safety_rel) = plan.safety_rel_ms {
            let safety_index = key_index + 1;
            if let Some(slot) = self.times.get(safety_index as usize) {
                let next = self.gate_ms + safety_rel;
                let prev = slot.swap(next, Ordering::AcqRel);
                if prev != next {
                    changed += 1;
                }
            }
        }
        self.moved.store(changed, Ordering::Release);
        *self.reason.lock().expect("adapt reason") = plan.reason.to_string();
        self.cv.notify_all();
        eprintln!(
            "{}",
            active_log_line(base_key_rel, plan.key_rel_ms, plan.reason)
        );
    }
}

/// `<prefix>-<shot>.json`
pub fn peer_file_name(prefix: &str, shot: u64) -> String {
    format!("{prefix}-{shot}.json")
}

/// Account prefix of a peer file name, or `None` if it is not `<prefix>-<digits>.json`.
pub fn peer_prefix_of(file_name: &str) -> Option<&str> {
    let stem = file_name.strip_suffix(".json")?;
    let (prefix, shot) = stem.rsplit_once('-')?;
    if prefix.is_empty() || shot.is_empty() || !shot.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    Some(prefix)
}

/// Default account prefix: the token-cache file stem (one file per account).
pub fn account_prefix_from_token_cache(token_cache: &Path) -> String {
    let stem = token_cache
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("account");
    let cleaned: String = stem
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() || c == '_' || c == '.' { c } else { '_' })
        .collect();
    if cleaned.is_empty() {
        "account".into()
    } else {
        cleaned
    }
}

pub fn tehran_today() -> NaiveDate {
    Utc::now().with_timezone(&Tehran).date_naive()
}

fn tehran_date_of(t: std::time::SystemTime) -> Option<NaiveDate> {
    let dt: DateTime<Utc> = t.into();
    Some(dt.with_timezone(&Tehran).date_naive())
}

/// `<dir>/<prefix>-<shot>.json`, rename-into-place.
#[derive(Clone, Debug)]
pub struct PeerStore {
    pub dir: PathBuf,
    pub prefix: String,
}

impl PeerStore {
    pub fn new(dir: PathBuf, prefix: String) -> Self {
        Self { dir, prefix }
    }

    pub fn path_for(&self, shot: u64) -> PathBuf {
        self.dir.join(peer_file_name(&self.prefix, shot))
    }

    /// Write to a temp name in the same directory, then `rename` over the target.
    pub fn write_point(&self, shot: u64, point: &ProbePoint) -> io::Result<PathBuf> {
        fs::create_dir_all(&self.dir)?;
        let target = self.path_for(shot);
        let tmp = self.dir.join(format!(
            ".{}.tmp-{}",
            peer_file_name(&self.prefix, shot),
            std::process::id()
        ));
        fs::write(&tmp, point.to_json().to_string())?;
        if let Err(e) = fs::rename(&tmp, &target) {
            let _ = fs::remove_file(&tmp);
            return Err(e);
        }
        Ok(target)
    }

    /// Every `<prefix>-<shot>.json` in the directory whose mtime is `today`
    /// (Tehran). `skip_prefix` drops this account's own files so the caller can
    /// merge its in-memory points without double counting.
    pub fn read_day(&self, today: NaiveDate, skip_prefix: Option<&str>) -> Vec<(String, u64, ProbePoint)> {
        let mut out = Vec::new();
        let Ok(entries) = fs::read_dir(&self.dir) else {
            return out;
        };
        for entry in entries.flatten() {
            let name = entry.file_name();
            let Some(name) = name.to_str() else { continue };
            let Some(prefix) = peer_prefix_of(name) else { continue };
            if skip_prefix == Some(prefix) {
                continue;
            }
            let Ok(meta) = entry.metadata() else { continue };
            if !meta.is_file() {
                continue;
            }
            let Some(day) = meta.modified().ok().and_then(tehran_date_of) else {
                continue;
            };
            if day != today {
                continue;
            }
            let Ok(text) = fs::read_to_string(entry.path()) else { continue };
            let Ok(value) = serde_json::from_str::<Value>(&text) else { continue };
            let Some(point) = ProbePoint::from_json(&value) else { continue };
            let shot = name
                .strip_suffix(".json")
                .and_then(|s| s.rsplit_once('-'))
                .and_then(|(_, n)| n.parse::<u64>().ok())
                .unwrap_or(0);
            out.push((prefix.to_string(), shot, point));
        }
        out.sort_by(|a, b| {
            a.0.cmp(&b.0).then(a.1.cmp(&b.1))
        });
        out
    }

    pub fn read_today(&self, skip_prefix: Option<&str>) -> Vec<(String, u64, ProbePoint)> {
        self.read_day(tehran_today(), skip_prefix)
    }
}

/// What a shot index is to the adaptive layer.
/// Probes feed the fit. The key shot is the one a future `on` mode would move.
/// Safety shots come after the key and are never moved in any mode.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ShotRole {
    Probe,
    Key,
    Safety,
}

impl ShotRole {
    pub fn as_str(&self) -> &'static str {
        match self {
            ShotRole::Probe => "probe",
            ShotRole::Key => "key",
            ShotRole::Safety => "safety",
        }
    }
}

/// `None` key: every shot is a probe.
pub fn shot_role(shot: u64, key_shot: Option<u64>) -> ShotRole {
    match key_shot {
        None => ShotRole::Probe,
        Some(k) if shot < k => ShotRole::Probe,
        Some(k) if shot == k => ShotRole::Key,
        Some(_) => ShotRole::Safety,
    }
}

/// `--key-index` must be a shot the grid can schedule.
pub fn validate_key_index(key_index: u64, last_index: Option<u64>) -> Result<u64, String> {
    match last_index {
        None => Err("--key-index: the burst grid is empty".into()),
        Some(last) if key_index > last => Err(format!(
            "--key-index {key_index} is past the last grid index {last} (burst_end / spacing / max_shots)"
        )),
        Some(_) => Ok(key_index),
    }
}

#[derive(Clone)]
pub struct AdaptiveOpts {
    pub mode: AdaptiveMode,
    /// `t = 0` for every relative millisecond in this module.
    pub gate_ms: i64,
    pub peer_dir: Option<PathBuf>,
    pub account_prefix: String,
    /// `--key-index`, default the last grid index. Shots before it are probes,
    /// shots after it are safety shots; neither the key nor a safety shot is a probe point.
    pub key_shot: Option<u64>,
    pub target_ms: f64,
    /// `linear` unless `--adaptive-model calibrated`.
    pub model: AdaptiveModel,
    pub coeffs: Option<CalibratedCoeffs>,
    /// Optional `J` from `--adaptive-params`. Missing file leaves this empty.
    pub jump_j: Option<f64>,
    pub params_sha256: Option<String>,
    /// `80 - W_star_hat` when `--adaptive-prior` loaded. Does not move a shot.
    pub prior_w: Option<f64>,
    pub prior_sha256: Option<String>,
    pub prior_interval80: Option<Value>,
    /// Set only for `active`, after the burst grid exists. Shadow leaves this empty.
    pub shot_clock: Option<Arc<ShotClock>>,
}

enum Msg {
    Probe {
        shot: u64,
        send_ms: i64,
        resp_ms: i64,
        class: String,
    },
    Flush(Sender<()>),
    Stop,
}

/// Shadow/active "would" decision after usable probes are known.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct ShadowWould {
    pub reason: String,
    /// `None` means JSON `null` (no move suggestion), e.g. `few_probes`.
    pub move_to: Option<i64>,
    pub decided: bool,
}

fn shadow_would_log_line(excluded: &[u64], reason: &str, move_to: Option<i64>) -> String {
    let move_s = match move_to {
        Some(ms) => ms.to_string(),
        None => "null".into(),
    };
    format!("ADAPT_SHADOW probes_excluded={excluded:?} reason={reason} would_move_to={move_s}")
}

/// Owns the adapt thread. `on_response` is a channel push and nothing else.
pub struct AdaptiveTracker {
    tx: Sender<Msg>,
    latest: Arc<Mutex<Option<AdaptiveEstimate>>>,
    handle: Option<JoinHandle<Vec<ProbePoint>>>,
    pub mode: AdaptiveMode,
    key_shot: Option<u64>,
    peer_dir: Option<PathBuf>,
    would: Arc<Mutex<WouldKeys>>,
    excluded: Arc<Mutex<Vec<u64>>>,
    shadow_would: Arc<Mutex<ShadowWould>>,
    pub params_sha256: Option<String>,
    pub prior_sha256: Option<String>,
    pub prior_interval80: Option<Value>,
}

impl AdaptiveTracker {
    pub fn start(opts: AdaptiveOpts) -> Self {
        let (tx, rx) = unbounded::<Msg>();
        let latest = Arc::new(Mutex::new(None));
        let latest_thread = Arc::clone(&latest);
        let store = opts
            .peer_dir
            .clone()
            .map(|dir| PeerStore::new(dir, opts.account_prefix.clone()));
        let gate_ms = opts.gate_ms;
        let target = opts.target_ms;
        let mode = opts.mode;
        let model = opts.model;
        let coeffs = opts.coeffs;
        let shot_clock = opts.shot_clock.clone();
        let key_index = opts.key_shot;
        let jump_j = opts.jump_j;
        let prior_w = opts.prior_w;
        let would = Arc::new(Mutex::new(WouldKeys::default()));
        let would_thread = Arc::clone(&would);
        let excluded = Arc::new(Mutex::new(Vec::new()));
        let excluded_thread = Arc::clone(&excluded);
        let shadow_would = Arc::new(Mutex::new(ShadowWould::default()));
        let shadow_would_thread = Arc::clone(&shadow_would);
        let handle = std::thread::Builder::new()
            .name("fire-adapt".into())
            .spawn(move || {
                let mut local: Vec<ProbePoint> = Vec::new();
                let mut decided = false;
                let mut would_logged = false;
                let mut shadow_decided = false;
                let finalize_few = |local: &Vec<ProbePoint>,
                                    excluded: &Mutex<Vec<u64>>,
                                    shadow: &Mutex<ShadowWould>,
                                    decided_flag: &mut bool| {
                    if *decided_flag || mode == AdaptiveMode::Off {
                        return;
                    }
                    if local.len() >= 2 {
                        return;
                    }
                    let excl = excluded.lock().expect("excluded").clone();
                    let reason = "few_probes";
                    eprintln!("{}", shadow_would_log_line(&excl, reason, None));
                    *shadow.lock().expect("shadow would") = ShadowWould {
                        reason: reason.into(),
                        move_to: None,
                        decided: true,
                    };
                    *decided_flag = true;
                    if mode == AdaptiveMode::Active {
                        if let (Some(clock), Some(key)) = (shot_clock.as_ref(), key_index) {
                            let base_key = clock.rel(key).unwrap_or(ACTIVE_BASE_KEY_MS);
                            eprintln!("{}", active_log_line(base_key, base_key, reason));
                            clock.set_reason(reason);
                        }
                    }
                };
                while let Ok(msg) = rx.recv() {
                    match msg {
                        Msg::Stop => {
                            finalize_few(
                                &local,
                                &excluded_thread,
                                &shadow_would_thread,
                                &mut shadow_decided,
                            );
                            break;
                        }
                        Msg::Flush(ack) => {
                            finalize_few(
                                &local,
                                &excluded_thread,
                                &shadow_would_thread,
                                &mut shadow_decided,
                            );
                            let _ = ack.send(());
                        }
                        Msg::Probe {
                            shot,
                            send_ms,
                            resp_ms,
                            class,
                        } => {
                            if !probe_class_usable(&class) {
                                let mut excl = excluded_thread.lock().expect("excluded");
                                if !excl.contains(&shot) {
                                    excl.push(shot);
                                    excl.sort_unstable();
                                }
                                continue;
                            }
                            let point = ProbePoint::from_abs(gate_ms, send_ms, resp_ms);
                            local.push(point);
                            let mut points = local.clone();
                            if let Some(store) = &store {
                                if let Err(e) = store.write_point(shot, &point) {
                                    eprintln!(
                                        "WARN peer-dir write {}: {e}",
                                        store.path_for(shot).display()
                                    );
                                }
                                for (_, _, p) in store.read_today(Some(&store.prefix)) {
                                    points.push(p);
                                }
                            }
                            if let Some(est) = estimate(&points, target) {
                                if mode != AdaptiveMode::Off {
                                    eprintln!("{}", adapt_log_line(&est));
                                }
                                *latest_thread.lock().expect("adaptive latest") = Some(est);
                            }
                            if !would_logged && local.len() >= 2 && mode != AdaptiveMode::Off {
                                let mut pair = local[..2].to_vec();
                                pair.sort_by(|p, q| {
                                    p.send_rel_ms
                                        .partial_cmp(&q.send_rel_ms)
                                        .unwrap_or(std::cmp::Ordering::Equal)
                                });
                                let linear = estimate(&pair, target).map(|e| e.s_star_ms);
                                let jump = jump_j.map(|j| would_key_jump(pair[1].w_est(), j));
                                let prior = prior_w.map(would_key_prior);
                                eprintln!("{}", would_log_line(linear, jump, prior));
                                *would_thread.lock().expect("would") =
                                    WouldKeys { linear, jump, prior };
                                would_logged = true;
                                let base_key = shot_clock
                                    .as_ref()
                                    .and_then(|c| key_index.and_then(|k| c.rel(k)))
                                    .unwrap_or(ACTIVE_BASE_KEY_MS);
                                let base_safety = shot_clock
                                    .as_ref()
                                    .and_then(|c| key_index.and_then(|k| c.rel(k + 1)));
                                let plan = plan_decision(
                                    &local[..2],
                                    base_key,
                                    base_safety,
                                    target,
                                    model,
                                    coeffs.as_ref(),
                                );
                                let move_to = if plan.reason == "few_probes" {
                                    None
                                } else {
                                    Some(plan.key_rel_ms)
                                };
                                let excl = excluded_thread.lock().expect("excluded").clone();
                                eprintln!(
                                    "{}",
                                    shadow_would_log_line(&excl, plan.reason, move_to)
                                );
                                *shadow_would_thread.lock().expect("shadow would") = ShadowWould {
                                    reason: plan.reason.into(),
                                    move_to,
                                    decided: true,
                                };
                                shadow_decided = true;
                            }
                            if mode == AdaptiveMode::Active && !decided && local.len() >= 2 {
                                if let (Some(clock), Some(key)) = (shot_clock.as_ref(), key_index) {
                                    let base_key = clock.rel(key).unwrap_or(ACTIVE_BASE_KEY_MS);
                                    let base_safety = clock.rel(key + 1);
                                    let plan = plan_decision(
                                        &local[..2],
                                        base_key,
                                        base_safety,
                                        target,
                                        model,
                                        coeffs.as_ref(),
                                    );
                                    clock.apply(key, base_key, &plan);
                                    decided = true;
                                }
                            }
                        }
                    }
                }
                local
            })
            .expect("spawn fire-adapt");
        Self {
            tx,
            latest,
            handle: Some(handle),
            mode,
            key_shot: opts.key_shot,
            peer_dir: opts.peer_dir,
            would,
            excluded,
            shadow_would,
            params_sha256: opts.params_sha256,
            prior_sha256: opts.prior_sha256,
            prior_interval80: opts.prior_interval80,
        }
    }

    pub fn role(&self, shot: u64) -> ShotRole {
        shot_role(shot, self.key_shot)
    }

    pub fn is_probe(&self, shot: u64) -> bool {
        self.role(shot) == ShotRole::Probe
    }

    pub fn key_shot(&self) -> Option<u64> {
        self.key_shot
    }

    pub fn would_keys(&self) -> WouldKeys {
        *self.would.lock().expect("would")
    }

    pub fn probes_excluded_live(&self) -> Vec<u64> {
        self.excluded.lock().expect("excluded").clone()
    }

    pub fn shadow_would(&self) -> ShadowWould {
        self.shadow_would.lock().expect("shadow would").clone()
    }

    /// Called from the response pump. Non-blocking: unbounded channel push.
    /// Non-`11000`/`ok` probe classes are recorded as excluded and never enter the fit.
    pub fn on_response(&self, shot: u64, send_ms: i64, resp_ms: i64, class: &str) {
        if !self.is_probe(shot) {
            return;
        }
        let _ = self.tx.send(Msg::Probe {
            shot,
            send_ms,
            resp_ms,
            class: class.to_string(),
        });
    }

    pub fn stamp_shadow_would(&self, report: &mut Value) {
        let would = self.shadow_would();
        report["adaptive_probes_excluded"] = json!(self.probes_excluded_live());
        if would.decided {
            report["adaptive_reason"] = json!(would.reason);
            report["adaptive_would_move_to"] = match would.move_to {
                Some(ms) => json!(ms),
                None => Value::Null,
            };
        }
    }

    pub fn latest(&self) -> Option<AdaptiveEstimate> {
        *self.latest.lock().expect("adaptive latest")
    }

    /// Wait until every queued probe has been fitted, then return the estimate.
    /// Only for after the burst (the report); never on the send path.
    pub fn flush(&self) -> Option<AdaptiveEstimate> {
        let (ack_tx, ack_rx) = crossbeam_channel::bounded(1);
        if self.tx.send(Msg::Flush(ack_tx)).is_ok() {
            let _ = ack_rx.recv_timeout(std::time::Duration::from_secs(5));
        }
        self.latest()
    }

    pub fn peer_dir(&self) -> Option<&Path> {
        self.peer_dir.as_deref()
    }

    /// Drain the queue, stop the thread, return the final estimate and the local points.
    pub fn finish(mut self) -> (Option<AdaptiveEstimate>, Vec<ProbePoint>) {
        let _ = self.tx.send(Msg::Stop);
        let local = self
            .handle
            .take()
            .and_then(|h| h.join().ok())
            .unwrap_or_default();
        (self.latest(), local)
    }
}

impl Drop for AdaptiveTracker {
    fn drop(&mut self) {
        let _ = self.tx.send(Msg::Stop);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

/// Index of the last shot the grid can schedule: the key shot. `None` if the
/// grid is empty.
pub fn last_grid_index(start_ms: i64, end_ms: i64, spacing_ms: i64, max_shots: u64) -> Option<u64> {
    if spacing_ms <= 0 || end_ms <= start_ms || max_shots == 0 {
        return None;
    }
    let span = end_ms - start_ms;
    let slots = (span + spacing_ms - 1) / spacing_ms;
    let n = (slots as u64).min(max_shots);
    if n == 0 {
        None
    } else {
        Some(n - 1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Deterministic ±3 ms wobble with zero mean over any 6 consecutive samples.
    fn wobble(i: usize) -> f64 {
        [3.0, -1.0, 2.0, -3.0, 1.0, -2.0][i % 6]
    }

    /// Quiet day: w ≈ 90 one minute out, rising to ≈ 220–230 at the gate.
    fn quiet_day() -> Vec<ProbePoint> {
        (0..60)
            .map(|i| {
                let t = -60_000.0 + i as f64 * 1_000.0;
                let w = 90.0 + 140.0 * (t + 60_000.0) / 60_000.0 + wobble(i);
                let d = w + BASE_RTT_MS;
                ProbePoint {
                    send_rel_ms: t,
                    resp_rel_ms: t + d,
                    d,
                }
            })
            .collect()
    }

    /// Heavy day: w ≈ 330 flat.
    fn heavy_day() -> Vec<ProbePoint> {
        (0..60)
            .map(|i| {
                let t = -60_000.0 + i as f64 * 1_000.0;
                let w = 330.0 + wobble(i);
                let d = w + BASE_RTT_MS;
                ProbePoint {
                    send_rel_ms: t,
                    resp_rel_ms: t + d,
                    d,
                }
            })
            .collect()
    }

    #[test]
    fn w_est_subtracts_the_base_rtt() {
        let p = ProbePoint::from_abs(1_000, 700, 1_050);
        assert_eq!(p.send_rel_ms, -300.0);
        assert_eq!(p.resp_rel_ms, 50.0);
        assert_eq!(p.d, 350.0);
        assert_eq!(p.w_est(), 336.0);
    }

    #[test]
    fn defaults_are_70_plus_10() {
        std::env::remove_var(T_OPEN_MS_ENV);
        std::env::remove_var(AIM_MS_ENV);
        assert_eq!(t_open_ms(), 70.0);
        assert_eq!(aim_ms(), 10.0);
        assert_eq!(target_ms(), 80.0);
    }

    #[test]
    fn quiet_day_s_star_near_minus_150() {
        let est = estimate(&quiet_day(), 80.0).unwrap();
        // Fit reaches w(0) ≈ 230 with slope ≈ 0.0023 → s* ≈ (80 − 230) / 1.0023 ≈ −150.
        assert!(
            (est.s_star_ms - (-150.0)).abs() <= 20.0,
            "s*={} fit={:?}",
            est.s_star_ms,
            est
        );
        assert!(est.slope > 0.0 && est.slope < 0.01, "{est:?}");
        assert_eq!(est.n_points, 60);
        assert!((est.known_at_ms - (-1_000.0 + 227.7 + 14.0)).abs() < 10.0, "{est:?}");
    }

    #[test]
    fn heavy_day_s_star_near_minus_260() {
        let est = estimate(&heavy_day(), 80.0).unwrap();
        // Flat 330 → slope 0 → s* = 80 − 330 = −250, inside the ±20 band of −260.
        assert!(
            (est.s_star_ms - (-260.0)).abs() <= 20.0,
            "s*={} fit={:?}",
            est.s_star_ms,
            est
        );
        assert!(est.slope.abs() < 1e-3, "{est:?}");
        assert!((est.intercept - 330.0).abs() < 2.0, "{est:?}");
    }

    #[test]
    fn slope_is_clamped_to_zero_and_one_point_five() {
        let falling: Vec<ProbePoint> = (0..10)
            .map(|i| {
                let t = -10_000.0 + i as f64 * 1_000.0;
                let d = 400.0 - 20.0 * i as f64;
                ProbePoint {
                    send_rel_ms: t,
                    resp_rel_ms: t + d,
                    d,
                }
            })
            .collect();
        let fit = fit_w(&falling).unwrap();
        assert_eq!(fit.slope, 0.0);
        let mean_w = falling.iter().map(|p| p.w_est()).sum::<f64>() / 10.0;
        assert!((fit.intercept - mean_w).abs() < 1e-9);

        let steep: Vec<ProbePoint> = (0..10)
            .map(|i| {
                let t = -100.0 + i as f64 * 10.0;
                let d = 100.0 + 30.0 * i as f64;
                ProbePoint {
                    send_rel_ms: t,
                    resp_rel_ms: t + d,
                    d,
                }
            })
            .collect();
        let fit = fit_w(&steep).unwrap();
        assert_eq!(fit.slope, 1.5);
        assert!(solve_s_star(&fit, 80.0).is_finite());
    }

    #[test]
    fn one_point_and_same_t_are_flat() {
        let one = [ProbePoint {
            send_rel_ms: -500.0,
            resp_rel_ms: -200.0,
            d: 300.0,
        }];
        let fit = fit_w(&one).unwrap();
        assert_eq!(fit.slope, 0.0);
        assert_eq!(fit.intercept, 286.0);
        assert_eq!(solve_s_star(&fit, 80.0), -206.0);
        let same_t = [one[0], ProbePoint { d: 320.0, ..one[0] }];
        let fit = fit_w(&same_t).unwrap();
        assert_eq!(fit.slope, 0.0);
        assert_eq!(fit.intercept, 296.0);
        assert!(fit_w(&[]).is_none());
    }

    #[test]
    fn mode_parses_shadow_only() {
        assert_eq!("shadow".parse::<AdaptiveMode>().unwrap(), AdaptiveMode::Shadow);
        assert_eq!("SHADOW".parse::<AdaptiveMode>().unwrap(), AdaptiveMode::Shadow);
        assert_eq!("off".parse::<AdaptiveMode>().unwrap(), AdaptiveMode::Off);
        assert_eq!("active".parse::<AdaptiveMode>().unwrap(), AdaptiveMode::Active);
        assert!("live".parse::<AdaptiveMode>().is_err());
    }

    #[test]
    fn peer_names_round_trip() {
        assert_eq!(peer_file_name("acct-a", 7), "acct-a-7.json");
        assert_eq!(peer_prefix_of("acct-a-7.json"), Some("acct-a"));
        assert_eq!(peer_prefix_of("sarkhati-session-12.json"), Some("sarkhati-session"));
        assert_eq!(peer_prefix_of(".acct-a-7.json.tmp-1"), None);
        assert_eq!(peer_prefix_of("notes.json"), None);
        assert_eq!(peer_prefix_of("acct-a-7.txt"), None);
        assert_eq!(
            account_prefix_from_token_cache(Path::new("/tmp/sarkhati-session-b.json")),
            "sarkhati_session_b"
        );
    }

    #[test]
    fn peer_files_from_three_accounts_are_all_used() {
        let dir = tempfile::tempdir().unwrap();
        let quiet = quiet_day();
        let stores: Vec<PeerStore> = ["acct_a", "acct_b", "acct_c"]
            .iter()
            .map(|p| PeerStore::new(dir.path().to_path_buf(), (*p).into()))
            .collect();
        // Spread the 60 synthetic points over three accounts, 20 each.
        for (i, point) in quiet.iter().enumerate() {
            let store = &stores[i % 3];
            let path = store.write_point((i / 3) as u64, point).unwrap();
            assert!(path.is_file());
            assert!(path.file_name().unwrap().to_str().unwrap().starts_with(&store.prefix));
        }
        // No temp files left behind.
        let leftovers: Vec<_> = fs::read_dir(dir.path())
            .unwrap()
            .flatten()
            .filter(|e| e.file_name().to_str().unwrap().starts_with('.'))
            .collect();
        assert!(leftovers.is_empty(), "{leftovers:?}");
        // A stale file from another day must be ignored.
        let stale = dir.path().join("acct_old-1.json");
        fs::write(
            &stale,
            ProbePoint {
                send_rel_ms: -1.0,
                resp_rel_ms: 9_000.0,
                d: 9_001.0,
            }
            .to_json()
            .to_string(),
        )
        .unwrap();
        let yesterday = std::time::SystemTime::now() - std::time::Duration::from_secs(2 * 86_400);
        let f = fs::OpenOptions::new().write(true).open(&stale).unwrap();
        f.set_modified(yesterday).unwrap();
        drop(f);
        // Garbage must be skipped, not fatal.
        fs::write(dir.path().join("acct_bad-3.json"), "{not json").unwrap();

        let all = stores[0].read_today(None);
        assert_eq!(all.len(), 60, "{all:?}");
        let prefixes: std::collections::BTreeSet<&str> =
            all.iter().map(|(p, _, _)| p.as_str()).collect();
        assert_eq!(prefixes.len(), 3);
        let points: Vec<ProbePoint> = all.iter().map(|(_, _, p)| *p).collect();
        let merged = estimate(&points, 80.0).unwrap();
        let alone = estimate(&quiet, 80.0).unwrap();
        assert_eq!(merged.n_points, 60);
        assert!((merged.s_star_ms - alone.s_star_ms).abs() < 1e-6);
        // Excluding one account's own prefix leaves the other two.
        let others = stores[0].read_today(Some("acct_a"));
        assert_eq!(others.len(), 40);
        assert!(others.iter().all(|(p, _, _)| p != "acct_a"));
        // Rewriting the same shot replaces the file (rename over).
        stores[0].write_point(0, &quiet[0]).unwrap();
        assert_eq!(stores[0].read_today(None).len(), 60);
    }

    #[test]
    fn tracker_merges_local_and_peer_points_off_the_caller_thread() {
        let dir = tempfile::tempdir().unwrap();
        let gate = 1_000_000i64;
        let heavy = heavy_day();
        // Two other accounts already wrote 40 heavy-day points today.
        for (i, point) in heavy.iter().take(40).enumerate() {
            let prefix = if i % 2 == 0 { "peer_x" } else { "peer_y" };
            PeerStore::new(dir.path().to_path_buf(), prefix.into())
                .write_point((i / 2) as u64, point)
                .unwrap();
        }
        let tracker = AdaptiveTracker::start(AdaptiveOpts {
            mode: AdaptiveMode::Shadow,
            gate_ms: gate,
            peer_dir: Some(dir.path().to_path_buf()),
            account_prefix: "me".into(),
            key_shot: Some(99),
            target_ms: 80.0,
            model: AdaptiveModel::Linear,
            coeffs: None,
            jump_j: None,
            params_sha256: None,
            prior_w: None,
            prior_sha256: None,
            prior_interval80: None,
            shot_clock: None,
        });
        // The key shot is not a probe.
        tracker.on_response(99, gate - 300, gate + 50, "11000");
        for (i, point) in heavy.iter().skip(40).enumerate() {
            let send = gate + point.send_rel_ms as i64;
            tracker.on_response(i as u64, send, send + point.d as i64, "11000");
        }
        let (est, local) = tracker.finish();
        let est = est.expect("estimate");
        assert_eq!(local.len(), 20);
        assert_eq!(est.n_points, 60, "{est:?}");
        assert!((est.s_star_ms - (-250.0)).abs() <= 5.0, "{est:?}");
        let mine = PeerStore::new(dir.path().to_path_buf(), "me".into());
        assert_eq!(mine.read_today(None).len(), 60);
        assert!(mine.path_for(19).is_file());
        assert!(!mine.path_for(99).exists());
        let line = adapt_log_line(&est);
        assert!(line.starts_with("ADAPT s_star=-25"), "{line}");
        assert!(line.contains(" known_at="), "{line}");
        assert!(line.ends_with(" n_points=60"), "{line}");
    }

    #[test]
    fn rich_record_keeps_probe_and_key_waits() {
        assert_eq!(account_prefix_from_order_id("1121FfsEDnrO9RyX"), Some("FfsEDn"));
        assert_eq!(account_prefix_from_order_id("id0"), None);
        let mut report = json!({
            "raw_offset_ms": -15.143,
            "handoff_us": {"p50": 6.0, "p99": 8.0, "n": 3},
            "size_read_warm_buying_ms": 10,
            "size_read_warm_symbol_ms": 15,
            "size_read_ready_buying_ms": 11,
            "size_read_ready_symbol_ms": 20,
            "shots": [
                {"index": 0, "sent_ms": 1000, "response_ms": 1141, "class": "11000", "conn_id": 0, "order_id": "1121FfsEDnoy{tJ3"},
                {"index": 1, "sent_ms": 1340, "response_ms": 1462, "class": "11000", "conn_id": 1, "order_id": "1121FfsEDnkl5+F4"},
                {"index": 2, "sent_ms": 1680, "response_ms": 1990, "class": "ok", "conn_id": 2, "order_id": "1121FfsEDnrO9RyX"}
            ]
        });
        stamp_rich_record(&mut report, Some(2));
        let rec = &report["record"];
        assert_eq!(rec["account_prefix"], "FfsEDn");
        assert_eq!(rec["raw_offset_ms"], -15.143);
        assert_eq!(rec["size_read_warm_buying_ms"], 10);
        assert_eq!(rec["size_read_ready_symbol_ms"], 20);
        assert_eq!(rec["handoff_us"]["p50"], 6.0);
        assert_eq!(rec["shots"][0]["d"], 141);
        assert_eq!(rec["shots"][0]["send_ms"], 1000);
        assert_eq!(rec["shots"][0]["conn_id"], 0);
        assert!((rec["w_probe1"].as_f64().unwrap() - (141.0 - BASE_RTT_MS)).abs() < 1e-9);
        assert!((rec["w_probe2"].as_f64().unwrap() - (122.0 - BASE_RTT_MS)).abs() < 1e-9);
        assert!((rec["w_key"].as_f64().unwrap() - (310.0 - BASE_RTT_MS)).abs() < 1e-9);
        assert_eq!(report["adaptive_probes_excluded"], json!([]));
        let scheduled = report["shots"][2]["sent_ms"].clone();
        stamp_rich_record(&mut report, Some(2));
        assert_eq!(report["shots"][2]["sent_ms"], scheduled);
    }

    #[test]
    fn a2_11_02_classes_give_few_probes_without_moving_schedule() {
        // A2 2026-11-02 shot classes with shadow key at index 2.
        let gate = 1_793_596_500_000i64;
        let scheduled = [gate - 819, gate - 479, gate - 139, gate + 201];
        let classes = ["13021", "11000", "13021", "ok"];
        let ds = [180i64, 146, 253, 631];
        let mut report = json!({
            "shots": (0..4u64).map(|i| json!({
                "index": i,
                "scheduled_ms": scheduled[i as usize],
                "sent_ms": scheduled[i as usize],
                "response_ms": scheduled[i as usize] + ds[i as usize],
                "class": classes[i as usize],
                "order_id": format!("1121FfBn4h{i}"),
            })).collect::<Vec<_>>(),
        });
        let before: Vec<i64> = report["shots"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| s["scheduled_ms"].as_i64().unwrap())
            .collect();
        stamp_rich_record(&mut report, Some(2));
        let after: Vec<i64> = report["shots"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| s["scheduled_ms"].as_i64().unwrap())
            .collect();
        assert_eq!(before, after, "scheduled_ms must stay equal");
        assert_eq!(report["adaptive_probes_excluded"], json!([0]));
        assert!((report["record"]["w_probe1"].as_f64().unwrap() - (146.0 - BASE_RTT_MS)).abs() < 1e-9);
        assert!(report["record"]["w_probe2"].is_null());

        let tracker = AdaptiveTracker::start(AdaptiveOpts {
            mode: AdaptiveMode::Shadow,
            gate_ms: gate,
            peer_dir: None,
            account_prefix: "FfBn4h".into(),
            key_shot: Some(2),
            target_ms: 80.0,
            model: AdaptiveModel::Linear,
            coeffs: None,
            jump_j: None,
            params_sha256: None,
            prior_w: None,
            prior_sha256: None,
            prior_interval80: None,
            shot_clock: None,
        });
        for i in 0..4u64 {
            tracker.on_response(
                i,
                scheduled[i as usize],
                scheduled[i as usize] + ds[i as usize],
                classes[i as usize],
            );
        }
        let _ = tracker.flush();
        let would = tracker.shadow_would();
        assert!(would.decided, "{would:?}");
        assert_eq!(would.reason, "few_probes");
        assert_eq!(would.move_to, None);
        assert_eq!(tracker.probes_excluded_live(), vec![0]);
        let mut stamped = report.clone();
        tracker.stamp_shadow_would(&mut stamped);
        assert_eq!(stamped["adaptive_reason"], "few_probes");
        assert!(stamped["adaptive_would_move_to"].is_null());
        let (est, local) = tracker.finish();
        assert_eq!(local.len(), 1, "only the 11000 probe enters the fit");
        assert_eq!(est.map(|e| e.n_points), Some(1));
        assert_eq!(
            shadow_would_log_line(&[0], "few_probes", None),
            "ADAPT_SHADOW probes_excluded=[0] reason=few_probes would_move_to=null"
        );
    }

    #[test]
    fn report_stamp_fields() {
        let mut report = json!({});
        stamp_report(&mut report, AdaptiveMode::Shadow, None);
        assert_eq!(report["adaptive_mode"], "shadow");
        assert!(report["adaptive_s_star"].is_null());
        assert!(report["adaptive_known_at"].is_null());
        assert!(report["adaptive_n_points"].is_null());
        assert_eq!(report["adaptive_moved_shots"], 0);
        let est = estimate(&heavy_day(), 80.0).unwrap();
        stamp_report(&mut report, AdaptiveMode::Shadow, Some(&est));
        assert_eq!(report["adaptive_n_points"], 60);
        assert!((report["adaptive_s_star"].as_f64().unwrap() + 250.0).abs() < 1.0);
        assert!(report["adaptive_known_at"].is_number());
    }

    #[test]
    fn roles_split_around_the_key_index() {
        // Plan: 4 shots at 500 ms, key at index 2, safety at index 3.
        assert_eq!(last_grid_index(0, 2_000, 500, 15_000), Some(3));
        assert_eq!(validate_key_index(2, Some(3)), Ok(2));
        assert_eq!(validate_key_index(3, Some(3)), Ok(3));
        assert!(validate_key_index(4, Some(3)).unwrap_err().contains("past the last grid index"));
        assert!(validate_key_index(0, None).is_err());
        let roles: Vec<ShotRole> = (0..4).map(|i| shot_role(i, Some(2))).collect();
        assert_eq!(
            roles,
            [ShotRole::Probe, ShotRole::Probe, ShotRole::Key, ShotRole::Safety]
        );
        assert_eq!(shot_role(7, None), ShotRole::Probe);
        assert_eq!(ShotRole::Safety.as_str(), "safety");
    }

    #[test]
    fn key_and_safety_shots_are_not_probe_points() {
        let dir = tempfile::tempdir().unwrap();
        let gate = 2_000_000i64;
        let tracker = AdaptiveTracker::start(AdaptiveOpts {
            mode: AdaptiveMode::Shadow,
            gate_ms: gate,
            peer_dir: Some(dir.path().to_path_buf()),
            account_prefix: "me".into(),
            key_shot: Some(2),
            target_ms: 80.0,
            model: AdaptiveModel::Linear,
            coeffs: None,
            jump_j: None,
            params_sha256: None,
            prior_w: None,
            prior_sha256: None,
            prior_interval80: None,
            shot_clock: None,
        });
        assert!(tracker.is_probe(0));
        assert!(tracker.is_probe(1));
        assert!(!tracker.is_probe(2));
        assert!(!tracker.is_probe(3));
        assert_eq!(tracker.role(3), ShotRole::Safety);
        for shot in 0..4u64 {
            let send = gate - 1_500 + shot as i64 * 500;
            tracker.on_response(shot, send, send + 344, "11000");
        }
        let (est, local) = tracker.finish();
        assert_eq!(local.len(), 2, "only the two probes before the key");
        assert_eq!(est.unwrap().n_points, 2);
        let mine = PeerStore::new(dir.path().to_path_buf(), "me".into());
        assert!(mine.path_for(0).is_file());
        assert!(mine.path_for(1).is_file());
        assert!(!mine.path_for(2).exists(), "key shot wrote a peer file");
        assert!(!mine.path_for(3).exists(), "safety shot wrote a peer file");
    }

    #[test]
    fn key_shot_is_the_last_grid_index() {
        assert_eq!(last_grid_index(0, 1_050, 500, 15_000), Some(2));
        assert_eq!(last_grid_index(0, 1_000, 500, 15_000), Some(1));
        assert_eq!(last_grid_index(0, 13_000, 1, 15_000), Some(12_999));
        assert_eq!(last_grid_index(0, 13_000, 1, 100), Some(99));
        assert_eq!(last_grid_index(0, 0, 1, 100), None);
        assert_eq!(last_grid_index(0, 10, 0, 100), None);
    }

    fn probe(send: f64, d: f64) -> ProbePoint {
        ProbePoint {
            send_rel_ms: send,
            resp_rel_ms: send + d,
            d,
        }
    }

    #[test]
    fn active_clamp_and_each_fallback() {
        // Equal delays: raw slope is 0. That is a light queue, fit as slope 0,
        // and the late s* clamps to -110. It is not a fallback.
        let flat = [probe(-2000.0, 100.0), probe(-1000.0, 100.0)];
        assert_eq!(raw_slope(&flat), 0.0);
        let flat_plan = plan_active(&flat, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert_eq!(flat_plan.reason, "s_star");
        assert_eq!(flat_plan.key_rel_ms, -110);
        assert_eq!(flat_plan.safety_rel_ms, Some(230));

        let negative = [probe(-880.0, 56.0), probe(-540.0, 40.0)];
        assert!(raw_slope(&negative) < 0.0);
        let light = plan_active(&negative, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert_eq!(light.reason, "s_star");
        assert_eq!(light.key_rel_ms, -110);

        let rising = [probe(-2000.0, 50.0), probe(-1000.0, 2000.0)];
        assert!(raw_slope(&rising) > 1.0, "{}", raw_slope(&rising));
        let steep = plan_active(&rising, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert_eq!(steep.reason, "slope");
        assert_eq!(steep.key_rel_ms, ACTIVE_BASE_KEY_MS);

        let one = [probe(-800.0, 200.0)];
        assert_eq!(
            plan_active(&one, ACTIVE_BASE_KEY_MS, None, 80.0).reason,
            "few_probes"
        );
        assert_eq!(
            plan_active(&one, ACTIVE_BASE_KEY_MS, None, 80.0).key_rel_ms,
            ACTIVE_BASE_KEY_MS
        );

        // Positive slope, but s* is still before known_at + 30.
        let late = [probe(-800.0, 400.0), probe(-400.0, 500.0)];
        let late_est = estimate(&late, 80.0).unwrap();
        assert!(raw_slope(&late) > 0.0 && raw_slope(&late) <= 1.0);
        assert!(late_est.s_star_ms - late_est.known_at_ms < 30.0);
        let known = plan_active(&late, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert_eq!(known.reason, "known_at_gap");
        assert_eq!(known.key_rel_ms, ACTIVE_BASE_KEY_MS);

        // s* below the clamp, probe 2 early enough that 320 ms is satisfied.
        let deep = [probe(-2000.0, 100.0), probe(-1500.0, 200.0)];
        let deep_est = estimate(&deep, 80.0).unwrap();
        assert!(deep_est.s_star_ms < -215.0, "{}", deep_est.s_star_ms);
        let down = plan_active(&deep, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert_eq!(down.reason, "s_star");
        assert_eq!(down.key_rel_ms, -215);
        assert!(down.safety_rel_ms.is_none());

        // s* above the clamp. Base safety +220 is closer than 340 ms after -110.
        let early = [probe(-2000.0, 20.0), probe(-1500.0, 30.0)];
        let early_est = estimate(&early, 80.0).unwrap();
        assert!(early_est.s_star_ms > -110.0, "{}", early_est.s_star_ms);
        let up = plan_active(&early, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert_eq!(up.reason, "s_star");
        assert_eq!(up.key_rel_ms, -110);
        assert_eq!(up.safety_rel_ms, Some(230));
        assert_eq!(29.0_f64.clamp(-215.0, -110.0).round() as i64, -110);

        // Old 10-26 send times still sit inside 320 ms of a -203 key.
        let tight = [probe(-849.0, 212.0), probe(-509.0, 257.0)];
        let gap = plan_active(&tight, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert!((estimate(&tight, 80.0).unwrap().s_star_ms + 203.44).abs() < 0.05);
        assert_eq!(gap.reason, "probe_key_gap");
        assert_eq!(gap.key_rel_ms, ACTIVE_BASE_KEY_MS);
        assert!(gap.safety_rel_ms.is_none());
    }

    #[test]
    fn replay_10_26_on_the_new_grid_moves_near_minus_207() {
        // Recorded delays, placed on probes -880 and -540. Formula unchanged,
        // so the historical send times still solve to -203.4.
        let recorded = [probe(-849.0, 212.0), probe(-509.0, 257.0)];
        let recorded_est = estimate(&recorded, 80.0).unwrap();
        assert!((recorded_est.s_star_ms + 203.4416).abs() < 0.01, "s*={}", recorded_est.s_star_ms);
        let probes = [probe(-880.0, 212.0), probe(-540.0, 257.0)];
        let est = estimate(&probes, 80.0).unwrap();
        assert!((est.s_star_ms + 207.06).abs() < 0.02, "s*={}", est.s_star_ms);
        let plan = plan_active(&probes, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert_eq!(plan.reason, "s_star");
        assert_eq!(plan.key_rel_ms, -207);
        assert!(plan.safety_rel_ms.is_none());
        assert!((plan.key_rel_ms as f64) - (-540.0) >= 320.0);
    }

    #[test]
    fn replay_10_24_negative_slope_clamps_to_minus_110() {
        let probes = [probe(-880.0, 56.0), probe(-540.0, 40.0)];
        assert!(raw_slope(&probes) < 0.0);
        let est = estimate(&probes, 80.0).unwrap();
        assert!((est.s_star_ms - 46.0).abs() < 0.01, "s*={}", est.s_star_ms);
        assert_eq!(est.slope, 0.0);
        let plan = plan_active(&probes, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert_eq!(plan.reason, "s_star");
        assert_eq!(plan.key_rel_ms, -110);
        assert_eq!(plan.safety_rel_ms, Some(230));
    }

    #[test]
    fn replay_10_25_on_the_new_grid_moves_to_minus_155() {
        let recorded = [probe(-800.0, 127.0), probe(-460.0, 184.0)];
        let recorded_est = estimate(&recorded, 80.0).unwrap();
        assert!((recorded_est.s_star_ms + 143.12).abs() < 0.2, "s*={}", recorded_est.s_star_ms);
        let probes = [probe(-880.0, 127.0), probe(-540.0, 184.0)];
        let est = estimate(&probes, 80.0).unwrap();
        assert!((est.s_star_ms + 154.61).abs() < 0.05, "s*={}", est.s_star_ms);
        let plan = plan_active(&probes, ACTIVE_BASE_KEY_MS, Some(140), 80.0);
        assert_eq!(plan.reason, "s_star");
        assert_eq!(plan.key_rel_ms, -155);
        assert_eq!(plan.safety_rel_ms, Some(185));
    }

    #[test]
    fn active_moves_key_when_the_probe_gap_is_at_least_320_and_shifts_safety() {
        // w rises slowly so s* lands near -203 and probe 2 is early enough.
        let probes = [probe(-1200.0, 200.0), probe(-700.0, 230.0)];
        let est = estimate(&probes, 80.0).unwrap();
        let plan = plan_active(&probes, -120, Some(220), 80.0);
        let clamped = est.s_star_ms.clamp(-215.0, -110.0).round() as i64;
        let gap = clamped as f64 - (-700.0);
        assert!(gap >= 320.0, "{gap}");
        assert!(est.s_star_ms - est.known_at_ms >= 30.0);
        assert!(raw_slope(&probes) > 0.0 && raw_slope(&probes) <= 1.0);
        assert_eq!(plan.reason, "s_star", "{plan:?} s*={}", est.s_star_ms);
        assert_eq!(plan.key_rel_ms, clamped);
        assert_eq!(plan.key_rel_ms, -168);
        assert!(plan.safety_rel_ms.is_none(), "220 is already >= 340 ms after -168");
        // Force the safety rule on its own.
        assert_eq!(safety_shift(-110, Some(220)), Some(230));
        assert_eq!(safety_shift(-203, Some(220)), None);
        assert_eq!(safety_shift(-120, Some(220)), None);
        assert_eq!(moved_shot_count(-120, &ActivePlan {
            key_rel_ms: -203,
            safety_rel_ms: Some(137),
            reason: "s_star",
            s_star_ms: Some(-203.0),
            slope: Some(0.1),
        }), 2);
    }

    #[test]
    fn active_tracker_retimes_only_the_key_and_shifts_safety() {
        let gate = 1_000_000i64;
        let start = gate - 880;
        let clock = Arc::new(ShotClock::from_grid(gate, start, gate + 500, 340, 10));
        assert_eq!(clock.rel(0), Some(-880));
        assert_eq!(clock.rel(1), Some(-540));
        assert_eq!(clock.rel(2), Some(-200));
        assert_eq!(clock.rel(3), Some(140));
        let tracker = AdaptiveTracker::start(AdaptiveOpts {
            mode: AdaptiveMode::Active,
            gate_ms: gate,
            peer_dir: None,
            account_prefix: "t".into(),
            key_shot: Some(2),
            target_ms: 80.0,
            model: AdaptiveModel::Linear,
            coeffs: None,
            jump_j: None,
            params_sha256: None,
            prior_w: None,
            prior_sha256: None,
            prior_interval80: None,
            shot_clock: Some(Arc::clone(&clock)),
        });
        tracker.on_response(0, gate - 2000, gate - 2000 + 20, "11000");
        tracker.on_response(1, gate - 1500, gate - 1500 + 30, "11000");
        let _ = tracker.finish();
        assert_eq!(clock.rel(0), Some(-880), "probe 0 moved");
        assert_eq!(clock.rel(1), Some(-540), "probe 1 moved");
        assert_eq!(clock.rel(2), Some(-110));
        assert_eq!(clock.rel(3), Some(230));
        assert_eq!(clock.moved(), 2);
        assert_eq!(clock.reason(), "s_star");
    }

    fn on_grid(d0: f64, d1: f64, t0: f64, t1: f64, target: f64) -> ActivePlan {
        plan_active(&[probe(t0, d0), probe(t1, d1)], ACTIVE_BASE_KEY_MS, Some(140), target)
    }

    #[test]
    fn replay_thirteen_server2_days_on_the_linear_grid() {
        // Recorded probe delays placed on sends -880 and -540, target 80.
        let days = [
            ("10-10", 190.0, 178.0, "s_star", -110),
            ("10-11", 131.0, 204.0, "s_star", -186),
            ("10-12", 156.0, 137.0, "s_star", -110),
            ("10-13", 137.0, 175.0, "s_star", -127),
            ("10-14", 164.0, 124.0, "s_star", -110),
            ("10-17", 355.0, 396.0, "known_at_gap", -200),
            ("10-18", 47.0, 75.0, "s_star", -110),
            ("10-19", 110.0, 154.0, "s_star", -115),
            ("10-20", 82.0, 131.0, "s_star", -110),
            ("10-21", 106.0, 99.0, "s_star", -110),
            ("10-24", 56.0, 40.0, "s_star", -110),
            ("10-25", 127.0, 184.0, "s_star", -155),
            ("10-26", 212.0, 257.0, "s_star", -207),
        ];
        for (day, d0, d1, reason, key) in days {
            let plan = on_grid(d0, d1, -880.0, -540.0, 80.0);
            assert_eq!(plan.reason, reason, "{day}");
            assert_eq!(plan.key_rel_ms, key, "{day} s*={:?}", plan.s_star_ms);
        }
    }

    #[test]
    fn adaptive_target_shifts_the_linear_key() {
        let at_80 = on_grid(212.0, 257.0, -880.0, -540.0, 80.0);
        let at_60 = on_grid(212.0, 257.0, -880.0, -540.0, 60.0);
        assert_eq!(at_80.key_rel_ms, -207);
        assert!(at_60.s_star_ms.unwrap() < at_80.s_star_ms.unwrap());
        assert_eq!(at_60.reason, "s_star");
    }

    #[test]
    fn calibrated_model_uses_coeffs_and_the_same_clamp() {
        let coeffs = CalibratedCoeffs { a: 0.0, b: 1.0, c: 0.0 };
        let probes = [probe(-540.0, 257.0), probe(-880.0, 212.0)];
        let plan = plan_decision(
            &probes,
            ACTIVE_BASE_KEY_MS,
            Some(140),
            80.0,
            AdaptiveModel::Calibrated,
            Some(&coeffs),
        );
        // Earlier probe is w=198, later is w=243. w_key = w_probe2 = 243.
        // key = 80 - 243 = -163.
        assert_eq!(plan.reason, "s_star");
        assert!((plan.s_star_ms.unwrap() + 163.0).abs() < 1e-9);
        assert_eq!(plan.key_rel_ms, -163);
        assert_eq!(
            plan_decision(
                &probes,
                ACTIVE_BASE_KEY_MS,
                Some(140),
                80.0,
                AdaptiveModel::Calibrated,
                None,
            )
            .reason,
            "coeffs"
        );
        assert_eq!("calibrated".parse::<AdaptiveModel>().unwrap(), AdaptiveModel::Calibrated);
        assert_eq!("linear".parse::<AdaptiveModel>().unwrap(), AdaptiveModel::Linear);
    }

    #[test]
    fn calibrated_params_file_sha256_is_stable() {
        assert_eq!(
            params_sha256(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("params.json");
        fs::write(&path, r#"{"a":1.5,"b":0.25,"c":0.75,"note":"ignored"}"#).unwrap();
        let (coeffs, sha) = load_calibrated_params(&path).unwrap();
        assert_eq!(coeffs.a, 1.5);
        assert_eq!(coeffs.b, 0.25);
        assert_eq!(coeffs.c, 0.75);
        assert_eq!(sha, params_sha256(&fs::read(&path).unwrap()));
        let bad = dir.path().join("bad.json");
        fs::write(&bad, r#"{"a":1}"#).unwrap();
        assert!(load_calibrated_params(&bad).unwrap_err().contains("`b`"));
    }

    #[test]
    fn earlier_probes_do_not_clear_10_17_known_at_gap() {
        let heavy = on_grid(355.0, 396.0, -880.0, -540.0, 80.0);
        assert_eq!(heavy.reason, "known_at_gap");
        let earlier = on_grid(355.0, 396.0, -1000.0, -620.0, 80.0);
        assert_eq!(earlier.reason, "known_at_gap", "s*={:?}", earlier.s_star_ms);
        assert!(earlier.s_star_ms.unwrap() - (-620.0 + 396.0) < 30.0);
        // Probe 2 has to answer before s*−30. With d=396 that is send <= about -756.
        let early_enough = on_grid(355.0, 396.0, -1200.0, -800.0, 80.0);
        assert_eq!(early_enough.reason, "s_star");
        assert_eq!(early_enough.key_rel_ms, -215);
        let gap_probe = -620.0_f64 - (-1000.0);
        let gap_key = -280.0_f64 - (-620.0);
        assert!(gap_probe >= 300.0 && gap_key >= 320.0);
    }

    #[test]
    fn would_keys_golden_10_27_and_10_31() {
        let day27 = [probe(-895.0, 106.0), probe(-535.0, 146.0)];
        let s27 = estimate(&day27, 80.0).unwrap().s_star_ms;
        assert!((s27 + 100.3).abs() < 1e-9, "{s27}");
        assert!((would_key_jump(146.0 - BASE_RTT_MS, 15.0) + 67.0).abs() < 1e-9);
        let day31 = [probe(-849.0, 141.0), probe(-509.0, 122.0)];
        let s31 = estimate(&day31, 80.0).unwrap().s_star_ms;
        assert!((s31 + 37.5).abs() < 1e-9, "{s31}");
        assert_eq!(estimate(&day31, 80.0).unwrap().slope, 0.0);
        assert!((would_key_jump(122.0 - BASE_RTT_MS, 15.0) + 43.0).abs() < 1e-9);
        assert!((would_key_prior(210.0) + 130.0).abs() < 1e-9);
        assert_eq!(
            would_log_line(Some(s27), None, None),
            "ADAPT_WOULD linear=-100.3 jump=none prior=none"
        );
        let missing = Path::new("/tmp/sarkhati-adaptive-params-missing.json");
        assert!(load_jump_j(missing).unwrap().is_none());
        assert!(load_prior_file(missing).unwrap().is_none());
        let dir = tempfile::tempdir().unwrap();
        let bad = dir.path().join("bad.json");
        fs::write(&bad, r#"{"J":"nope"}"#).unwrap();
        assert!(load_jump_j(&bad).unwrap_err().contains("`J`"));
    }

    #[test]
    fn own_bounds_use_send_times_only() {
        let mut report = json!({
            "shots": [
                {"index": 0, "sent_ms": 100, "response_ms": 900, "class": "11000"},
                {"index": 1, "sent_ms": 400, "response_ms": 950, "class": "11000"},
                {"index": 2, "sent_ms": 700, "response_ms": 1200, "class": "ok"},
                {"index": 3, "sent_ms": 200, "response_ms": 800, "class": "ok"}
            ]
        });
        assert_eq!(own_send_bounds(&report), (Some(400), Some(200)));
        stamp_would(
            &mut report,
            &WouldKeys { linear: Some(-100.3), jump: None, prior: Some(-130.0) },
            None,
            Some("abc"),
            Some(&json!([-160.0, -40.0])),
        );
        assert_eq!(report["adaptive_would_linear"], -100.3);
        assert_eq!(report["adaptive_would_jump"], "none");
        assert_eq!(report["adaptive_would_prior"], -130.0);
        assert_eq!(report["adaptive_params_sha256"], "none");
        assert_eq!(report["adaptive_prior_sha256"], "abc");
        assert_eq!(report["adaptive_own_l"], 400);
        assert_eq!(report["adaptive_own_r"], 200);
        assert_eq!(report["adaptive_interval80"][0], -160.0);
    }
}

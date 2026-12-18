//! `warm-probe` measurement. Phase 1 only.
//!
//! The 2 requests/second/connection cap is enforced here and nowhere else.
//! Phase 2 fire must not call `enforce_phase1_probe_rate`.

use crate::conn::{request_builder, substitute_client_ms, ConnPool, PoolConfig, Roots};
use bytes::Bytes;
use serde_json::{json, Value};
use std::fs;
use std::path::Path;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Phase 1 only. The fire engine must not inherit this gate.
pub const PHASE1_PROBE_MAX_RPS_PER_CONN: u64 = 2;

const IDLE_LADDER_S: [u64; 5] = [10, 30, 60, 120, 300];

struct ProbeRun {
    base_url: String,
    warm_path: String,
    clock_path: Option<String>,
    bearer: Option<String>,
    extra_headers: Vec<(String, String)>,
    duration_s: u64,
    interval_ms: u64,
    idle_test: bool,
    burst: bool,
    spacing_us: u64,
    burst_ms: u64,
    ntp: bool,
    ntp_samples: usize,
    ntp_spacing_ms: u64,
    report_path: std::path::PathBuf,
}

pub struct WarmProbeOpts {
    pub base_url: String,
    pub warm_path: String,
    pub clock_path: Option<String>,
    pub bearer: Option<String>,
    pub extra_headers: Vec<(String, String)>,
    pub conns: Option<usize>,
    pub duration_s: u64,
    pub interval_ms: u64,
    pub keepalive_ms: u64,
    pub idle_test: bool,
    /// Mock only. Rejected when `base_url` is not loopback.
    pub burst: bool,
    pub spacing_us: u64,
    pub burst_ms: u64,
    /// NTP-style samples on the warm pool. Does not touch `cmd_fire`.
    pub ntp: bool,
    pub ntp_samples: usize,
    pub ntp_spacing_ms: u64,
    pub report_path: std::path::PathBuf,
    pub roots: Roots,
}

/// Connections required so a shot every `spacing_ms` stays under the server's
/// per-connection stream cap, given the measured response p99.
/// `ceil(p99_rtt_ms / spacing_ms / max_concurrent_streams)`.
pub fn recommended_connection_count(
    p99_rtt_ms: f64,
    spacing_ms: f64,
    max_concurrent_streams: u64,
) -> u64 {
    if p99_rtt_ms <= 0.0 || spacing_ms <= 0.0 || max_concurrent_streams == 0 {
        return 1;
    }
    let need = p99_rtt_ms / spacing_ms / max_concurrent_streams as f64;
    (need.ceil() as u64).max(1)
}

pub fn enforce_phase1_probe_rate(base_url: &str, interval_ms: u64) -> Result<(), String> {
    if is_loopback(base_url) {
        return Ok(());
    }
    let min_interval = 1000 / PHASE1_PROBE_MAX_RPS_PER_CONN;
    if interval_ms < min_interval {
        return Err(format!(
            "phase 1 real-host cap is {PHASE1_PROBE_MAX_RPS_PER_CONN} requests/second/connection (interval_ms >= {min_interval}). this gate is not part of the phase 2 fire path"
        ));
    }
    Ok(())
}

fn is_loopback(base_url: &str) -> bool {
    let Ok(uri) = base_url.parse::<http::Uri>() else {
        return false;
    };
    matches!(
        uri.host(),
        Some("127.0.0.1") | Some("localhost") | Some("::1")
    )
}

pub fn percentile(samples: &[f64], p: f64) -> f64 {
    if samples.is_empty() {
        return 0.0;
    }
    let mut sorted = samples.to_vec();
    sorted.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let idx = ((sorted.len() - 1) as f64 * p).round() as usize;
    sorted[idx.min(sorted.len() - 1)]
}

pub async fn run_warm_probe(opts: WarmProbeOpts) -> Result<Value, String> {
    if !opts.idle_test {
        enforce_phase1_probe_rate(&opts.base_url, opts.interval_ms)?;
    }
    let WarmProbeOpts {
        base_url,
        warm_path,
        clock_path,
        bearer,
        extra_headers,
        conns,
        duration_s,
        interval_ms,
        keepalive_ms,
        idle_test,
        burst,
        spacing_us,
        burst_ms,
        ntp,
        ntp_samples,
        ntp_spacing_ms,
        report_path,
        roots,
    } = opts;
    if burst {
        reject_burst_host(&base_url)?;
    }
    let opts = ProbeRun {
        base_url: base_url.clone(),
        warm_path: warm_path.clone(),
        clock_path,
        bearer: bearer.clone(),
        extra_headers: extra_headers.clone(),
        duration_s,
        interval_ms,
        idle_test,
        burst,
        spacing_us,
        burst_ms,
        ntp,
        ntp_samples: ntp_samples.max(1),
        ntp_spacing_ms,
        report_path,
    };
    let pool = ConnPool::establish(PoolConfig {
        base_url,
        warm_path,
        bearer,
        extra_headers,
        conns,
        keepalive_ms,
        roots,
        spare_conns: 0,
        inflight_budget: 0,
        stall_ms: 0,
    })
    .await
    .map_err(|e| e.to_string())?;

    let clock = match &opts.clock_path {
        Some(path) => Some(sample_clock(&pool, &opts, path).await?),
        None => None,
    };

    let ntp_clock = if opts.ntp {
        Some(
            measure_ntp_offset(
                &pool,
                &opts.base_url,
                opts.bearer.as_deref(),
                &opts.extra_headers,
                opts.ntp_samples,
                Duration::from_millis(opts.ntp_spacing_ms),
            )
            .await?,
        )
    } else {
        None
    };
    let (steady, idle, burst_report) = if opts.idle_test {
        pool.set_keepalive(false);
        let idle = run_idle_ladder(&pool, &opts).await?;
        (None, Some(idle), None)
    } else if opts.burst {
        pool.set_keepalive(false);
        (None, None, Some(run_burst(&pool, &opts).await?))
    } else {
        (Some(run_steady(&pool, &opts).await?), None, None)
    };
    let warm = steady
        .as_ref()
        .map(|s| s.rtt_ms.clone())
        .unwrap_or_else(|| {
            burst_report
                .as_ref()
                .map(|b| b.rtt_ms.clone())
                .unwrap_or_default()
        });
    let send_us = steady
        .as_ref()
        .map(|s| s.send_us.clone())
        .unwrap_or_else(|| {
            burst_report
                .as_ref()
                .map(|b| b.send_us.clone())
                .unwrap_or_default()
        });

    let (new_tcp, new_tls) = pool.new_handshakes_after_warmup();
    let cold: Vec<Value> = pool
        .cold_samples()
        .into_iter()
        .map(|s| {
            json!({
                "slot": s.slot,
                "tcp_connect_ms": s.tcp_connect_ms,
                "tls_handshake_ms": s.tls_handshake_ms,
                "first_request_ms": s.first_request_ms,
            })
        })
        .collect();
    let reconnects: Vec<Value> = pool
        .reconnects()
        .into_iter()
        .map(|r| {
            json!({
                "slot": r.slot,
                "cause": r.cause,
                "at_unix_ms": r.at_unix_ms,
            })
        })
        .collect();
    let report = json!({
        "alpn": pool.alpn(),
        "max_concurrent_streams": pool.max_concurrent_streams(),
        "cold": cold,
        "warm": latency_block(&warm),
        "send_return_us": latency_block(&send_us),
        "response_status": status_counts(steady.as_ref().map(|s| s.statuses.as_slice()).unwrap_or(&[])),
        "saturated_count": pool.saturated_count(),
        "warmup_status": pool.warmup_statuses(),
        "recommended_conns": recommended_connection_count(
            percentile(&warm, 0.99),
            if opts.burst {
                opts.spacing_us as f64 / 1000.0
            } else {
                opts.interval_ms as f64
            },
            pool.max_concurrent_streams().unwrap_or(1) as u64,
        ),
        "new_tcp_connects": new_tcp,
        "new_tls_handshakes": new_tls,
        "reconnects": reconnects,
        "clock": clock.unwrap_or_else(|| json!({
            "offset_ms": null,
            "source": "none",
            "date_header_1s": false,
            "resolution": null,
        })),
        "idle_test": idle,
        "burst": burst_report.as_ref().map(|b| b.json()),
        "ntp": ntp_clock,
        "phase1_rate_cap_rps_per_conn": PHASE1_PROBE_MAX_RPS_PER_CONN,
        "phase1_rate_cap_note": "probe only; phase 2 fire must not inherit this cap",
    });
    write_report(&opts.report_path, &report)?;
    print_report(&report);
    Ok(report)
}

fn status_counts(statuses: &[u16]) -> Value {
    let mut map = serde_json::Map::new();
    for status in statuses {
        let key = status.to_string();
        let n = map.get(&key).and_then(|v| v.as_u64()).unwrap_or(0);
        map.insert(key, json!(n + 1));
    }
    Value::Object(map)
}

fn latency_block(samples: &[f64]) -> Value {
    json!({
        "n": samples.len(),
        "p50": percentile(samples, 0.50),
        "p90": percentile(samples, 0.90),
        "p99": percentile(samples, 0.99),
        "max": samples.iter().copied().fold(0.0_f64, f64::max),
    })
}

struct Steady {
    rtt_ms: Vec<f64>,
    send_us: Vec<f64>,
    statuses: Vec<u16>,
}

async fn run_steady(pool: &ConnPool, opts: &ProbeRun) -> Result<Steady, String> {
    let n = pool.slot_count();
    let deadline = Instant::now() + Duration::from_secs(opts.duration_s.max(1));
    let mut out = Steady {
        rtt_ms: Vec::new(),
        send_us: Vec::new(),
        statuses: Vec::new(),
    };
    while Instant::now() < deadline {
        let tick = Instant::now();
        for _ in 0..n {
            let req = request_builder(
                &opts.base_url,
                "GET",
                &opts.warm_path,
                Bytes::new(),
                opts.bearer.as_deref(),
                &opts.extra_headers,
            )
            .map_err(|e| e.to_string())?;
            let started = Instant::now();
            let handle = match pool.send(req).await {
                Ok(handle) => handle,
                Err(e) if e.is_saturated() => continue,
                Err(e) => return Err(e.to_string()),
            };
            out.send_us.push(started.elapsed().as_micros() as f64);
            let resp = handle
                .await
                .map_err(|_| "warm request task dropped".to_string())?
                .map_err(|e| e.to_string())?;
            if !(200..500).contains(&resp.status) {
                return Err(format!("warm status {}", resp.status));
            }
            out.statuses.push(resp.status);
            out.rtt_ms
                .push(started.elapsed().as_secs_f64() * 1000.0);
        }
        let spent = tick.elapsed();
        let gap = Duration::from_millis(opts.interval_ms);
        if spent < gap {
            tokio::time::sleep(gap - spent).await;
        }
    }
    let (tcp, tls) = pool.new_handshakes_after_warmup();
    if tcp != 0 || tls != 0 {
        return Err(format!(
            "steady run opened new handshakes tcp={tcp} tls={tls}"
        ));
    }
    Ok(out)
}

pub fn reject_burst_host(base_url: &str) -> Result<(), String> {
    if is_loopback(base_url) {
        Ok(())
    } else {
        Err("burst mode is limited to lab/mock on loopback".into())
    }
}

struct BurstReport {
    send_us: Vec<f64>,
    rtt_ms: Vec<f64>,
    saturated: u64,
}

impl BurstReport {
    fn json(&self) -> Value {
        json!({
            "send_return_us": latency_block(&self.send_us),
            "saturated_count": self.saturated,
        })
    }
}

async fn run_burst(pool: &ConnPool, opts: &ProbeRun) -> Result<BurstReport, String> {
    reject_burst_host(&opts.base_url)?;
    let spacing = Duration::from_micros(opts.spacing_us.max(1));
    let end = Instant::now() + Duration::from_millis(opts.burst_ms.max(1));
    let before = pool.saturated_count();
    let mut send_us = Vec::new();
    let mut handles = Vec::new();
    let mut next = Instant::now();
    while Instant::now() < end {
        let now = Instant::now();
        if now < next {
            tokio::time::sleep(next - now).await;
        }
        next += spacing;
        if Instant::now() >= end {
            break;
        }
        let req = request_builder(
            &opts.base_url,
            "GET",
            &opts.warm_path,
            Bytes::new(),
            opts.bearer.as_deref(),
            &opts.extra_headers,
        )
        .map_err(|e| e.to_string())?;
        let started = Instant::now();
        match pool.send(req).await {
            Ok(handle) => {
                send_us.push(started.elapsed().as_micros() as f64);
                handles.push((started, handle));
            }
            Err(e) if e.is_saturated() => {}
            Err(e) => return Err(e.to_string()),
        }
    }
    let mut rtt_ms = Vec::new();
    for (started, handle) in handles {
        if let Ok(joined) = tokio::time::timeout(Duration::from_secs(2), handle).await {
            if joined.ok().and_then(|r| r.ok()).is_some() {
                rtt_ms.push(started.elapsed().as_secs_f64() * 1000.0);
            }
        }
    }
    Ok(BurstReport {
        send_us,
        rtt_ms,
        saturated: pool.saturated_count().saturating_sub(before),
    })
}

#[derive(Clone, Debug)]
pub struct NtpRaw {
    pub rtt_ms: f64,
    pub offset_ms: f64,
    pub uncertainty_ms: f64,
}

#[derive(Clone, Debug)]
pub struct NtpChoice {
    pub index: usize,
    pub offset_ms: f64,
    pub uncertainty_ms: f64,
    pub min_rtt_ms: f64,
    pub max_rtt_ms: f64,
    pub offset_at_min_rtt_ms: f64,
    pub single_diff_ms: Option<f64>,
}

/// The one sample with the smallest RTT. Its offset is the chosen offset.
/// Uncertainty is that sample's RTT / 2. A tie keeps the earlier sample.
/// Phase 2 may call this. `cmd_fire` does not.
pub fn select_ntp_offset(samples: &[NtpRaw]) -> Option<NtpChoice> {
    if samples.is_empty() {
        return None;
    }
    let (index, best) = samples.iter().enumerate().min_by(|(_, a), (_, b)| {
        a.rtt_ms
            .partial_cmp(&b.rtt_ms)
            .unwrap_or(std::cmp::Ordering::Equal)
    })?;
    let max_rtt = samples
        .iter()
        .map(|s| s.rtt_ms)
        .fold(f64::MIN, f64::max);
    Some(NtpChoice {
        index,
        offset_ms: best.offset_ms,
        uncertainty_ms: best.rtt_ms / 2.0,
        min_rtt_ms: best.rtt_ms,
        max_rtt_ms: max_rtt,
        offset_at_min_rtt_ms: best.offset_ms,
        single_diff_ms: None,
    })
}

/// Sample standard deviation. Zero when fewer than two values.
pub fn stddev(samples: &[f64]) -> f64 {
    if samples.len() < 2 {
        return 0.0;
    }
    let n = samples.len() as f64;
    let mean = samples.iter().sum::<f64>() / n;
    let var = samples
        .iter()
        .map(|x| {
            let d = x - mean;
            d * d
        })
        .sum::<f64>()
        / (n - 1.0);
    var.sqrt()
}

pub fn rtt_jitter(samples: &[f64]) -> Value {
    let min = samples.iter().copied().fold(f64::MAX, f64::min);
    json!({
        "min": if samples.is_empty() { 0.0 } else { min },
        "p50": percentile(samples, 0.50),
        "p99": percentile(samples, 0.99),
        "max": samples.iter().copied().fold(0.0_f64, f64::max),
        "stddev": stddev(samples),
    })
}

struct WallMap {
    mono: Instant,
    wall_us: i128,
}

impl WallMap {
    fn now() -> Self {
        let wall_us = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_micros() as i128)
            .unwrap_or(0);
        Self {
            mono: Instant::now(),
            wall_us,
        }
    }

    fn us(&self, t: Instant) -> i128 {
        let delta = t.saturating_duration_since(self.mono).as_micros() as i128;
        self.wall_us + delta
    }
}

#[derive(Clone, Debug)]
pub struct FireOffsetPick {
    pub offset_ms: f64,
    pub uncertainty_ms: f64,
    pub min_rtt_ms: f64,
    pub kept: usize,
    pub spread_ms: f64,
}

/// Keep samples within 10 ms of the minimum RTT. The chosen offset is still
/// that minimum-RTT sample. `Err` carries the same pick plus why the gate failed.
pub fn select_fire_offset(samples: &[NtpRaw]) -> Result<FireOffsetPick, (FireOffsetPick, String)> {
    let Some(best) = select_ntp_offset(samples) else {
        let empty = FireOffsetPick {
            offset_ms: 0.0,
            uncertainty_ms: 0.0,
            min_rtt_ms: 0.0,
            kept: 0,
            spread_ms: 0.0,
        };
        return Err((empty, "no ntp samples".into()));
    };
    let kept: Vec<&NtpRaw> = samples
        .iter()
        .filter(|s| s.rtt_ms <= best.min_rtt_ms + 10.0)
        .collect();
    let (min_off, max_off) = kept.iter().fold((f64::MAX, f64::MIN), |(lo, hi), s| {
        (lo.min(s.offset_ms), hi.max(s.offset_ms))
    });
    let spread = if kept.is_empty() { 0.0 } else { max_off - min_off };
    let pick = FireOffsetPick {
        offset_ms: best.offset_ms,
        uncertainty_ms: best.uncertainty_ms,
        min_rtt_ms: best.min_rtt_ms,
        kept: kept.len(),
        spread_ms: spread,
    };
    if kept.len() < 5 {
        return Err((pick, format!("kept {} samples, need 5", kept.len())));
    }
    if spread > 10.0 {
        return Err((pick, format!("kept offset spread {spread:.3} ms exceeds 10")));
    }
    Ok(pick)
}

/// NTP-style offset on an already-warm pool.
/// `offset = S - (t0 + t1) / 2`, `uncertainty = (t1 - t0) / 2`.
/// Does not change the clock `cmd_fire` uses.
pub async fn collect_ntp_samples(
    pool: &ConnPool,
    base_url: &str,
    bearer: Option<&str>,
    extra_headers: &[(String, String)],
    samples: usize,
    spacing: Duration,
) -> Result<(Vec<NtpRaw>, Option<i64>), String> {
    let path_template = "/easy/api/account/server-time/{client_ms}";
    let map = WallMap::now();
    let mut raw = Vec::with_capacity(samples);
    let mut first_diff = None;
    for i in 0..samples {
        let tick = Instant::now();
        let path = substitute_client_ms(path_template);
        let req = request_builder(
            base_url,
            "GET",
            &path,
            Bytes::new(),
            bearer,
            extra_headers,
        )
        .map_err(|e| e.to_string())?;
        let t0 = Instant::now();
        let handle = pool.send(req).await.map_err(|e| format!("ntp send: {e}"))?;
        let resp = handle
            .await
            .map_err(|_| "ntp task dropped".to_string())?
            .map_err(|e| e.to_string())?;
        let t1 = Instant::now();
        let body: Value = serde_json::from_slice(&resp.body)
            .map_err(|_| format!("ntp status {} is not json", resp.status))?;
        let server_ms = body
            .get("serverTimestamp")
            .and_then(|v| v.as_i64())
            .ok_or_else(|| "ntp body missing serverTimestamp".to_string())?;
        if first_diff.is_none() {
            first_diff = body.get("diff").and_then(|v| v.as_i64());
        }
        let t0_us = map.us(t0);
        let t1_us = map.us(t1);
        let mid_us = (t0_us + t1_us) / 2;
        let server_us = server_ms as i128 * 1000;
        raw.push(NtpRaw {
            rtt_ms: (t1_us - t0_us) as f64 / 1000.0,
            offset_ms: (server_us - mid_us) as f64 / 1000.0,
            uncertainty_ms: (t1_us - t0_us) as f64 / 2000.0,
        });
        if i + 1 < samples {
            let spent = tick.elapsed();
            if spent < spacing {
                tokio::time::sleep(spacing - spent).await;
            }
        }
    }
    Ok((raw, first_diff))
}

pub async fn measure_ntp_offset(
    pool: &ConnPool,
    base_url: &str,
    bearer: Option<&str>,
    extra_headers: &[(String, String)],
    samples: usize,
    spacing: Duration,
) -> Result<Value, String> {
    let (raw, first_diff) =
        collect_ntp_samples(pool, base_url, bearer, extra_headers, samples, spacing).await?;
    let mut choice = select_ntp_offset(&raw).ok_or_else(|| "no ntp samples".to_string())?;
    choice.single_diff_ms = first_diff.map(|d| d as f64);
    let delta = choice
        .single_diff_ms
        .map(|d| choice.offset_ms - d);
    let rtts: Vec<f64> = raw.iter().map(|s| s.rtt_ms).collect();
    let table: Vec<Value> = raw
        .iter()
        .map(|s| json!({"rtt_ms": s.rtt_ms, "offset_ms": s.offset_ms}))
        .collect();
    Ok(json!({
        "offset_ms": choice.offset_ms,
        "uncertainty_ms": choice.uncertainty_ms,
        "chosen_index": choice.index,
        "min_rtt_ms": choice.min_rtt_ms,
        "max_rtt_ms": choice.max_rtt_ms,
        "offset_at_min_rtt_ms": choice.offset_at_min_rtt_ms,
        "samples": raw.len(),
        "spacing_ms": spacing.as_millis() as u64,
        "single_diff_ms": choice.single_diff_ms,
        "delta_vs_single_diff_ms": delta,
        "rtt_jitter": rtt_jitter(&rtts),
        "samples_table": table,
        "note": "min-rtt sample only; not applied to cmd_fire",
    }))
}

async fn run_idle_ladder(pool: &ConnPool, opts: &ProbeRun) -> Result<Vec<Value>, String> {
    let mut rows = Vec::new();
    for idle_s in IDLE_LADDER_S {
        let deadline = unix_ms() + 5_000;
        pool.ensure_ready(deadline, 0.0)
            .await
            .map_err(|e| format!("ensure_ready before {idle_s}s idle: {e}"))?;
        let (tcp_before, tls_before) = pool.new_handshakes_after_warmup();
        tokio::time::sleep(Duration::from_secs(idle_s)).await;
        let n = pool.slot_count().max(1);
        let mut killed = false;
        let mut cause = String::new();
        for id in 0..n {
            let req = request_builder(
                &opts.base_url,
                "GET",
                &opts.warm_path,
                Bytes::new(),
                opts.bearer.as_deref(),
                &opts.extra_headers,
            )
            .map_err(|e| e.to_string())?;
            match pool.send_on(id, req).await {
                Ok(handle) => match handle.await {
                    Ok(Ok(resp)) if (200..500).contains(&resp.status) => {}
                    Ok(Ok(resp)) => {
                        killed = true;
                        cause = format!("status {}", resp.status);
                    }
                    Ok(Err(e)) => {
                        killed = true;
                        cause = e.to_string();
                    }
                    Err(_) => {
                        killed = true;
                        cause = "response task dropped".into();
                    }
                },
                Err(e) => {
                    killed = true;
                    cause = e.to_string();
                }
            }
        }
        let repair_deadline = unix_ms() + 5_000;
        let repair = pool
            .ensure_ready(repair_deadline, 0.0)
            .await
            .map_err(|e| format!("ensure_ready after {idle_s}s: {e}"))?;
        let (tcp_after, tls_after) = pool.new_handshakes_after_warmup();
        let new_tcp = tcp_after.saturating_sub(tcp_before);
        let new_tls = tls_after.saturating_sub(tls_before);
        if new_tcp > 0 || new_tls > 0 {
            killed = true;
            if cause.is_empty() {
                cause = format!("new handshake tcp={new_tcp} tls={new_tls}");
            }
        }
        rows.push(json!({
            "idle_s": idle_s,
            "killed": killed,
            "cause": cause,
            "new_tcp_connects": new_tcp,
            "new_tls_handshakes": new_tls,
            "repaired_slots": repair.repaired,
        }));
    }
    Ok(rows)
}

async fn sample_clock(pool: &ConnPool, opts: &ProbeRun, path: &str) -> Result<Value, String> {
    let path = substitute_client_ms(path);
    crate::conn::reject_order_path(path.split('?').next().unwrap_or(path.as_str()))
        .map_err(|e| e.to_string())?;
    let req = request_builder(
        &opts.base_url,
        "GET",
        &path,
        Bytes::new(),
        opts.bearer.as_deref(),
        &opts.extra_headers,
    )
    .map_err(|e| e.to_string())?;
    let local_ms = unix_ms();
    let handle = pool.send_on(0, req).await.map_err(|e| e.to_string())?;
    let resp = handle
        .await
        .map_err(|_| "clock task dropped".to_string())?
        .map_err(|e| e.to_string())?;
    Ok(clock_from_response(local_ms, resp.status, &resp.headers, &resp.body))
}

pub fn clock_from_response(
    local_ms: i64,
    status: u16,
    headers: &[(String, String)],
    body: &[u8],
) -> Value {
    if let Some(v) = body_clock(local_ms, body) {
        return v;
    }
    if let Some(date) = headers.iter().find(|(k, _)| k.eq_ignore_ascii_case("date")) {
        if let Some(offset) = http_date_offset_ms(local_ms, &date.1) {
            return json!({
                "offset_ms": offset,
                "source": "http_date",
                "date_header_1s": true,
                "resolution": "1s",
                "status": status,
            });
        }
    }
    json!({
        "offset_ms": null,
        "source": "none",
        "date_header_1s": false,
        "resolution": null,
        "status": status,
    })
}

fn body_clock(local_ms: i64, body: &[u8]) -> Option<Value> {
    let v: Value = serde_json::from_slice(body).ok()?;
    let server = v.get("serverTimestamp")?.as_i64()?;
    let diff = v
        .get("diff")
        .and_then(|d| d.as_i64())
        .unwrap_or(server - local_ms);
    let resolution = if server.abs() > 10_000_000_000 {
        "ms"
    } else {
        "s"
    };
    let date_header_1s = resolution == "s";
    Some(json!({
        "offset_ms": diff,
        "source": "body.serverTimestamp",
        "date_header_1s": date_header_1s,
        "resolution": resolution,
        "server_timestamp": server,
        "note": "diff is serverTimestamp minus the client millisecond in the request. It is not the HTTP Date header. It still includes one-way transit.",
    }))
}

fn http_date_offset_ms(local_ms: i64, date: &str) -> Option<i64> {
    let parsed = chrono::DateTime::parse_from_rfc2822(date).ok()?;
    let server_ms = parsed.timestamp_millis();
    Some(server_ms - local_ms)
}

fn unix_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

fn write_report(path: &Path, report: &Value) -> Result<(), String> {
    let text = serde_json::to_string_pretty(report).map_err(|e| e.to_string())?;
    fs::write(path, text).map_err(|e| format!("write {}: {e}", path.display()))?;
    Ok(())
}

fn print_report(report: &Value) {
    println!(
        "alpn={} max_concurrent_streams={}",
        report["alpn"].as_str().unwrap_or("?"),
        report["max_concurrent_streams"]
    );
    if let Some(warm) = report.get("warm") {
        println!(
            "warm n={} p50={} p90={} p99={} max={}",
            warm["n"], warm["p50"], warm["p90"], warm["p99"], warm["max"]
        );
    }
    if let Some(send) = report.get("send_return_us") {
        println!(
            "send_return_us n={} p50={} p90={} p99={} max={}",
            send["n"], send["p50"], send["p90"], send["p99"], send["max"]
        );
    }
    println!(
        "saturated_count={} warmup_status={} response_status={} recommended_conns={}",
        report["saturated_count"],
        report["warmup_status"],
        report["response_status"],
        report["recommended_conns"]
    );
    println!(
        "after warmup new_tcp_connects={} new_tls_handshakes={}",
        report["new_tcp_connects"], report["new_tls_handshakes"]
    );
    if let Some(ntp) = report.get("ntp").filter(|v| !v.is_null()) {
        println!(
            "ntp offset_ms={} uncertainty_ms={} min_rtt_ms={} max_rtt_ms={} offset_at_min_rtt_ms={} single_diff_ms={} delta_vs_single_diff_ms={}",
            ntp["offset_ms"],
            ntp["uncertainty_ms"],
            ntp["min_rtt_ms"],
            ntp["max_rtt_ms"],
            ntp["offset_at_min_rtt_ms"],
            ntp["single_diff_ms"],
            ntp["delta_vs_single_diff_ms"]
        );
        let jitter = &ntp["rtt_jitter"];
        println!(
            "ntp rtt min={} p50={} p99={} max={} stddev={}",
            jitter["min"], jitter["p50"], jitter["p99"], jitter["max"], jitter["stddev"]
        );
        if let Some(rows) = ntp.get("samples_table").and_then(|v| v.as_array()) {
            for (i, row) in rows.iter().enumerate() {
                println!(
                    "ntp_sample i={i} rtt_ms={} offset_ms={}",
                    row["rtt_ms"], row["offset_ms"]
                );
            }
        }
    }
    println!(
        "clock source={} date_header_1s={} offset_ms={}",
        report["clock"]["source"], report["clock"]["date_header_1s"], report["clock"]["offset_ms"]
    );
    if let Some(rows) = report.get("idle_test").and_then(|v| v.as_array()) {
        for row in rows {
            println!(
                "idle_s={} killed={} cause={} new_tcp={} new_tls={}",
                row["idle_s"], row["killed"], row["cause"], row["new_tcp_connects"], row["new_tls_handshakes"]
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn percentile_p50_of_three() {
        let v = percentile(&[10.0, 30.0, 20.0], 0.5);
        assert!((v - 20.0).abs() < 1e-9);
    }

    #[test]
    fn real_host_rejects_fast_interval() {
        let err = enforce_phase1_probe_rate("https://api-mts.orbis.easytrader.ir", 100).unwrap_err();
        assert!(err.contains("phase 2"));
    }

    #[test]
    fn fire_offset_gate_keeps_the_min_rtt_sample() {
        let mut samples = Vec::new();
        for i in 0..6 {
            samples.push(NtpRaw {
                rtt_ms: 50.0 + i as f64,
                offset_ms: 16.0 + i as f64 * 0.4,
                uncertainty_ms: 0.0,
            });
        }
        let pick = select_fire_offset(&samples).unwrap();
        assert!((pick.offset_ms - 16.0).abs() < 1e-9);
        assert_eq!(pick.kept, 6);
        assert!(pick.spread_ms < 10.0);
        samples.push(NtpRaw { rtt_ms: 200.0, offset_ms: 90.0, uncertainty_ms: 0.0 });
        let pick = select_fire_offset(&samples).unwrap();
        assert_eq!(pick.kept, 6);
        let wide: Vec<NtpRaw> = (0..6)
            .map(|i| NtpRaw {
                rtt_ms: 50.0,
                offset_ms: i as f64 * 3.0,
                uncertainty_ms: 25.0,
            })
            .collect();
        let err = select_fire_offset(&wide).unwrap_err();
        assert!(err.1.contains("spread"));
        assert!((err.0.offset_ms - 0.0).abs() < 1e-9);
        let few = vec![NtpRaw { rtt_ms: 40.0, offset_ms: 1.0, uncertainty_ms: 20.0 }; 4];
        let err = select_fire_offset(&few).unwrap_err();
        assert!(err.1.contains("need 5"));
        assert!((err.0.offset_ms - 1.0).abs() < 1e-9);
    }

    #[test]
    fn ntp_picks_the_single_minimum_rtt_sample() {
        let samples = vec![
            NtpRaw { rtt_ms: 40.0, offset_ms: 10.0, uncertainty_ms: 20.0 },
            NtpRaw { rtt_ms: 12.0, offset_ms: 4.0, uncertainty_ms: 6.0 },
            NtpRaw { rtt_ms: 11.0, offset_ms: 2.0, uncertainty_ms: 99.0 },
            NtpRaw { rtt_ms: 13.0, offset_ms: 8.0, uncertainty_ms: 6.5 },
            NtpRaw { rtt_ms: 50.0, offset_ms: 90.0, uncertainty_ms: 25.0 },
            NtpRaw { rtt_ms: 11.0, offset_ms: 7.0, uncertainty_ms: 5.5 },
            NtpRaw { rtt_ms: 15.0, offset_ms: 1.0, uncertainty_ms: 7.5 },
        ];
        let choice = select_ntp_offset(&samples).unwrap();
        assert_eq!(choice.index, 2);
        assert!((choice.offset_ms - 2.0).abs() < 1e-9);
        assert!((choice.offset_at_min_rtt_ms - 2.0).abs() < 1e-9);
        assert!((choice.uncertainty_ms - 5.5).abs() < 1e-9);
        assert!((choice.min_rtt_ms - 11.0).abs() < 1e-9);
        assert!((choice.max_rtt_ms - 50.0).abs() < 1e-9);
    }

    #[test]
    fn rtt_jitter_reports_spread_and_stddev() {
        let jitter = rtt_jitter(&[10.0, 20.0, 30.0]);
        assert!((jitter["min"].as_f64().unwrap() - 10.0).abs() < 1e-9);
        assert!((jitter["p50"].as_f64().unwrap() - 20.0).abs() < 1e-9);
        assert!((jitter["max"].as_f64().unwrap() - 30.0).abs() < 1e-9);
        assert!((jitter["stddev"].as_f64().unwrap() - 10.0).abs() < 1e-9);
        assert!((stddev(&[10.0]) - 0.0).abs() < 1e-9);
    }

    #[test]
    fn recommended_conns_uses_the_stream_cap() {
        assert_eq!(recommended_connection_count(54.0, 1.0, 10), 6);
        assert_eq!(recommended_connection_count(54.0, 500.0, 10), 1);
        assert_eq!(recommended_connection_count(80.0, 1.0, 1), 80);
    }

    #[test]
    fn burst_rejects_a_real_host() {
        let err = reject_burst_host("https://api-mts.orbis.easytrader.ir").unwrap_err();
        assert!(err.contains("loopback"));
    }

    #[test]
    fn loopback_skips_the_phase1_cap() {
        assert!(enforce_phase1_probe_rate("http://127.0.0.1:9", 10).is_ok());
    }

    #[test]
    fn body_timestamp_is_millisecond_not_date_header() {
        let body = br#"{"serverTimestamp":1710000000123,"diff":4}"#;
        let v = clock_from_response(1710000000119, 200, &[], body);
        assert_eq!(v["source"], "body.serverTimestamp");
        assert_eq!(v["date_header_1s"], false);
        assert_eq!(v["resolution"], "ms");
        assert_eq!(v["offset_ms"], 4);
    }

    #[test]
    fn date_header_is_flagged_as_one_second() {
        let headers = vec![(
            "date".into(),
            "Wed, 23 Sep 2026 00:00:00 GMT".into(),
        )];
        let v = clock_from_response(0, 200, &headers, b"not-json");
        assert_eq!(v["source"], "http_date");
        assert_eq!(v["date_header_1s"], true);
        assert_eq!(v["resolution"], "1s");
    }
}

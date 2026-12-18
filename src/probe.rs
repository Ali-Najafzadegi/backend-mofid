//! Probe C — one-way / offset observability. Never applied to FIRE_EARLY_MS.

use crate::clock::{
    probe_metrics_valid, rank_uncertainty_ms, sample_median, sample_network_rtt_ms, sample_std_dev,
    ClockSample, CurlTiming, FIRE_EARLY_MS,
};
use crate::transport::{Transport, TransportError};
use serde_json::Value;
use std::thread;
use std::time::{Duration, Instant};

pub const MTS_BASE: &str = "https://api-mts.orbis.easytrader.ir";
pub const SERVER_TIME_PATH: &str = "/easy/api/account/server-time";
pub const PROBE_NOTE: &str = "do_not_apply: one_way must not feed fire_early_ms (stays 0). \
Mofid diff already bundles one-way.";

#[derive(Clone, Debug)]
pub struct ProbeResult {
    /// Median of one-way samples (`rtt/2` on curl, ACK/2e6 on BCC).
    pub one_way_ms: f64,
    /// Sample std-dev of those one-way values.
    pub one_way_jitter_ms: f64,
    /// `fire_offset_ms - one_way_ms`.
    pub drift_ms: f64,
    /// Mofid `diff` median = drift + one_way. Report-only wait clock.
    pub fire_offset_ms: f64,
    /// Alias of `fire_offset_ms` for the existing wait path.
    pub offset_ms: f64,
    /// `one_way_jitter_ms * 17.5`.
    pub rank_uncertainty: f64,
    pub srtt_ms: f64,
    /// Std-dev of full RTTs (curl / HTTP), distinct from one-way jitter.
    pub jitter_ms: f64,
    /// `srtt < 30ms AND one_way_jitter < 10ms`.
    pub valid: bool,
    pub n: usize,
    pub note: &'static str,
}

/// Build Probe C stats. Does not touch `FIRE_EARLY_MS`.
pub fn compose_probe_result(one_ways: &[f64], rtts: &[f64], diffs: &[f64]) -> ProbeResult {
    debug_assert_eq!(FIRE_EARLY_MS, 0.0);
    let one_way_ms = sample_median(one_ways);
    let one_way_jitter_ms = sample_std_dev(one_ways);
    let srtt_ms = sample_median(rtts);
    let jitter_ms = sample_std_dev(rtts);
    let fire_offset_ms = sample_median(diffs);
    ProbeResult {
        one_way_ms,
        one_way_jitter_ms,
        drift_ms: fire_offset_ms - one_way_ms,
        fire_offset_ms,
        offset_ms: fire_offset_ms,
        rank_uncertainty: rank_uncertainty_ms(one_way_jitter_ms),
        srtt_ms,
        jitter_ms,
        valid: probe_metrics_valid(srtt_ms, one_way_jitter_ms),
        n: rtts.len().max(one_ways.len()),
        note: PROBE_NOTE,
    }
}

/// Keep the lowest `keep_frac` of sorted RTTs (NTP min-delay family).
pub fn min_filter(rtts: &[f64], keep_frac: f64) -> Vec<f64> {
    if rtts.is_empty() {
        return Vec::new();
    }
    let mut xs = rtts.to_vec();
    xs.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    let keep = ((xs.len() as f64) * keep_frac.clamp(0.0, 1.0)).ceil() as usize;
    let keep = keep.clamp(1, xs.len());
    xs.truncate(keep);
    xs
}

pub fn std_dev(xs: &[f64]) -> f64 {
    sample_std_dev(xs)
}

fn rtt_of(resp: &crate::transport::Response) -> f64 {
    sample_network_rtt_ms(&ClockSample {
        client_ms: 0,
        server_timestamp_ms: 0,
        diff_ms: 0,
        rtt_ms: resp.duration_ms,
        curl_timing: Some(resp.curl_timing.clone()),
    })
}

fn parse_server_time(body: &[u8], client_ms: i64, rtt_ms: f64, curl: &CurlTiming) -> Option<ClockSample> {
    let v: Value = serde_json::from_slice(body).ok()?;
    let server = v.get("serverTimestamp")?.as_i64()?;
    let diff = v
        .get("diff")
        .and_then(|x| x.as_i64())
        .unwrap_or(server - client_ms);
    Some(ClockSample {
        client_ms,
        server_timestamp_ms: server,
        diff_ms: diff,
        rtt_ms,
        curl_timing: Some(curl.clone()),
    })
}

pub fn probe_one_way(
    transport: &mut Transport,
    token: &str,
    n: usize,
) -> Result<ProbeResult, TransportError> {
    probe_one_way_at(transport, token, n, MTS_BASE, 50)
}

#[derive(Clone, Debug)]
pub struct TimedProbeSample {
    pub mono_before_ns: i64,
    pub mono_after_ns: i64,
    pub rtt_ms: f64,
    pub diff_ms: Option<f64>,
}

/// `pause_ms` between samples (Python probe uses 50ms). Offset comes from
/// server-time JSON `diff` when the path is the Mofid clock endpoint.
pub fn probe_one_way_at(
    transport: &mut Transport,
    token: &str,
    n: usize,
    base_url: &str,
    pause_ms: u64,
) -> Result<ProbeResult, TransportError> {
    let (r, _) = probe_one_way_timed(transport, None, Some(token), n, base_url, pause_ms)?;
    Ok(r)
}

pub fn probe_one_way_session(
    transport: &mut Transport,
    session: &crate::auth::SessionCache,
    n: usize,
    base_url: &str,
    pause_ms: u64,
) -> Result<ProbeResult, TransportError> {
    let (r, _) = probe_one_way_timed(transport, Some(session), None, n, base_url, pause_ms)?;
    Ok(r)
}

pub fn probe_one_way_timed(
    transport: &mut Transport,
    session: Option<&crate::auth::SessionCache>,
    token: Option<&str>,
    n: usize,
    base_url: &str,
    pause_ms: u64,
) -> Result<(ProbeResult, Vec<TimedProbeSample>), TransportError> {
    let n = n.max(1);
    let base = base_url.trim_end_matches('/');
    let sample_url = |client_ms: i64| format!("{base}{SERVER_TIME_PATH}/{client_ms}");
    let get = |tx: &mut Transport, url: &str| -> Result<crate::transport::Response, TransportError> {
        if let Some(s) = session {
            tx.get_session(url, s)
        } else {
            tx.get(url, token.unwrap_or(""))
        }
    };

    let warm_ms = crate::clock::wall_time_ms();
    let _ = get(transport, &sample_url(warm_ms))?;

    let mut rtts = Vec::with_capacity(n);
    let mut diffs = Vec::new();
    let mut timed = Vec::with_capacity(n);
    for i in 0..n {
        let client_ms = crate::clock::wall_time_ms();
        let t0 = Instant::now();
        let mono0 = crate::clock::monotonic_ns();
        let r = get(transport, &sample_url(client_ms))?;
        let mono1 = crate::clock::monotonic_ns();
        let wall = t0.elapsed().as_secs_f64() * 1000.0;
        let rtt = {
            let net = rtt_of(&r);
            if net > 0.0 {
                net
            } else {
                wall
            }
        };
        rtts.push(rtt);
        let diff = parse_server_time(&r.body, client_ms, rtt, &r.curl_timing).map(|s| {
            diffs.push(s.diff_ms as f64);
            s.diff_ms as f64
        });
        timed.push(TimedProbeSample {
            mono_before_ns: mono0,
            mono_after_ns: mono1,
            rtt_ms: rtt,
            diff_ms: diff,
        });
        if pause_ms > 0 && i + 1 < n {
            thread::sleep(Duration::from_millis(pause_ms));
        }
    }

    let one_ways: Vec<f64> = rtts.iter().map(|r| r / 2.0).collect();
    Ok((compose_probe_result(&one_ways, &rtts, &diffs), timed))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::{ONE_WAY_JITTER_MAX_MS, RANK_UNCERTAINTY_PER_MS, RESYNC_SKIP_RTT_MS};

    #[test]
    fn test_probe_min_filter() {
        let rtts = vec![100.0, 5.0, 6.0, 7.0, 200.0, 8.0];
        let best = min_filter(&rtts, 0.25);
        assert!(best.iter().all(|&r| r < 10.0), "{best:?}");
    }

    #[test]
    fn compose_median_one_way_and_jitter_gate() {
        let one_ways = vec![4.0, 4.0, 4.0, 4.0];
        let rtts = vec![8.0, 8.0, 8.0, 8.0];
        let diffs = vec![40.0, 40.0, 40.0, 40.0];
        let r = compose_probe_result(&one_ways, &rtts, &diffs);
        assert!((r.one_way_ms - 4.0).abs() < 1e-9);
        assert!(r.one_way_jitter_ms.abs() < 1e-9);
        assert!((r.drift_ms - 36.0).abs() < 1e-9);
        assert!((r.fire_offset_ms - 40.0).abs() < 1e-9);
        assert!((r.offset_ms - r.fire_offset_ms).abs() < 1e-9);
        assert!(r.rank_uncertainty.abs() < 1e-9);
        assert!(r.valid);
        assert_eq!(FIRE_EARLY_MS, 0.0);
        assert_eq!(RESYNC_SKIP_RTT_MS, 30.0);
        assert_eq!(ONE_WAY_JITTER_MAX_MS, 10.0);
        assert_eq!(RANK_UNCERTAINTY_PER_MS, 17.5);
    }

    #[test]
    fn valid_false_when_one_way_jitter_high() {
        let one_ways = vec![4.0, 30.0, 4.0, 30.0];
        let rtts = vec![8.0, 60.0, 8.0, 60.0];
        let diffs = vec![40.0, 40.0, 40.0, 40.0];
        let r = compose_probe_result(&one_ways, &rtts, &diffs);
        assert!(r.one_way_jitter_ms >= 10.0, "{}", r.one_way_jitter_ms);
        assert!(!r.valid);
        assert!((r.rank_uncertainty - r.one_way_jitter_ms * 17.5).abs() < 1e-9);
        assert_eq!(FIRE_EARLY_MS, 0.0);
    }

    #[test]
    fn valid_false_when_srtt_at_threshold() {
        let one_ways = vec![15.0, 15.0, 15.0, 15.0];
        let rtts = vec![30.0, 30.0, 30.0, 30.0];
        let diffs = vec![50.0, 50.0, 50.0, 50.0];
        let r = compose_probe_result(&one_ways, &rtts, &diffs);
        assert!(!r.valid);
        assert!(r.one_way_jitter_ms < 10.0);
    }
}

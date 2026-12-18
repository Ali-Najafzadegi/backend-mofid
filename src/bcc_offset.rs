//! BCC kernel timestamps for Probe C. Report-only — never feeds FIRE_EARLY_MS.
//!
//! HTTP stays in libcurl-impersonate. The Python sidecar only traces
//! `tcp_sendmsg` / `tcp_recvmsg` for this process PID. The token is never
//! passed on argv (no `--token`, no `sudo python3 ... --token`).

use crate::auth::SessionCache;
use crate::clock::{
    probe_metrics_valid, rank_uncertainty_ms, sample_median, sample_std_dev, FIRE_EARLY_MS,
};
use crate::probe::{probe_one_way_timed, ProbeResult, TimedProbeSample, PROBE_NOTE};
use crate::transport::{Transport, TransportError};
use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

pub const BCC_NOTE: &str = "do_not_apply: bcc fire_offset_ms is mofid diff \
(observability). Do not subtract one_way into fire_early_ms (stays 0).";

#[derive(Clone, Debug)]
pub struct BccOffset {
    pub one_way_ms: f64,
    pub one_way_jitter_ms: f64,
    pub drift_ms: f64,
    pub fire_offset_ms: f64,
    pub rank_uncertainty: f64,
    pub srtt_ms: f64,
    pub jitter_ms: f64,
    pub method: &'static str,
    pub valid: bool,
    pub n: usize,
    pub note: &'static str,
}

impl BccOffset {
    pub fn from_curl(p: &ProbeResult) -> Self {
        Self {
            one_way_ms: p.one_way_ms,
            one_way_jitter_ms: p.one_way_jitter_ms,
            drift_ms: p.drift_ms,
            fire_offset_ms: p.fire_offset_ms,
            rank_uncertainty: p.rank_uncertainty,
            srtt_ms: p.srtt_ms,
            jitter_ms: p.jitter_ms,
            method: "curl",
            valid: p.valid,
            n: p.n,
            note: PROBE_NOTE,
        }
    }
}

/// HTTP/2 ACK / SETTINGS-class frames are typically 5 bytes.
pub const ACK_MAX_SIZE: u32 = 10;
pub const BODY_MIN_SIZE: u32 = 50;

#[derive(Clone, Debug)]
pub struct BpfEvent {
    pub ts_ns: i64,
    pub is_send: bool,
    pub size: u32,
}

/// Kernel RTT inside a userspace window: first sendmsg → later recvmsg.
pub fn kernel_rtt_ms(events: &[BpfEvent], start_ns: i64, end_ns: i64) -> Option<f64> {
    let in_win: Vec<&BpfEvent> = events
        .iter()
        .filter(|e| e.ts_ns >= start_ns && e.ts_ns <= end_ns)
        .collect();
    let send = in_win.iter().filter(|e| e.is_send).min_by_key(|e| e.ts_ns)?;
    let recv = in_win
        .iter()
        .filter(|e| !e.is_send && e.ts_ns >= send.ts_ns && e.size >= BODY_MIN_SIZE)
        .min_by_key(|e| e.ts_ns)
        .or_else(|| {
            in_win
                .iter()
                .filter(|e| !e.is_send && e.ts_ns >= send.ts_ns)
                .min_by_key(|e| e.ts_ns)
        })?;
    Some((recv.ts_ns - send.ts_ns) as f64 / 1_000_000.0)
}

/// First send in the window, then first recv with size ≤ 10 B.
/// `one_way_i = (t_ack - t_send) / 2e6`.
pub fn kernel_ack_one_way_ms(events: &[BpfEvent], start_ns: i64, end_ns: i64) -> Option<f64> {
    let in_win: Vec<&BpfEvent> = events
        .iter()
        .filter(|e| e.ts_ns >= start_ns && e.ts_ns <= end_ns)
        .collect();
    let send = in_win.iter().filter(|e| e.is_send).min_by_key(|e| e.ts_ns)?;
    let ack = in_win
        .iter()
        .filter(|e| !e.is_send && e.ts_ns >= send.ts_ns && e.size <= ACK_MAX_SIZE)
        .min_by_key(|e| e.ts_ns)?;
    Some((ack.ts_ns - send.ts_ns) as f64 / 2_000_000.0)
}

fn bcc_from_parts(
    one_ways: &[f64],
    rtts: &[f64],
    diffs: &[f64],
    method: &'static str,
) -> BccOffset {
    debug_assert_eq!(FIRE_EARLY_MS, 0.0);
    let one_way_ms = sample_median(one_ways);
    let one_way_jitter_ms = sample_std_dev(one_ways);
    let srtt_ms = sample_median(rtts);
    let jitter_ms = sample_std_dev(rtts);
    let fire_offset_ms = sample_median(diffs);
    BccOffset {
        one_way_ms,
        one_way_jitter_ms,
        drift_ms: fire_offset_ms - one_way_ms,
        fire_offset_ms,
        rank_uncertainty: rank_uncertainty_ms(one_way_jitter_ms),
        srtt_ms,
        jitter_ms,
        method,
        valid: probe_metrics_valid(srtt_ms, one_way_jitter_ms),
        n: one_ways.len().max(rtts.len()),
        note: BCC_NOTE,
    }
}

pub fn offset_from_kernel_rtts(rtts: &[f64], diffs: &[f64]) -> Option<BccOffset> {
    if rtts.is_empty() {
        return None;
    }
    let one_ways: Vec<f64> = rtts.iter().map(|r| r / 2.0).collect();
    Some(bcc_from_parts(&one_ways, rtts, diffs, "bcc"))
}

fn ack_one_ways_for_samples(events: &[BpfEvent], samples: &[TimedProbeSample]) -> Vec<f64> {
    samples
        .iter()
        .filter_map(|s| kernel_ack_one_way_ms(events, s.mono_before_ns, s.mono_after_ns))
        .filter(|r| *r > 0.0)
        .collect()
}

pub fn parse_bpf_jsonl(text: &str) -> Vec<BpfEvent> {
    let mut out = Vec::new();
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let Ok(v) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if v.get("kind").and_then(|x| x.as_str()) != Some("bpf") {
            continue;
        }
        let ts = v.get("ts_ns").and_then(|x| x.as_i64()).unwrap_or(0);
        let typ = v.get("type").and_then(|x| x.as_str()).unwrap_or("");
        let dir = v.get("direction").and_then(|x| x.as_u64());
        let is_send = typ == "tcp_sendmsg" || dir == Some(0);
        let size = v.get("size").and_then(|x| x.as_u64()).unwrap_or(0) as u32;
        out.push(BpfEvent {
            ts_ns: ts,
            is_send,
            size,
        });
    }
    out
}

fn kernel_rtts_for_samples(events: &[BpfEvent], samples: &[TimedProbeSample]) -> Vec<f64> {
    samples
        .iter()
        .filter_map(|s| kernel_rtt_ms(events, s.mono_before_ns, s.mono_after_ns))
        .filter(|r| *r > 0.0)
        .collect()
}

/// Curl-only path (no sidecar). Same HTTP as Probe C.
pub fn probe_with_curl(
    transport: &mut Transport,
    session: &SessionCache,
    n: usize,
    base_url: &str,
    pause_ms: u64,
) -> Result<BccOffset, TransportError> {
    let (p, _) = probe_one_way_timed(transport, Some(session), None, n, base_url, pause_ms)?;
    Ok(BccOffset::from_curl(&p))
}

struct Sidecar {
    child: Child,
    log: PathBuf,
}

impl Drop for Sidecar {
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

fn spawn_bcc_sidecar(pid: u32, seconds: u64) -> Option<Sidecar> {
    if std::env::var("SARKHATI_BCC")
        .map(|v| v == "0" || v.eq_ignore_ascii_case("off"))
        .unwrap_or(false)
    {
        return None;
    }
    let root = repo_root();
    let script = root.join("lab/bcc-observe/offset_probe.py");
    if !script.is_file() {
        return None;
    }
    let log = std::env::temp_dir().join(format!("sarkhati-bcc-offset-{pid}.jsonl"));
    let _ = fs::remove_file(&log);
    let file = fs::File::create(&log).ok()?;
    let seconds = seconds.max(8).to_string();
    let pid_s = pid.to_string();

    let mut docker = Command::new("docker");
    docker
        .args([
            "run",
            "--rm",
            "--privileged",
            "--pid=host",
            "--network=host",
            "-v",
            "/lib/modules:/lib/modules:ro",
            "-v",
            "/usr/src:/usr/src:ro",
            "-v",
            "/sys/kernel/btf:/sys/kernel/btf:ro",
            "-v",
            "/sys/kernel/debug:/sys/kernel/debug",
            "-v",
        ])
        .arg(format!("{}:/work", root.join("lab/bcc-observe").display()))
        .args([
            "sarkhati-bcc-observe:local",
            "python3",
            "/work/offset_probe.py",
            "--pid",
            &pid_s,
            "--seconds",
            &seconds,
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::from(file.try_clone().ok()?))
        .stderr(Stdio::null());
    if let Ok(child) = docker.spawn() {
        return Some(Sidecar { child, log });
    }

    let mut py = Command::new("python3");
    py.arg(&script)
        .args(["--pid", &pid_s, "--seconds", &seconds])
        .stdin(Stdio::null())
        .stdout(Stdio::from(file))
        .stderr(Stdio::null());
    let child = py.spawn().ok()?;
    Some(Sidecar { child, log })
}

fn wait_sidecar_ready(log: &Path, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if let Ok(text) = fs::read_to_string(log) {
            if text.contains("\"kind\": \"meta\"") || text.contains("\"kind\":\"meta\"") {
                return true;
            }
        }
        thread::sleep(Duration::from_millis(80));
    }
    false
}

/// Attach a PID sidecar (no token on argv), then run impersonated HTTP.
pub fn probe_with_bcc(
    transport: &mut Transport,
    session: &SessionCache,
    n: usize,
    base_url: &str,
    pause_ms: u64,
) -> Option<BccOffset> {
    let n = n.max(1);
    let seconds = ((n as u64).saturating_mul(pause_ms.max(1)) / 1000).saturating_add(20);
    let mut side = spawn_bcc_sidecar(std::process::id(), seconds)?;
    if !wait_sidecar_ready(&side.log, Duration::from_secs(12)) {
        return None;
    }
    let (curl, samples) =
        probe_one_way_timed(transport, Some(session), None, n, base_url, pause_ms).ok()?;
    thread::sleep(Duration::from_millis(200));
    let _ = side.child.kill();
    let _ = side.child.wait();
    let text = fs::read_to_string(&side.log).ok()?;
    let _ = fs::remove_file(&side.log);
    let events = parse_bpf_jsonl(&text);
    let diffs: Vec<f64> = samples.iter().filter_map(|s| s.diff_ms).collect();
    let curl_rtts: Vec<f64> = samples.iter().map(|s| s.rtt_ms).collect();
    let ack_one_ways = ack_one_ways_for_samples(&events, &samples);
    if !ack_one_ways.is_empty() {
        return Some(bcc_from_parts(&ack_one_ways, &curl_rtts, &diffs, "bcc"));
    }
    let rtts = kernel_rtts_for_samples(&events, &samples);
    offset_from_kernel_rtts(&rtts, &diffs).or_else(|| Some(BccOffset::from_curl(&curl)))
}

/// Prefer kernel RTT when the sidecar attaches; otherwise curl timings.
/// `fire_offset_ms` is mofid `diff` (report-only). FIRE_EARLY_MS stays 0.
pub fn probe_offset(
    transport: &mut Transport,
    session: &SessionCache,
    n: usize,
    base_url: &str,
    pause_ms: u64,
) -> Result<BccOffset, TransportError> {
    debug_assert_eq!(FIRE_EARLY_MS, 0.0);
    if let Some(bcc) = probe_with_bcc(transport, session, n, base_url, pause_ms) {
        return Ok(bcc);
    }
    probe_with_curl(transport, session, n, base_url, pause_ms)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::FIRE_EARLY_MS;
    use crate::probe::compose_probe_result;

    #[test]
    fn kernel_rtt_first_send_to_recv() {
        let ev = vec![
            BpfEvent {
                ts_ns: 1_000_000,
                is_send: true,
                size: 200,
            },
            BpfEvent {
                ts_ns: 21_000_000,
                is_send: false,
                size: 400,
            },
        ];
        let rtt = kernel_rtt_ms(&ev, 0, 30_000_000).unwrap();
        assert!((rtt - 20.0).abs() < 1e-9, "{rtt}");
    }

    #[test]
    fn kernel_ack_one_way_uses_recv_le_10() {
        let ev = vec![
            BpfEvent {
                ts_ns: 1_000_000,
                is_send: true,
                size: 200,
            },
            BpfEvent {
                ts_ns: 9_000_000,
                is_send: false,
                size: 5,
            },
            BpfEvent {
                ts_ns: 21_000_000,
                is_send: false,
                size: 400,
            },
        ];
        let one_way = kernel_ack_one_way_ms(&ev, 0, 30_000_000).unwrap();
        // (9e6 - 1e6) / 2e6 = 4.0 ms
        assert!((one_way - 4.0).abs() < 1e-9, "{one_way}");
        let body = kernel_rtt_ms(&ev, 0, 30_000_000).unwrap();
        assert!((body - 20.0).abs() < 1e-9, "{body}");
        assert_eq!(FIRE_EARLY_MS, 0.0);
    }

    #[test]
    fn min_filter_offset_does_not_touch_fire_early() {
        let rtts = vec![8.0, 8.2, 7.8, 8.1, 8.0, 7.9];
        let diffs = vec![40.0, 41.0, 39.0, 42.0, 40.0, 40.0];
        let o = offset_from_kernel_rtts(&rtts, &diffs).unwrap();
        assert_eq!(o.method, "bcc");
        assert!(o.one_way_ms < 5.0, "{}", o.one_way_ms);
        assert!(o.one_way_jitter_ms < 10.0, "{}", o.one_way_jitter_ms);
        assert!(o.valid);
        assert!((o.rank_uncertainty - o.one_way_jitter_ms * 17.5).abs() < 1e-9);
        assert_eq!(FIRE_EARLY_MS, 0.0);
        assert!(o.note.contains("do_not_apply"));
        assert!(o.fire_offset_ms > 30.0);
    }

    #[test]
    fn high_one_way_jitter_invalidates() {
        let rtts = vec![8.0, 60.0, 8.0, 60.0];
        let diffs = vec![40.0, 40.0, 40.0, 40.0];
        let o = offset_from_kernel_rtts(&rtts, &diffs).unwrap();
        assert!(o.one_way_jitter_ms >= 10.0);
        assert!(!o.valid);
        assert_eq!(FIRE_EARLY_MS, 0.0);
    }

    #[test]
    fn parse_jsonl_send_recv() {
        let text = r#"
{"kind":"meta","filter_pid":1}
{"kind":"bpf","type":"tcp_sendmsg","ts_ns":10,"size":100}
{"kind":"bpf","type":"tcp_recvmsg","ts_ns":20,"size":80}
"#;
        let ev = parse_bpf_jsonl(text);
        assert_eq!(ev.len(), 2);
        assert!(ev[0].is_send);
        assert!(!ev[1].is_send);
    }

    #[test]
    fn curl_map_keeps_fire_early_zero() {
        let p = compose_probe_result(&[12.0], &[24.0], &[40.0]);
        let o = BccOffset::from_curl(&p);
        assert_eq!(o.method, "curl");
        assert!((o.one_way_ms - 12.0).abs() < 1e-9);
        assert!((o.drift_ms - 28.0).abs() < 1e-9);
        assert!((o.fire_offset_ms - 40.0).abs() < 1e-9);
        assert_eq!(o.rank_uncertainty, p.rank_uncertainty);
        assert_eq!(FIRE_EARLY_MS, 0.0);
    }
}

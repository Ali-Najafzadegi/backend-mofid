//! `sense`: a read-only latency recorder.
//!
//! Sends GET requests at a fixed spacing over a warm pool and writes one line
//! per request: when it was sent and how long the answer took. A request does
//! not wait for the one before it, so a slow answer does not stop the sampling.
//!
//! GET only. The order endpoint is refused before any connection is opened.

use crate::conn::{
    reject_order_path, request_builder, substitute_client_ms, ConnPool, PoolConfig, Roots,
};
use crate::warm_probe::percentile;
use bytes::Bytes;
use serde_json::{json, Value};
use std::io::Write;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{mpsc, Arc};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// On a real host: at most 50 requests a second in total.
pub const SENSE_MIN_SPACING_MS: u64 = 20;
/// On a real host: at most three minutes.
pub const SENSE_MAX_DURATION_S: u64 = 180;
/// With `bodies`: at most this much of an answer is kept on its line.
pub const SENSE_BODY_MAX: usize = 256 * 1024;

pub struct SenseOpts {
    pub base_url: String,
    pub bearer: Option<String>,
    pub extra_headers: Vec<(String, String)>,
    /// `(tag, GET path)`, sent in turn. `{client_ms}` is replaced at send time.
    pub paths: Vec<(String, String)>,
    /// Gap between two request starts, whatever their path.
    pub spacing_ms: u64,
    /// Wait until this wall-clock time before the first request. `None` starts now.
    pub start_unix_ms: Option<i64>,
    pub duration_s: u64,
    pub conns: Option<usize>,
    /// A request is skipped while this many answers are still outstanding.
    pub max_in_flight: usize,
    /// Keep the text of every answer on its line (`"body"`), cut at [`SENSE_BODY_MAX`] bytes.
    pub bodies: bool,
    pub out: PathBuf,
    pub roots: Roots,
}

/// `tag=/path` -> `(tag, path)`.
pub fn parse_sense_path(arg: &str) -> Result<(String, String), String> {
    let (tag, path) = arg
        .split_once('=')
        .ok_or_else(|| format!("--path {arg:?} must look like tag=/some/path"))?;
    let tag_ok = !tag.is_empty()
        && tag
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-');
    if !tag_ok {
        return Err(format!("--path tag {tag:?} must be letters, digits, _ or -"));
    }
    if !path.starts_with('/') {
        return Err(format!("--path {arg:?}: the path must start with /"));
    }
    reject_order_path(path).map_err(|e| e.to_string())?;
    Ok((tag.to_string(), path.to_string()))
}

fn is_loopback(base_url: &str) -> bool {
    base_url
        .parse::<http::Uri>()
        .ok()
        .and_then(|u| u.host().map(str::to_string))
        .map(|h| h == "127.0.0.1" || h == "localhost" || h == "::1" || h == "[::1]")
        .unwrap_or(false)
}

pub fn validate_sense(opts: &SenseOpts) -> Result<(), String> {
    if opts.paths.is_empty() {
        return Err("sense needs at least one --path tag=/path".into());
    }
    for (_, path) in &opts.paths {
        reject_order_path(path).map_err(|e| e.to_string())?;
    }
    if opts.spacing_ms == 0 || opts.duration_s == 0 {
        return Err("spacing_ms and duration_s must be above 0".into());
    }
    if !is_loopback(&opts.base_url) {
        if opts.spacing_ms < SENSE_MIN_SPACING_MS {
            return Err(format!(
                "spacing_ms {} is below {SENSE_MIN_SPACING_MS} on a real host",
                opts.spacing_ms
            ));
        }
        if opts.duration_s > SENSE_MAX_DURATION_S {
            return Err(format!(
                "duration_s {} is above {SENSE_MAX_DURATION_S} on a real host",
                opts.duration_s
            ));
        }
    }
    Ok(())
}

fn unix_us() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_micros() as i64)
        .unwrap_or(0)
}

fn round3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

/// The line of one answered request.
pub fn sense_row(tag: &str, sent_us: i64, flush_us: u128, ms: f64, status: u16, body: &[u8]) -> Value {
    let mut row = json!({
        "t_us": sent_us,
        "tag": tag,
        "status": status,
        "ms": round3(ms),
        "flush_us": flush_us as u64,
        "bytes": body.len(),
    });
    if let Some(server_ms) = serde_json::from_slice::<Value>(body)
        .ok()
        .and_then(|v| v.get("serverTimestamp").and_then(|s| s.as_i64()))
    {
        row["server_ms"] = json!(server_ms);
    }
    row
}

fn summary(rows: &[(String, f64, u16)], tags: &[String], skipped: usize, errors: usize) -> Value {
    let mut per_tag = serde_json::Map::new();
    for tag in tags {
        let ms: Vec<f64> = rows.iter().filter(|r| &r.0 == tag).map(|r| r.1).collect();
        let mut statuses = serde_json::Map::new();
        for r in rows.iter().filter(|r| &r.0 == tag) {
            let key = r.2.to_string();
            let n = statuses.get(&key).and_then(|v| v.as_u64()).unwrap_or(0);
            statuses.insert(key, json!(n + 1));
        }
        per_tag.insert(
            tag.clone(),
            json!({
                "n": ms.len(),
                "min": ms.iter().copied().fold(f64::MAX, f64::min).min(if ms.is_empty() { 0.0 } else { f64::MAX }),
                "p50": percentile(&ms, 0.50),
                "p90": percentile(&ms, 0.90),
                "max": ms.iter().copied().fold(0.0_f64, f64::max),
                "status": statuses,
            }),
        );
    }
    json!({ "tags": per_tag, "skipped": skipped, "errors": errors })
}

pub async fn run_sense(opts: SenseOpts) -> Result<Value, String> {
    validate_sense(&opts)?;
    let file = std::fs::File::create(&opts.out)
        .map_err(|e| format!("create {}: {e}", opts.out.display()))?;
    let pool = ConnPool::establish(PoolConfig {
        base_url: opts.base_url.clone(),
        warm_path: opts.paths[0].1.clone(),
        bearer: opts.bearer.clone(),
        extra_headers: opts.extra_headers.clone(),
        conns: opts.conns,
        keepalive_ms: 10_000,
        roots: opts.roots,
        spare_conns: 0,
        inflight_budget: 0,
        stall_ms: 0,
    })
    .await
    .map_err(|e| e.to_string())?;
    let pool = Arc::new(pool);

    if let Some(start_ms) = opts.start_unix_ms {
        let wait_us = start_ms * 1000 - unix_us();
        if wait_us > 0 {
            tokio::time::sleep(Duration::from_micros(wait_us as u64)).await;
        }
    }

    // One writer thread, so a slow disk never delays a send.
    let (tx, rx) = mpsc::channel::<Value>();
    let writer = std::thread::spawn(move || {
        let mut out = std::io::BufWriter::new(file);
        let mut done: Vec<(String, f64, u16)> = Vec::new();
        let (mut skipped, mut errors) = (0usize, 0usize);
        for row in rx {
            if row.get("skip").is_some() {
                skipped += 1;
            } else if row.get("error").is_some() {
                errors += 1;
            } else if let (Some(tag), Some(ms), Some(status)) =
                (row["tag"].as_str(), row["ms"].as_f64(), row["status"].as_u64())
            {
                done.push((tag.to_string(), ms, status as u16));
            }
            let _ = writeln!(out, "{row}");
            let _ = out.flush();
        }
        (done, skipped, errors)
    });

    let in_flight = Arc::new(AtomicUsize::new(0));
    let spacing = Duration::from_millis(opts.spacing_ms);
    let begin = tokio::time::Instant::now();
    let end = begin + Duration::from_secs(opts.duration_s);
    let mut i: u32 = 0;
    loop {
        let due = begin + spacing * i;
        if due >= end {
            break;
        }
        tokio::time::sleep_until(due).await;
        let (tag, path) = &opts.paths[i as usize % opts.paths.len()];
        i += 1;
        if in_flight.load(Ordering::Acquire) >= opts.max_in_flight.max(1) {
            let _ = tx.send(json!({"t_us": unix_us(), "tag": tag, "skip": "in_flight"}));
            continue;
        }
        let req = request_builder(
            &opts.base_url,
            "GET",
            &substitute_client_ms(path),
            Bytes::new(),
            opts.bearer.as_deref(),
            &opts.extra_headers,
        )
        .map_err(|e| e.to_string())?;
        let sent_us = unix_us();
        let t0 = Instant::now();
        let handle = match pool.send(req).await {
            Ok(handle) => handle,
            Err(e) if e.is_saturated() => {
                let _ = tx.send(json!({"t_us": sent_us, "tag": tag, "skip": "saturated"}));
                continue;
            }
            Err(e) => {
                let _ = tx.send(json!({"t_us": sent_us, "tag": tag, "error": e.to_string()}));
                continue;
            }
        };
        let flush_us = t0.elapsed().as_micros();
        in_flight.fetch_add(1, Ordering::AcqRel);
        let (tx, in_flight, tag) = (tx.clone(), in_flight.clone(), tag.clone());
        let bodies = opts.bodies;
        tokio::spawn(async move {
            let answer = handle.await;
            let ms = t0.elapsed().as_secs_f64() * 1000.0;
            in_flight.fetch_sub(1, Ordering::AcqRel);
            let row = match answer {
                Ok(Ok(resp)) => {
                    let mut row = sense_row(&tag, sent_us, flush_us, ms, resp.status, &resp.body);
                    if bodies {
                        let cut = resp.body.len().min(SENSE_BODY_MAX);
                        row["body"] = json!(String::from_utf8_lossy(&resp.body[..cut]));
                    }
                    row
                }
                Ok(Err(e)) => json!({"t_us": sent_us, "tag": tag, "ms": round3(ms), "error": e.to_string()}),
                Err(_) => json!({"t_us": sent_us, "tag": tag, "error": "request task dropped"}),
            };
            let _ = tx.send(row);
        });
    }
    // Late answers: wait up to five seconds, then stop.
    let patience = Instant::now() + Duration::from_secs(5);
    while in_flight.load(Ordering::Acquire) > 0 && Instant::now() < patience {
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    drop(tx);
    // Tasks that are still waiting hold a sender; the writer ends when they do.
    let unanswered = in_flight.load(Ordering::Acquire);
    let (done, skipped, errors) = if unanswered == 0 {
        writer.join().map_err(|_| "sense writer thread failed".to_string())?
    } else {
        (Vec::new(), 0, 0)
    };
    let tags: Vec<String> = {
        let mut seen = Vec::new();
        for (tag, _) in &opts.paths {
            if !seen.contains(tag) {
                seen.push(tag.clone());
            }
        }
        seen
    };
    let mut report = summary(&done, &tags, skipped, errors);
    report["sent"] = json!(i);
    report["unanswered"] = json!(unanswered);
    report["alpn"] = json!(pool.alpn());
    report["out"] = json!(opts.out.display().to_string());
    println!("{report}");
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn opts(base_url: &str, spacing_ms: u64, duration_s: u64, paths: &[(&str, &str)]) -> SenseOpts {
        SenseOpts {
            base_url: base_url.into(),
            bearer: None,
            extra_headers: Vec::new(),
            paths: paths.iter().map(|(t, p)| (t.to_string(), p.to_string())).collect(),
            spacing_ms,
            start_unix_ms: None,
            duration_s,
            conns: None,
            max_in_flight: 8,
            bodies: false,
            out: PathBuf::from("/dev/null"),
            roots: Roots::Native,
        }
    }

    #[test]
    fn path_argument_is_tag_and_path() {
        assert_eq!(
            parse_sense_path("core=/core/api/order").unwrap(),
            ("core".to_string(), "/core/api/order".to_string())
        );
        assert_eq!(
            parse_sense_path("time=/easy/api/account/server-time/{client_ms}?a=b").unwrap().1,
            "/easy/api/account/server-time/{client_ms}?a=b"
        );
        assert!(parse_sense_path("/core/api/order").is_err());
        assert!(parse_sense_path("=/x").is_err());
        assert!(parse_sense_path("a b=/x").is_err());
        assert!(parse_sense_path("core=core/api/order").is_err());
    }

    #[test]
    fn order_endpoint_is_refused() {
        assert!(parse_sense_path("o=/core/api/v2/order").is_err());
        assert!(parse_sense_path("o=/core/api/v2/order?x=1").is_err());
        assert!(parse_sense_path("o=/core/api/v2/order/1").is_err());
        let o = opts("http://127.0.0.1:1", 100, 1, &[("ok", "/core/api/order"), ("o", "/core/api/v2/order")]);
        assert!(validate_sense(&o).is_err());
    }

    #[test]
    fn real_host_has_a_rate_and_a_time_limit() {
        let real = "https://api-mts.orbis.easytrader.ir";
        let p = [("time", "/x")];
        assert!(validate_sense(&opts(real, 20, 180, &p)).is_ok());
        assert!(validate_sense(&opts(real, 19, 10, &p)).is_err());
        assert!(validate_sense(&opts(real, 100, 181, &p)).is_err());
        assert!(validate_sense(&opts("http://127.0.0.1:8080", 1, 600, &p)).is_ok());
        assert!(validate_sense(&opts(real, 0, 10, &p)).is_err());
        assert!(validate_sense(&opts(real, 100, 10, &[])).is_err());
    }

    #[test]
    fn row_carries_the_server_time_when_the_body_has_one() {
        let row = sense_row("time", 1_794_374_099_250_123, 31, 8.73149, 200, br#"{"serverTimestamp":1794374099254,"diff":4}"#);
        assert_eq!(row["t_us"], 1_794_374_099_250_123_i64);
        assert_eq!(row["ms"], 8.731);
        assert_eq!(row["server_ms"], 1_794_374_099_254_i64);
        assert_eq!(row["flush_us"], 31);
        let row = sense_row("core", 1, 2, 3.0, 401, b"not json");
        assert!(row.get("server_ms").is_none());
        assert_eq!(row["status"], 401);
        assert_eq!(row["bytes"], 8);
    }

    #[test]
    fn summary_counts_per_tag() {
        let rows = vec![
            ("time".to_string(), 8.0, 200),
            ("time".to_string(), 10.0, 200),
            ("core".to_string(), 30.0, 401),
        ];
        let s = summary(&rows, &["time".to_string(), "core".to_string(), "none".to_string()], 2, 1);
        assert_eq!(s["tags"]["time"]["n"], 2);
        assert_eq!(s["tags"]["time"]["min"], 8.0);
        assert_eq!(s["tags"]["time"]["max"], 10.0);
        assert_eq!(s["tags"]["core"]["status"]["401"], 1);
        assert_eq!(s["tags"]["none"]["n"], 0);
        assert_eq!(s["tags"]["none"]["min"], 0.0);
        assert_eq!(s["skipped"], 2);
        assert_eq!(s["errors"], 1);
    }
}

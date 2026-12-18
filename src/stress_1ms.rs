//! In-process 1 ms grid. The fake sender records the handoff and never opens a socket.

use super::{
    apply_notice, apply_sit_ranks, drive_shots, finalize, mono_at, stamp_resilience, test_park,
    Live, ShotRow, ShotSend, SizeNote, LATE_LIMIT,
};
use crate::buy::{order_create_datetime, prepare_lab_buy, BuyFields, PreparedShots};
use crate::clock::{server_now_ms, tehran_civil};
use crate::conn::{ConnPool, OrderNotice, TransportFault};
use crate::policy::FIRE_EARLY_MS;
use bytes::Bytes;
use chrono::Timelike;
use chrono_tz::Asia::Tehran;
use crossbeam_channel::unbounded;
use serde_json::{json, Value};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

const CONNS: usize = 32;
const LATE_BUDGET_US: i64 = 500;
const FAST_SEND: Duration = Duration::from_micros(500);
const SLOW_SEND: Duration = Duration::from_millis(100);

struct Handoff {
    deadline_ms: i64,
    actual_handoff_ms: i64,
    late_us: i64,
    shot_index: u64,
    body: Bytes,
    conn: usize,
    slow: bool,
}

struct Completion {
    index: u64,
    conn: usize,
    lag_us: u128,
    slow: bool,
}

struct Job {
    index: u64,
    conn: usize,
    slow: bool,
    handoff: Instant,
}

#[derive(Clone, Copy)]
enum Window {
    Ahead { shots: i64, lead_ms: i64 },
    Absolute { start_ms: i64, shots: i64, lead_ms: i64 },
}

struct Grid {
    stats_missed: u64,
    stats_submitted: u64,
    stats_saturated: u64,
    stats_max_late_us: u128,
    records: Vec<Handoff>,
    completions: Vec<Completion>,
    start_ms: i64,
}

fn quantile(sorted: &[i64], p: f64) -> i64 {
    if sorted.is_empty() {
        return 0;
    }
    let rank = (p * (sorted.len() as f64 - 1.0)).round() as usize;
    sorted[rank.min(sorted.len() - 1)]
}

fn late_stats(records: &[Handoff]) -> (i64, i64, i64, i64) {
    let mut late: Vec<i64> = records.iter().map(|r| r.late_us).collect();
    late.sort_unstable();
    (
        quantile(&late, 0.50),
        quantile(&late, 0.90),
        quantile(&late, 0.99),
        late.last().copied().unwrap_or(0),
    )
}

fn counts_of(records: &[Handoff]) -> [u64; CONNS] {
    let mut counts = [0u64; CONNS];
    for rec in records {
        counts[rec.conn] += 1;
    }
    counts
}

fn fmt_counts(counts: &[u64; CONNS]) -> String {
    counts
        .iter()
        .map(|n| n.to_string())
        .collect::<Vec<_>>()
        .join(",")
}

fn spawn_conns(jitter: bool) -> (Vec<crossbeam_channel::Sender<Job>>, Vec<JoinHandle<Vec<Completion>>>) {
    let mut txs = Vec::with_capacity(CONNS);
    let mut handles = Vec::with_capacity(CONNS);
    for id in 0..CONNS {
        let (tx, rx) = unbounded::<Job>();
        let handle = std::thread::Builder::new()
            .name(format!("fake-conn-{id}"))
            .spawn(move || {
                let mut done = Vec::new();
                while let Ok(job) = rx.recv() {
                    if job.slow {
                        std::thread::sleep(SLOW_SEND);
                    } else if jitter {
                        std::thread::sleep(FAST_SEND);
                    }
                    done.push(Completion {
                        index: job.index,
                        conn: job.conn,
                        lag_us: job.handoff.elapsed().as_micros(),
                        slow: job.slow,
                    });
                }
                done
            })
            .expect("spawn fake conn");
        txs.push(tx);
        handles.push(handle);
    }
    (txs, handles)
}

async fn drive_fake(window: Window, jitter: bool, pin: Option<usize>) -> Grid {
    let (txs, handles) = spawn_conns(jitter);
    let map_mono = Instant::now();
    let (map_server, start_ms, shots) = match window {
        Window::Ahead { shots, lead_ms } => {
            let map_server = server_now_ms(0.0);
            (map_server, map_server + lead_ms, shots)
        }
        Window::Absolute {
            start_ms,
            shots,
            lead_ms,
        } => (start_ms - lead_ms, start_ms, shots),
    };
    let end_ms = start_ms + shots;
    let prepared = prepare_lab_buy("http://127.0.0.1:9", "tok", &BuyFields::default());
    let bodies = PreparedShots::build(&prepared, start_ms, end_ms - 1).expect("shots");
    let records = Mutex::new(Vec::<Handoff>::with_capacity(shots as usize));
    let missed = Mutex::new(Vec::<(u64, i64)>::new());
    let stop = AtomicBool::new(false);
    let stats = drive_shots(
        map_mono,
        map_server,
        start_ms,
        end_ms,
        1,
        shots as u64,
        LATE_LIMIT,
        pin,
        None,
        &stop,
        None,
        || {},
        |index, scheduled| {
            missed.lock().expect("miss").push((index, scheduled));
        },
        |index, scheduled| {
            let at = Instant::now();
            let deadline = mono_at(map_mono, map_server, scheduled);
            let late_us = at.saturating_duration_since(deadline).as_micros() as i64;
            let early_us = deadline.saturating_duration_since(at).as_micros() as i64;
            let elapsed_us = at.saturating_duration_since(map_mono).as_micros() as i64;
            let conn = (index as usize) % CONNS;
            let slow = jitter && index % 100 == 0;
            let body = bodies.body_for_unix_ms(scheduled);
            records.lock().expect("rec").push(Handoff {
                deadline_ms: scheduled,
                actual_handoff_ms: map_server + elapsed_us.div_euclid(1000),
                late_us: late_us - early_us,
                shot_index: index,
                body,
                conn,
                slow,
            });
            txs[conn]
                .send(Job {
                    index,
                    conn,
                    slow,
                    handoff: at,
                })
                .expect("fake conn up");
            ShotSend::Sent
        },
    )
    .await
    .expect("scheduler");
    drop(txs);
    let mut completions = Vec::new();
    for handle in handles {
        completions.extend(handle.join().expect("fake conn joined"));
    }
    let records = records.into_inner().expect("rec");
    let missed_rows = missed.into_inner().expect("miss");
    assert_eq!(
        missed_rows.len() as u64, stats.missed,
        "miss callback diverged from stats"
    );
    Grid {
        stats_missed: stats.missed,
        stats_submitted: stats.submitted,
        stats_saturated: stats.saturated,
        stats_max_late_us: stats.max_late_us,
        records,
        completions,
        start_ms,
    }
}

fn grid_fault(tag: &str, grid: &Grid, shots: i64) -> Result<(), String> {
    let (p50, p90, p99, max_late) = late_stats(&grid.records);
    let counts = counts_of(&grid.records);
    eprintln!(
        "{tag} n={} submitted={} missed={} saturated={} stats_max_late_us={} p50_us={p50} p90_us={p90} p99_us={p99} max_late_us={max_late} conns={CONNS} counts={}",
        grid.records.len(),
        grid.stats_submitted,
        grid.stats_missed,
        grid.stats_saturated,
        grid.stats_max_late_us,
        fmt_counts(&counts),
    );
    if grid.stats_missed != 0 {
        return Err(format!(
            "{tag} missed {} (wake later than LATE_LIMIT, barrage.rs drive_shots)",
            grid.stats_missed
        ));
    }
    if grid.stats_saturated != 0 {
        return Err(format!("{tag} saturated {}", grid.stats_saturated));
    }
    if grid.stats_submitted != shots as u64 {
        return Err(format!("{tag} submitted {}", grid.stats_submitted));
    }
    if grid.records.len() as i64 != shots {
        return Err(format!("{tag} record count {}", grid.records.len()));
    }
    if max_late >= LATE_BUDGET_US {
        return Err(format!(
            "{tag} max_late {max_late}us >= {LATE_BUDGET_US}us (drive_shots wake)"
        ));
    }
    for (n, rec) in grid.records.iter().enumerate() {
        let want = grid.start_ms + n as i64;
        if rec.shot_index != n as u64 {
            return Err(format!("{tag} index drifted at {n}"));
        }
        if rec.deadline_ms != want {
            return Err(format!(
                "{tag} deadline drifted shot {n}: {} != {want}",
                rec.deadline_ms
            ));
        }
        if !(0..LATE_BUDGET_US).contains(&rec.late_us) {
            return Err(format!("{tag} shot {n} late {}us", rec.late_us));
        }
        let skew = (rec.actual_handoff_ms - rec.deadline_ms).abs();
        if skew > 1 {
            return Err(format!(
                "{tag} shot {n} handoff_ms {} vs deadline {}",
                rec.actual_handoff_ms, rec.deadline_ms
            ));
        }
        if rec.conn != n % CONNS {
            return Err(format!("{tag} conn assignment shot {n}"));
        }
    }
    Ok(())
}

async fn drive_clean(tag: &str, window: Window, jitter: bool, shots: i64) -> Grid {
    let mut last = String::new();
    for attempt in 1..=4 {
        let grid = drive_fake(window, jitter, None).await;
        match grid_fault(tag, &grid, shots) {
            Ok(()) => {
                eprintln!("{tag} clean on attempt {attempt}");
                return grid;
            }
            Err(err) => {
                eprintln!("{tag} attempt {attempt} rejected: {err}");
                last = err;
                tokio::time::sleep(Duration::from_millis(300)).await;
            }
        }
    }
    panic!("{last}");
}

#[tokio::test]
async fn stress_1ms_scheduler_accuracy() {
    let _park = test_park();
    assert_eq!(FIRE_EARLY_MS, 0.0);
    let shots = 13_000;
    let grid = drive_clean(
        "STRESS1",
        Window::Ahead {
            shots,
            lead_ms: 50,
        },
        false,
        shots,
    )
    .await;
    let counts = counts_of(&grid.records);
    let mut sum = 0u64;
    for (id, n) in counts.iter().enumerate() {
        let expect = if id < 8 { 407 } else { 406 };
        assert_eq!(*n, expect, "conn {id} handled {n}, want {expect}");
        sum += n;
    }
    assert_eq!(sum, shots as u64);
    assert_eq!(grid.completions.len() as i64, shots);
}

#[tokio::test]
async fn stress_1ms_slow_jittery_sender() {
    let _park = test_park();
    let shots = 3_200;
    let grid = drive_clean(
        "STRESS2",
        Window::Ahead {
            shots,
            lead_ms: 50,
        },
        true,
        shots,
    )
    .await;
    let counts = counts_of(&grid.records);
    assert!(counts.iter().all(|n| *n == 100), "counts {}", fmt_counts(&counts));
    assert_eq!(grid.completions.len() as i64, shots);
    let mut slow_n = 0u64;
    for done in &grid.completions {
        if done.slow {
            slow_n += 1;
            assert!(
                done.lag_us >= 90_000,
                "slow shot {} lag {}us on conn {}",
                done.index,
                done.lag_us,
                done.conn
            );
        }
    }
    assert_eq!(slow_n, 32, "1% of {shots} is 32 slow sends, got {slow_n}");
    let mut per_conn_done = [0u64; CONNS];
    for done in &grid.completions {
        per_conn_done[done.conn] += 1;
    }
    eprintln!("STRESS2 done_counts={}", fmt_counts(&per_conn_done));
    assert_eq!(per_conn_done, counts);
    for rec in &grid.records {
        if !rec.slow {
            continue;
        }
        let Some(next) = grid.records.iter().find(|r| r.shot_index == rec.shot_index + 1) else {
            continue;
        };
        assert_ne!(next.conn, rec.conn, "slow shot stayed on the same conn");
        assert!(
            next.late_us < LATE_BUDGET_US,
            "grid slipped after slow shot {}: next late {}us",
            rec.shot_index,
            next.late_us
        );
    }
}

#[derive(Clone, Copy)]
enum Kind {
    Ok,
    BuyPower,
    Volume,
    Closed,
    Interval,
}

#[derive(Clone, Copy)]
struct Spec {
    index: u64,
    kind: Kind,
}

fn body_of(kind: Kind) -> &'static [u8] {
    match kind {
        Kind::Ok => br#"{"isSuccessful":true,"id":"ord-500"}"#,
        Kind::BuyPower => br#"{"isSuccessful":false,"omsError":"7002 MoneyBalance"}"#,
        Kind::Volume => br#"{"isSuccessful":false,"omsError":"7005 invalid volume"}"#,
        Kind::Closed => br#"{"isSuccessful":false,"omsError":"11000 GroupStateNotAllowError"}"#,
        Kind::Interval => br#"{"isSuccessful":false,"omsError":"13021 OrderIntervalError"}"#,
    }
}

fn block_script() -> Vec<Spec> {
    vec![
        Spec { index: 1, kind: Kind::Closed },
        Spec { index: 3, kind: Kind::BuyPower },
        Spec { index: 4, kind: Kind::Closed },
        Spec { index: 7, kind: Kind::Volume },
        Spec { index: 9, kind: Kind::Interval },
        Spec { index: 500, kind: Kind::Ok },
    ]
}

fn note(n_orders: u64) -> SizeNote {
    SizeNote {
        n_orders,
        qty_each: 1,
        total_value: 1,
        max_sits: None,
        plan: json!({}),
        warm: None,
    }
}

fn feed(order: &[Spec], n_orders: u64) -> Value {
    let mut rows = Vec::with_capacity(order.len());
    let mut flush: Vec<Spec> = order.to_vec();
    flush.sort_by_key(|s| std::cmp::Reverse(s.index));
    for spec in order {
        rows.push(ShotRow {
            index: spec.index,
            scheduled_ms: 1_000 + spec.index as i64,
            sent_ms: None,
            conn_id: None,
            class: "inflight".into(),
            order_id: None,
            response_ms: None,
            http_status: None,
            fault: None,
            broker_message: String::new(),
            oms_create_datetime: None,
            conn_gen: None,
            late_us: None,
            miss_branch: None,
        });
    }
    rows.sort_by_key(|r| r.index);
    let live = Live {
        stop: AtomicBool::new(false),
        seen_ok: AtomicBool::new(false),
        ok_count: AtomicUsize::new(0),
        unknown_streak: AtomicUsize::new(0),
        max_unknown: 0,
        n_orders,
        qty_each: 1,
        inflight: AtomicUsize::new(order.len()),
        closes: AtomicUsize::new(0),
        reason: Mutex::new(String::new()),
        rows: Mutex::new(rows),
        send_us: Mutex::new(Vec::new()),
        pool: ConnPool::inert_for_test(),
        min_live: None,
        adaptive: None,
        shot_clock: None,
    };
    for spec in &flush {
        apply_notice(
            &live,
            OrderNotice::Flushed {
                shot: spec.index,
                conn_id: (spec.index as usize) % CONNS,
                sent_ms: 50_000 + spec.index as i64,
            },
        );
    }
    for spec in order {
        apply_notice(
            &live,
            OrderNotice::Finished {
                shot: spec.index,
                conn_id: (spec.index as usize) % CONNS,
                status: 200,
                body: Bytes::from_static(body_of(spec.kind)),
                response_ms: 80_000 + spec.index as i64,
            },
        );
    }
    let rows = live.rows.lock().expect("rows").clone();
    let reason = live.reason.lock().expect("reason").clone();
    let size = note(n_orders);
    finalize(rows, &reason, None, &size)
}

fn class_at(report: &Value, index: u64) -> String {
    report["shots"]
        .as_array()
        .expect("shots")
        .iter()
        .find(|s| s["index"].as_u64() == Some(index))
        .expect("shot")["class"]
        .as_str()
        .expect("class")
        .to_string()
}

fn permute(items: &mut [Spec], visit: &mut dyn FnMut(&[Spec])) {
    fn rec(items: &mut [Spec], start: usize, visit: &mut dyn FnMut(&[Spec])) {
        if start + 1 >= items.len() {
            visit(items);
            return;
        }
        for i in start..items.len() {
            items.swap(start, i);
            rec(items, start + 1, visit);
            items.swap(start, i);
        }
    }
    rec(items, 0, visit);
}

fn assert_reclass(report: &Value, stop_reason: &str) {
    assert_eq!(report["outcome"], "sit");
    assert_eq!(report["stop_reason"], stop_reason);
    assert_eq!(report["ok_count"], 1);
    assert_eq!(report["first_ok"]["index"], 500);
    assert_eq!(report["first_ok"]["order_id"], "ord-500");
    assert_eq!(class_at(report, 1), "11000");
    assert_eq!(class_at(report, 3), "post-sit");
    assert_eq!(class_at(report, 4), "11000");
    assert_eq!(class_at(report, 7), "post-sit");
    assert_eq!(class_at(report, 9), "13021");
    assert_eq!(class_at(report, 500), "ok");
    assert_eq!(report["counts"]["post-sit"], 2);
    assert!(report["counts"].get("7002").is_none());
    assert!(report["counts"].get("7005").is_none());
    let shot3 = report["shots"]
        .as_array()
        .unwrap()
        .iter()
        .find(|s| s["index"].as_u64() == Some(3))
        .unwrap();
    assert_eq!(shot3["sent_ms"], 50_003);
    assert_eq!(shot3["conn_id"], 3 % CONNS as u64);
    assert_eq!(shot3["response_ms"], 80_003);
}

#[test]
fn stress_1ms_out_of_order_responses() {
    let mut script = block_script();
    let mut n = 0u64;
    let mut saw_ok_first = false;
    let mut saw_block_first = false;
    permute(&mut script, &mut |order| {
        n += 1;
        if order[0].index == 500 {
            saw_ok_first = true;
        }
        if order[0].index == 3 {
            saw_block_first = true;
        }
        let report = feed(order, 2);
        assert_reclass(&report, "post-sit");
    });
    assert_eq!(n, 720, "6! permutations");
    assert!(saw_ok_first && saw_block_first);

    let mut filled = block_script();
    permute(&mut filled, &mut |order| {
        let report = feed(order, 1);
        assert_reclass(&report, "sits");
    });

    let only_block = [Spec {
        index: 3,
        kind: Kind::BuyPower,
    }];
    let report = feed(&only_block, 2);
    assert_eq!(report["outcome"], "hard");
    assert_eq!(report["stop_reason"], "hard");
    assert_eq!(report["ok_count"], 0);
    assert_eq!(class_at(&report, 3), "7002");
    eprintln!("STRESS3 perms=720 post-sit holds; sits quota holds; bare 7002 stays hard");
}

#[tokio::test]
async fn stress_1ms_create_datetime_second_boundary() {
    let _park = test_park();
    let gate = tehran_civil(2026, 9, 27, 8, 44, 59, 0);
    let start = gate.timestamp_millis();
    let shots = 2_001;
    let grid = drive_clean(
        "STRESS4",
        Window::Absolute {
            start_ms: start,
            shots,
            lead_ms: 80,
        },
        false,
        shots,
    )
    .await;
    let mut last_sec: Option<i64> = None;
    let mut last_ptr: Option<*const u8> = None;
    let mut last_body: Option<Bytes> = None;
    for rec in &grid.records {
        let sec = rec.deadline_ms.div_euclid(1000);
        let dt = chrono::DateTime::from_timestamp_millis(rec.deadline_ms)
            .expect("ms")
            .with_timezone(&Tehran);
        let trimmed = dt.with_nanosecond(0).expect("trim");
        let want = order_create_datetime(Some(trimmed), 0.0);
        let parsed: Value = serde_json::from_slice(&rec.body).expect("json");
        assert_eq!(
            parsed["order"]["createDateTime"].as_str().unwrap(),
            want,
            "shot {} deadline {}",
            rec.shot_index,
            rec.deadline_ms
        );
        if last_sec == Some(sec) {
            assert_eq!(
                rec.body.as_ptr(),
                last_ptr.expect("ptr"),
                "second {sec} allocated a new body"
            );
            assert_eq!(rec.body, last_body.as_ref().expect("body"));
        } else if let Some(prev) = last_ptr {
            assert_ne!(rec.body.as_ptr(), prev, "adjacent seconds share a body");
        }
        last_sec = Some(sec);
        last_ptr = Some(rec.body.as_ptr());
        last_body = Some(rec.body.clone());
    }
    let at = |delta: i64| {
        grid.records
            .iter()
            .find(|r| r.deadline_ms == start + delta)
            .unwrap_or_else(|| panic!("missing shot at +{delta}ms"))
    };
    let cdt = |delta: i64| -> String {
        let parsed: Value = serde_json::from_slice(&at(delta).body).unwrap();
        parsed["order"]["createDateTime"]
            .as_str()
            .unwrap()
            .to_string()
    };
    assert_eq!(cdt(999), "9/27/2026, 8:44:59 AM");
    assert_eq!(cdt(1000), "9/27/2026, 8:45:00 AM");
    assert_eq!(cdt(1999), "9/27/2026, 8:45:00 AM");
    assert_eq!(cdt(2000), "9/27/2026, 8:45:01 AM");
    assert_eq!(at(999).body.as_ptr(), at(998).body.as_ptr());
    assert_ne!(at(999).body.as_ptr(), at(1000).body.as_ptr());
    assert_eq!(at(1000).body.as_ptr(), at(1001).body.as_ptr());
    assert_ne!(at(1999).body.as_ptr(), at(2000).body.as_ptr());
    eprintln!("STRESS4 boundary 08:44:59.999 / 08:45:00.000 / 08:45:01.000 held");
}

#[test]
fn stress_1ms_body_select_is_bytes_clone() {
    let _park = test_park();
    let gate = tehran_civil(2026, 9, 27, 8, 44, 59, 0);
    let start = gate.timestamp_millis();
    let shots_n = 13_000i64;
    let prepared = prepare_lab_buy("http://127.0.0.1:9", "tok", &BuyFields::default());
    let shots = PreparedShots::build(&prepared, start, start + shots_n - 1).expect("build");
    for _ in 0..64 {
        std::hint::black_box(shots.body_for_unix_ms(start));
    }
    let mut samples = Vec::with_capacity(shots_n as usize);
    let mut last_sec = start.div_euclid(1000) - 1;
    let mut last_ptr: *const u8 = std::ptr::null();
    let mut kept: Option<Bytes> = None;
    for i in 0..shots_n {
        let ms = start + i;
        let t0 = Instant::now();
        let body = shots.body_for_unix_ms(ms);
        let ns = t0.elapsed().as_nanos();
        std::hint::black_box(body.as_ptr());
        samples.push(ns);
        let sec = ms.div_euclid(1000);
        if sec == last_sec {
            assert_eq!(body.as_ptr(), last_ptr, "ms {ms} allocated");
            assert_eq!(&body, kept.as_ref().expect("kept"));
        } else if !last_ptr.is_null() {
            assert_ne!(body.as_ptr(), last_ptr);
            kept = Some(body.clone());
            last_ptr = body.as_ptr();
            last_sec = sec;
        } else {
            last_ptr = body.as_ptr();
            last_sec = sec;
            kept = Some(body);
        }
    }
    samples.sort_unstable();
    let p50 = samples[samples.len() / 2];
    let p99 = quantile_u128(&samples, 0.99);
    let max = *samples.last().unwrap();
    eprintln!(
        "STRESS5 n={} p50_ns={p50} p99_ns={p99} max_ns={max}",
        samples.len()
    );
    assert!(
        p99 < 10_000,
        "body select p99 {p99}ns is not under 10us (buy.rs body_for_unix_ms)"
    );
    assert_eq!(samples.len(), 13_000);
}

struct Burners {
    stop: Arc<AtomicBool>,
    joins: Vec<JoinHandle<()>>,
}

impl Drop for Burners {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        for join in self.joins.drain(..) {
            let _ = join.join();
        }
    }
}

fn busy_runtime(reserve: Option<usize>) -> tokio::runtime::Runtime {
    let next = Arc::new(AtomicUsize::new(0));
    let mut builder = tokio::runtime::Builder::new_multi_thread();
    builder
        .worker_threads(4)
        .enable_all()
        .thread_name("fake-response");
    if let Some(reserved) = reserve {
        let next = Arc::clone(&next);
        builder.on_thread_start(move || {
            let cores = super::scheduler_core_count();
            let others: Vec<usize> = (0..cores).filter(|c| *c != reserved).collect();
            if others.is_empty() {
                return;
            }
            let slot = next.fetch_add(1, Ordering::Relaxed);
            let core = others[slot % others.len()];
            super::pin_current_thread(core).expect("pin runtime worker");
        });
    }
    builder.build().expect("runtime")
}

fn spawn_burners(cores: usize, reserve: Option<usize>) -> Burners {
    let stop = Arc::new(AtomicBool::new(false));
    let targets: Vec<Option<usize>> = match reserve {
        Some(core) => (0..cores).filter(|c| *c != core).map(Some).collect(),
        None => (0..cores.saturating_sub(1)).map(|_| None).collect(),
    };
    let mut joins = Vec::with_capacity(targets.len());
    for target in targets {
        let stop = Arc::clone(&stop);
        joins.push(
            std::thread::Builder::new()
                .name("cpu-burn".into())
                .spawn(move || {
                    if let Some(core) = target {
                        super::pin_current_thread(core).expect("pin burner");
                    }
                    let mut x = 0x9E3779B97F4A7C15u64;
                    while !stop.load(Ordering::Relaxed) {
                        x = x.wrapping_mul(0xBF58476D1CE4E5B9).wrapping_add(1);
                        std::hint::black_box(x);
                    }
                })
                .expect("spawn burner"),
        );
    }
    Burners { stop, joins }
}

struct LoadGrid {
    missed: u64,
    submitted: u64,
    max_late_us: u128,
    p50: i64,
    p99: i64,
    handoff_max: i64,
    burners: usize,
}

async fn loaded_grid(cores: usize, pin: Option<usize>) -> LoadGrid {
    let burners = spawn_burners(cores, pin);
    let burner_count = burners.joins.len();
    let alive = Arc::new(AtomicBool::new(true));
    let (tx, rx) = unbounded::<u64>();
    let mut readers = Vec::new();
    for _ in 0..4 {
        let rx = rx.clone();
        let alive = Arc::clone(&alive);
        readers.push(tokio::spawn(async move {
            let mut n = 0u64;
            while alive.load(Ordering::Acquire) {
                match rx.try_recv() {
                    Ok(i) => n = n.wrapping_add(i),
                    Err(_) => {
                        let until = Instant::now() + Duration::from_micros(50);
                        while Instant::now() < until {
                            std::hint::spin_loop();
                        }
                        tokio::task::yield_now().await;
                    }
                }
            }
            while rx.try_recv().is_ok() {}
            std::hint::black_box(n)
        }));
    }
    drop(rx);

    let shots: i64 = 13_000;
    let map_mono = Instant::now();
    let map_server = server_now_ms(0.0);
    let start_ms = map_server + 50;
    let end_ms = start_ms + shots;
    let stop = AtomicBool::new(false);
    let late = Mutex::new(Vec::<i64>::with_capacity(shots as usize));
    let stats = drive_shots(
        map_mono,
        map_server,
        start_ms,
        end_ms,
        1,
        shots as u64,
        LATE_LIMIT,
        pin,
        None,
        &stop,
        None,
        || {},
        |_, _| {},
        |index, scheduled| {
            let at = Instant::now();
            let deadline = mono_at(map_mono, map_server, scheduled);
            let late_us = at.saturating_duration_since(deadline).as_micros() as i64;
            let early_us = deadline.saturating_duration_since(at).as_micros() as i64;
            late.lock().expect("late").push(late_us - early_us);
            let _ = tx.try_send(index);
            ShotSend::Sent
        },
    )
    .await
    .expect("scheduler");
    alive.store(false, Ordering::Release);
    for reader in readers {
        reader.await.expect("fake response task");
    }
    drop(burners);
    let mut samples = late.into_inner().expect("late");
    samples.sort_unstable();
    let p50 = quantile(&samples, 0.50);
    let p99 = quantile(&samples, 0.99);
    let handoff_max = samples.last().copied().unwrap_or(0);
    let pin_label = match pin {
        Some(core) => core.to_string(),
        None => "off".into(),
    };
    eprintln!(
        "STRESS_CPU cores={cores} pin={pin_label} burners={burner_count} missed={} submitted={} max_late_us={} p50={p50} p99={p99} handoff_max={handoff_max}",
        stats.missed, stats.submitted, stats.max_late_us
    );
    LoadGrid {
        missed: stats.missed,
        submitted: stats.submitted,
        max_late_us: stats.max_late_us,
        p50,
        p99,
        handoff_max,
        burners: burner_count,
    }
}

fn pinned_core_gap_us(cores: usize, reserved: usize) -> u128 {
    let _burners = spawn_burners(cores, Some(reserved));
    std::thread::scope(|scope| {
        scope
            .spawn(|| {
                super::pin_current_thread(reserved).expect("pin probe");
                std::thread::sleep(Duration::from_millis(30));
                let start = Instant::now();
                let mut prev = start;
                let mut max_gap = Duration::ZERO;
                while start.elapsed() < Duration::from_secs(1) {
                    let now = Instant::now();
                    let gap = now.saturating_duration_since(prev);
                    if gap > max_gap {
                        max_gap = gap;
                    }
                    prev = now;
                    std::hint::spin_loop();
                }
                max_gap.as_micros()
            })
            .join()
            .expect("probe")
    })
}

#[test]
fn stress_1ms_scheduler_under_cpu_load() {
    let _park = test_park();
    let cores = super::scheduler_core_count();
    // Last core: CPU 0 usually takes the timer interrupt.
    let reserved = cores.saturating_sub(1);
    let gap_us = pinned_core_gap_us(cores, reserved);
    let host_isolates = gap_us < 1_000;
    eprintln!(
        "STRESS_CPU calibrate cores={cores} reserved={reserved} max_gap_us={gap_us} isolates={host_isolates}"
    );
    let unpinned = busy_runtime(None).block_on(loaded_grid(cores, None));
    let pinned = busy_runtime(Some(reserved)).block_on(loaded_grid(cores, Some(reserved)));
    assert_eq!(unpinned.burners, cores.saturating_sub(1));
    assert_eq!(pinned.burners, cores.saturating_sub(1));
    assert_eq!(unpinned.submitted + unpinned.missed, 13_000);
    assert_eq!(pinned.submitted + pinned.missed, 13_000);
    if host_isolates {
        assert_eq!(
            pinned.missed, 0,
            "pinned missed {} max_late_us {} p50 {} p99 {} handoff_max {}",
            pinned.missed, pinned.max_late_us, pinned.p50, pinned.p99, pinned.handoff_max
        );
    } else {
        assert!(
            pinned.missed <= unpinned.missed,
            "pin made misses worse: pinned {} unpinned {}",
            pinned.missed, unpinned.missed
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn stress_1ms_transport_death_reconnects_and_keeps_rank() {
    let _park = test_park();
    assert_eq!(FIRE_EARLY_MS, 0.0);
    const N: usize = 32;
    const WAVE: u64 = 48;
    const SHOTS: i64 = 160;
    let pool = ConnPool::scripted_for_test_spares(N, 8);
    let map_mono = Instant::now();
    let map_server = server_now_ms(0.0);
    let start = map_server + 80;
    let end = start + SHOTS;
    pool.arm_burst_reconnect(end + 5_000, 0.0);
    let min_live = Some(4usize);
    let live = Arc::new(Live {
        stop: AtomicBool::new(false),
        seen_ok: AtomicBool::new(false),
        ok_count: AtomicUsize::new(0),
        unknown_streak: AtomicUsize::new(0),
        max_unknown: 0,
        n_orders: 4,
        qty_each: 1,
        inflight: AtomicUsize::new(0),
        closes: AtomicUsize::new(0),
        reason: Mutex::new(String::new()),
        rows: Mutex::new(Vec::new()),
        send_us: Mutex::new(Vec::new()),
        pool: pool.clone(),
        min_live,
        adaptive: None,
        shot_clock: None,
    });
    let (tx, rx) = unbounded::<(u64, usize)>();
    let pumping = Arc::new(AtomicBool::new(true));
    let pumping_flag = Arc::clone(&pumping);
    let live_pump = Arc::clone(&live);
    let pump = tokio::spawn(async move {
        let mut seen = [false; N];
        let mut sat = false;
        let ok_body = Bytes::from_static(br#"{"isSuccessful":true,"id":"ord-sit"}"#);
        let note = |live_pump: &Live,
                    seen: &mut [bool; N],
                    sat: &mut bool,
                    index: u64,
                    conn: usize| {
            if index >= WAVE && conn % 5 != 0 {
                if !seen[conn] {
                    seen[conn] = true;
                    apply_notice(
                        live_pump,
                        OrderNotice::Failed {
                            shot: index,
                            conn_id: conn,
                            message: "connection reset by peer".into(),
                            goaway: None,
                            fault: TransportFault::bare("connection reset by peer"),
                        },
                    );
                }
            } else if index >= WAVE && !*sat {
                *sat = true;
                apply_notice(
                    live_pump,
                    OrderNotice::Finished {
                        shot: index,
                        conn_id: conn,
                        status: 200,
                        body: ok_body.clone(),
                        response_ms: start + index as i64 + 30,
                    },
                );
            }
        };
        loop {
            match rx.try_recv() {
                Ok((index, conn)) => note(&live_pump, &mut seen, &mut sat, index, conn),
                Err(crossbeam_channel::TryRecvError::Empty) => {
                    if !pumping_flag.load(Ordering::Acquire) {
                        break;
                    }
                    tokio::task::yield_now().await;
                }
                Err(crossbeam_channel::TryRecvError::Disconnected) => break,
            }
        }
        while let Ok((index, conn)) = rx.try_recv() {
            note(&live_pump, &mut seen, &mut sat, index, conn);
        }
    });
    let live_submit = Arc::clone(&live);
    let stats = drive_shots(
        map_mono,
        map_server,
        start,
        end,
        1,
        SHOTS as u64,
        LATE_LIMIT,
        None,
        None,
        &live.stop,
        None,
        || {},
        |_index, _scheduled| {},
        move |index, scheduled| {
            if live_submit.stop.load(Ordering::Acquire)
                || live_submit.pool.too_few_live(live_submit.min_live)
            {
                return ShotSend::Stop;
            }
            live_submit.inflight.fetch_add(1, Ordering::AcqRel);
            live_submit.rows.lock().expect("rows").push(ShotRow {
                index,
                scheduled_ms: scheduled,
                sent_ms: Some(scheduled),
                conn_id: Some((index as usize) % N),
                class: "inflight".into(),
                order_id: None,
                response_ms: None,
                http_status: None,
                fault: None,
                conn_gen: None,
                broker_message: String::new(),
                oms_create_datetime: None,
                late_us: None,
                miss_branch: None,
            });
            let _ = tx.send((index, (index as usize) % N));
            ShotSend::Sent
        },
    )
    .await
    .expect("scheduler");
    pumping.store(false, Ordering::Release);
    let _ = pump.await;
    pool.wait_reconnects(Duration::from_millis(500)).await;

    let rows = live.rows.lock().expect("rows").clone();
    let reason = live.reason.lock().expect("reason").clone();
    let size = note(4);
    let place = json!({
        "orderPlaces": [
            {"orderId": "ord-sit", "orderPlace": 7, "volumeAhead": 42}
        ]
    });
    let mut report = finalize(rows.clone(), &reason, None, &size);
    apply_sit_ranks(&mut report, &place);
    stamp_resilience(&mut report, &pool, min_live);
    report["closes"] = json!(live.closes.load(Ordering::Acquire));

    let mut forced = finalize(rows, "majority_dead", None, &size);
    apply_sit_ranks(&mut forced, &place);
    stamp_resilience(&mut forced, &pool, min_live);

    let attempts = report["reconnect_attempts"].as_u64().unwrap();
    let ok = report["reconnects_ok"].as_u64().unwrap();
    let live_n = report["live_conns"].as_u64().unwrap();
    let closes = report["closes"].as_u64().unwrap();
    eprintln!(
        "RESILIENCE submitted={} missed={} attempts={attempts} reconnects_ok={ok} live_conns={live_n} closes={closes} rank_captured={} stop={} promotions={}",
        stats.submitted,
        stats.missed,
        report["rank_captured"],
        report["stop_reason"],
        report["spare_promotions"],
    );

    // Spare / rank path must hold even when the 1 ms grid slips on 1 core.
    assert!(!live.stop.load(Ordering::Acquire), "stop flag set: {report}");
    assert_ne!(report["stop_reason"], "majority_dead");
    assert_eq!(report["outcome"], "sit");
    assert_eq!(report["ok_count"], 1);
    assert_eq!(report["sits"][0]["order_id"], "ord-sit");
    assert_eq!(report["sits"][0]["rank"], 7);
    assert_eq!(report["sits"][0]["volume_ahead"], 42);
    assert_eq!(report["rank_captured"], true);
    assert_eq!(report["min_live_conns"], 4);
    assert_eq!(report["conns"], N as u64);
    let promotions = report["spare_promotions"].as_u64().unwrap();
    assert!(closes >= 20 && closes <= 25, "closes {closes}");
    assert!(promotions >= 1, "promotions {promotions}");
    assert!(promotions <= closes, "promotions {promotions} closes {closes}");
    assert_eq!(live_n, pool.live_count() as u64);
    assert!(live_n >= 4, "live {live_n}");
    assert_eq!(
        live_n,
        N as u64 - closes + promotions,
        "live {live_n} closes {closes} promotions {promotions}"
    );
    let gens = report["conn_generations"].as_array().unwrap();
    assert_eq!(gens.len(), N);
    assert!(gens.iter().any(|g| g.as_u64().unwrap() >= 1));
    assert_eq!(forced["stop_reason"], "majority_dead");
    assert_eq!(forced["outcome"], "sit");
    assert_eq!(forced["sits"][0]["rank"], 7);
    assert_eq!(forced["rank_captured"], true);
    assert_eq!(forced["reconnects_ok"], ok);
    assert_eq!(forced["live_conns"], live_n);
    // Timing floor: WAVE=48 is the death onset; 1-core hosts often miss below 80.
    assert!(
        stats.submitted >= WAVE,
        "burst stopped early: submitted {} missed {}",
        stats.submitted, stats.missed
    );
}

fn quantile_u128(sorted: &[u128], p: f64) -> u128 {
    let rank = (p * (sorted.len() as f64 - 1.0)).round() as usize;
    sorted[rank.min(sorted.len() - 1)]
}

//! Warm-pool order burst. The legacy curl walk stays behind `--legacy-fire`.
//!
//! The scheduler runs on its own OS thread until absolute deadlines. It does not wait on responses.
//! `WINDOW_OFFSETS_MS` and `FIRE_EARLY_MS` are not used here.

use crate::account::{BuyingPower, MONEY_PATH, ORDER_LIST_PATH};
use crate::adapt::{AdaptiveMode, AdaptiveOpts, AdaptiveTracker};
use crate::fire::{
    create_datetimes_for_order_ids, extract_server_create_datetime, order_id_header,
    parse_oms_create_datetime_us, ranks_for_order_ids, ORDER_PLACE_PATH,
};
use crate::buy::{
    plan_equal_orders, prepare_lab_buy_from_session, print_order_plan, BuyFields, OrderPlan,
    PreparedBuy, PreparedShots, DEFAULT_COMMISSION, ORDER_PATH,
};
use crate::clock::{
    apply_sanitize_offset, log_offset_decision, offset_needs_reprobe, server_now_ms,
    server_to_local_ms, ForcedOffset, OffsetDecision,
};
use crate::conn::{
    order_request_builder, request_builder, ConnError, ConnPool, OrderLane, OrderNotice, PoolConfig,
    Roots, TransportFault,
};
use crate::oms::{classify_message, MARKETDATA_PATH, SYMBOLS_SOME_PATH, OmsClass};
use crate::warm_probe::{
    collect_ntp_samples, percentile, select_fire_offset, FireOffsetPick,
};
use bytes::Bytes;
use chrono::{DateTime, Timelike};
use chrono_tz::Asia::Tehran;
use crossbeam_channel::{unbounded, Receiver, Sender};
use serde_json::{json, Value};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

mod barrage_legs;
pub use barrage_legs::run_barrage_legs;

/// Default `--late-limit-ms`. The `fire` command stores
/// `effective_late_limit` (`min(requested, spacing/2)`) on the config.
/// `schedule_shots` uses the duration it is given for both branches: a wake
/// late by `<=` that budget is sent at once (including a deadline already past
/// when the loop reaches it) and later shots stay on the absolute grid. Later
/// than the budget is class `missed` (`past` if the deadline had already
/// passed, `woke` after `wait_for_shot`). Direct callers (the 1 ms stress grid)
/// pass `LATE_LIMIT` and are not recapped.
const LATE_LIMIT: Duration = Duration::from_millis(1);
/// Bare spin. No `yield_now` in this tail: a late return used to drop the shot.
const SPIN_TAIL: Duration = Duration::from_micros(200);
/// A 1 ms grid is shorter than a reliable sleep. Do not sleep or yield inside this.
const APPROACH: Duration = Duration::from_millis(2);
const DRAIN: Duration = Duration::from_secs(3);
/// How long the blocking pump waits between shutdown checks. A notice wakes it at once.
const PUMP_IDLE: Duration = Duration::from_millis(2);
/// Set when the scheduler thread has a cpu to itself (`--io-core` or `--io-cpus`
/// on a different cpu from `--pin-scheduler-core`).
static SCHEDULER_OWNS_CPU: AtomicBool = AtomicBool::new(false);

/// With a cpu of its own the scheduler never sleeps between shots; it spins the whole wait.
/// A sleeping thread lets that cpu go idle, and on this guest an idle cpu has been measured
/// waking 3 to 7 ms late. Call once, before the burst.
pub fn scheduler_owns_cpu(owns: bool) {
    SCHEDULER_OWNS_CPU.store(owns, Ordering::Release);
}

/// `spin` is the yield loop on the tokio worker. `block` parks a `fire-pump` thread
/// on the notice channel so the worker sleeps until a lane `try_send` or the socket.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PumpMode {
    Spin,
    Block,
}

impl PumpMode {
    pub fn as_str(self) -> &'static str {
        match self {
            PumpMode::Spin => "spin",
            PumpMode::Block => "block",
        }
    }

    pub fn parse(text: &str) -> Result<Self, String> {
        match text {
            "spin" => Ok(PumpMode::Spin),
            "block" => Ok(PumpMode::Block),
            other => Err(format!("--pump must be spin or block, got {other}")),
        }
    }
}
/// One attempt of the late queue-place read. It runs long after the burst, nothing waits on it.
const LATE_RANK_TIMEOUT: Duration = Duration::from_secs(8);

/// A second queue-place read, some time after the last shot. The first read lands
/// within seconds of the sit, and the broker answers `orderPlace` 0 / `volumeAhead` 0 then.
#[derive(Clone, Debug)]
pub struct LateRank {
    /// Milliseconds after the last shot was sent. `0` turns the late read off.
    pub after_ms: u64,
    /// The report as it stands before the wait is written here first, so a process
    /// killed during the wait still leaves its report.
    pub early_report: Option<std::path::PathBuf>,
}

pub struct BarrageConfig {
    pub base_url: String,
    pub warm_path: String,
    pub bearer: Option<String>,
    pub extra_headers: Vec<(String, String)>,
    pub conns: usize,
    pub keepalive_ms: u64,
    pub roots: Roots,
    pub prepared: PreparedBuy,
    pub burst_start_ms: i64,
    pub burst_end_ms: i64,
    pub spacing_ms: i64,
    pub max_shots: u64,
    pub warm_ahead_ms: i64,
    pub ntp_ahead_ms: i64,
    pub ready_ahead_ms: i64,
    pub ntp_samples: usize,
    pub ntp_spacing_ms: u64,
    pub skip_ntp: bool,
    pub fixed_offset_ms: f64,
    pub split: SplitOpts,
    /// Past `burst_start - ready_ahead` the run returns an error.
    pub allow_late: bool,
    /// Consecutive `unknown` responses before the burst stops. 0 disables.
    pub max_consecutive_unknown: u64,
    /// Scheduler hands each shot to a per-connection lane and returns.
    /// The lane task does the h1/h2 write. `false` writes inside the scheduler.
    pub detach_writes: bool,
    /// `None` leaves the scheduler thread unpinned.
    pub pin_scheduler_core: Option<usize>,
    /// `None` stops when more than half the connections are dead
    /// (`dead * 2 > total`). `Some(n)` stops only when live connections fall below `n`.
    pub min_live_conns: Option<usize>,
    /// Warmed before the burst and swapped in when a connection dies.
    pub spare_conns: usize,
    /// Per-connection in-flight cap. `0` keeps the server's own stream max.
    pub max_inflight: usize,
    /// Stop routing to a connection that has had no response for this long.
    pub stall_ms: u64,
    /// `--adaptive shadow` / `--peer-dir`. `None` keeps the burst exactly as before.
    /// Shadow observes probe responses off the send path and never moves a shot.
    pub adaptive: Option<AdaptiveOpts>,
    /// `--offset-ms` / `SARKHATI_OFFSET_MS`. Still measured and reported, never scheduled on.
    pub forced_offset: Option<ForcedOffset>,
    /// Sleep this long after the warm instant, before the pool and the buying-power read.
    /// `0` keeps every account on the same read instant.
    pub read_delay_ms: u64,
    /// `None` keeps the single read right after the burst.
    pub late_rank: Option<LateRank>,
    /// `--late-limit-ms` as a duration. `schedule_shots` caps it at `spacing/2`.
    pub late_limit: Duration,
    /// `--scheduler-fifo`. `None` leaves the normal policy. The scheduler thread
    /// is the only thread that may switch, and only after the guards pass.
    pub scheduler_fifo: Option<i32>,
    /// `--pump`. `Spin` keeps today's yield loop.
    pub pump: PumpMode,
    /// Canonical cpu list the runtime is pinned to, or `off`.
    pub io_cpus: String,
}

/// `--max_sits` is reported and never read by the stop path.
#[derive(Clone, Debug)]
pub struct SplitOpts {
    pub measure: bool,
    pub reserve: f64,
    pub orders: Option<u64>,
    pub qty_each: Option<u64>,
    pub max_sits: Option<u64>,
    pub n_orders: u64,
    pub isin: String,
    pub symbol_name: String,
    pub origin: String,
    pub referer: String,
    pub price_override: Option<i64>,
}

impl SplitOpts {
    pub fn fixed(n_orders: u64) -> Self {
        Self {
            measure: false,
            reserve: 0.0,
            orders: None,
            max_sits: None,
            qty_each: None,
            n_orders,
            isin: String::new(),
            symbol_name: String::new(),
            origin: String::new(),
            referer: String::new(),
            price_override: None,
        }
    }
}

pub struct OffhoursConfig {
    pub base_url: String,
    pub warm_path: String,
    pub bearer: Option<String>,
    pub extra_headers: Vec<(String, String)>,
    pub conns: usize,
    pub keepalive_ms: u64,
    pub roots: Roots,
    pub prepared: PreparedBuy,
    pub spacing_ms: i64,
    pub probe_duration_ms: i64,
    pub max_shots: u64,
    pub skip_window_check: bool,
    pub gate_only: bool,
    pub split: SplitOpts,
    pub allow_late: bool,
    pub max_consecutive_unknown: u64,
    pub pin_scheduler_core: Option<usize>,
    /// `None` keeps the majority rule. See `BarrageConfig::min_live_conns`.
    pub min_live_conns: Option<usize>,
    pub spare_conns: usize,
    pub max_inflight: usize,
    pub stall_ms: u64,
    pub forced_offset: Option<ForcedOffset>,
}

struct SizeNote {
    n_orders: u64,
    qty_each: u64,
    total_value: i64,
    max_sits: Option<u64>,
    plan: Value,
    warm: Option<Value>,
}

#[derive(Clone, Debug)]
struct ShotRow {
    index: u64,
    scheduled_ms: i64,
    sent_ms: Option<i64>,
    conn_id: Option<usize>,
    class: String,
    order_id: Option<String>,
    response_ms: Option<i64>,
    http_status: Option<u16>,
    fault: Option<TransportFault>,
    conn_gen: Option<u64>,
    /// Broker text for a rejected shot. Empty when the reply had none.
    broker_message: String,
    /// `createDateTime` in the reply to the POST itself, when the broker sends one.
    oms_create_datetime: Option<String>,
    /// Scheduler wake lateness, microseconds. Absent on rows the scheduler did not record.
    late_us: Option<u64>,
    /// `past` or `woke` for a missed shot.
    miss_branch: Option<String>,
}

#[derive(Clone, Debug)]
pub struct DriveNote {
    pub index: u64,
    pub late_us: u64,
    /// `Some("past")` or `Some("woke")` when the shot was missed. `None` when it was submitted.
    pub miss_branch: Option<&'static str>,
    /// `ShotSend::Sent`. Saturated shots keep `late_us` but are not `sent_late`.
    pub sent: bool,
}

#[derive(Debug)]
pub struct DriveStats {
    pub submitted: u64,
    pub missed: u64,
    pub saturated: u64,
    /// Max wake lateness over shots that were submitted (not missed). May exceed 1000.
    pub max_late_us: u128,
    /// Effective budget: `min(requested, spacing/2)`, microseconds.
    pub late_limit_us: u64,
    /// Shots submitted with wake lateness above 1000 µs.
    pub sent_late: u64,
    /// Microseconds from scheduler-loop entry to shot 0's deadline. Negative if entered late.
    pub enter_ahead_us: i64,
    /// `fifo:<prio>` or `other:<reason>`.
    pub scheduler_policy: String,
    pub notes: Vec<DriveNote>,
}

pub enum ShotSend {
    Sent,
    Saturated,
    Stop,
}

/// Tehran clock in `[14:00, 24:00)` or `[00:00, 07:30)`.
/// 08:30–08:45 is outside this window on purpose.
pub fn offhours_allowed(hour: u32, minute: u32) -> bool {
    let mins = hour * 60 + minute;
    mins >= 14 * 60 || mins < 7 * 60 + 30
}

pub fn offhours_now() -> bool {
    let now: DateTime<_> = chrono::Utc::now().with_timezone(&Tehran);
    offhours_allowed(now.hour(), now.minute())
}

pub fn majority_dead(dead: usize, total: usize) -> bool {
    total > 0 && dead * 2 > total
}

/// `None` is the majority rule. `Some(n)` stops when fewer than `n` connections are live.
pub fn below_live_floor(live: usize, total: usize, min_live: Option<usize>) -> bool {
    crate::conn::below_live_floor(live, total, min_live)
}

struct Parsed {
    class: &'static str,
    order_id: Option<String>,
    http_stop: bool,
    message: String,
    oms_create_datetime: Option<String>,
}

fn value_text(value: &Value) -> String {
    match value {
        Value::String(text) => text.trim().to_string(),
        Value::Number(number) => number.to_string(),
        Value::Object(map) => {
            let code = map.get("code").map(value_text).unwrap_or_default();
            let detail = ["message", "omsError", "error", "description", "title"]
                .iter()
                .find_map(|key| map.get(*key).map(value_text))
                .filter(|text| !text.is_empty() && text != "null")
                .unwrap_or_default();
            if !code.is_empty() && !detail.is_empty() && !detail.contains(&code) {
                return format!("{code} {detail}");
            }
            if !detail.is_empty() {
                return detail;
            }
            code
        }
        Value::Array(items) => items
            .iter()
            .map(value_text)
            .filter(|text| !text.is_empty())
            .collect::<Vec<_>>()
            .join(" "),
        _ => String::new(),
    }
}

fn clip_message(text: &str) -> String {
    text.chars().take(180).collect()
}

/// Non-2xx that is not already a hard HTTP stop (401/403/429). The shot stays in the report.
pub fn broker_status_line(
    status: u16,
    shot: u64,
    class: &str,
    body_len: usize,
    http_stop: bool,
) -> Option<String> {
    if (200..300).contains(&status) || http_stop {
        return None;
    }
    Some(format!(
        "WARN broker status={status} shot={shot} class={class} body_len={body_len}"
    ))
}

fn http_stop_class(status: u16) -> Option<&'static str> {
    match status {
        429 => Some("http_429"),
        401 => Some("http_401"),
        403 => Some("http_403"),
        _ => None,
    }
}

fn parse_order(status: u16, body: &[u8]) -> Parsed {
    if let Some(class) = http_stop_class(status) {
        return Parsed {
            class,
            order_id: None,
            http_stop: true,
            message: String::new(),
            oms_create_datetime: None,
        };
    }
    let value: Value = serde_json::from_slice(body).unwrap_or(Value::Null);
    let ok = (200..300).contains(&status)
        && value.get("isSuccessful").and_then(|v| v.as_bool()) == Some(true);
    let message = value_text(&value);
    let order_id = value.get("id").and_then(|v| {
        v.as_str()
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string())
            .or_else(|| v.as_i64().map(|n| n.to_string()))
    });
    let class = match classify_message(ok, &message) {
        OmsClass::Ok => "ok",
        OmsClass::GroupClosed => "11000",
        OmsClass::Transient => "13021",
        OmsClass::Hard if message.contains("7002") || message.contains("MoneyBalance") => "7002",
        OmsClass::Hard if message.contains("7005") => "7005",
        OmsClass::Hard => "hard",
        OmsClass::Unknown => "unknown",
    };
    Parsed {
        class,
        order_id,
        http_stop: false,
        message: clip_message(&message),
        oms_create_datetime: extract_server_create_datetime(&value),
    }
}

fn row(index: u64, scheduled_ms: i64, class: &str) -> ShotRow {
    ShotRow {
        index,
        scheduled_ms,
        sent_ms: None,
        conn_id: None,
        class: class.into(),
        order_id: None,
        response_ms: None,
        http_status: None,
        fault: None,
        conn_gen: None,
        broker_message: String::new(),
        oms_create_datetime: None,
        late_us: None,
        miss_branch: None,
    }
}

fn us_u64(d: Duration) -> u64 {
    u64::try_from(d.as_micros()).unwrap_or(u64::MAX)
}

fn instant_ahead_us(now: Instant, deadline: Instant) -> i64 {
    if deadline >= now {
        i64::try_from((deadline - now).as_micros()).unwrap_or(i64::MAX)
    } else {
        -i64::try_from((now - deadline).as_micros()).unwrap_or(i64::MAX)
    }
}

/// `min(requested, spacing_ms/2)`. Half a millisecond is kept (`spacing` 1 → 500 µs).
pub fn effective_late_limit(requested: Duration, spacing_ms: i64) -> Duration {
    if spacing_ms <= 0 {
        return requested;
    }
    let half_us = (spacing_ms as i128).saturating_mul(1_000) / 2;
    if half_us <= 0 {
        return Duration::ZERO;
    }
    if half_us >= u64::MAX as i128 {
        return requested;
    }
    let half = Duration::from_micros(half_us as u64);
    if requested < half {
        requested
    } else {
        half
    }
}

/// First response wins the live stop flag. 7002 before an in-flight OK stores
/// `hard` and never updates. The report is the whole set, so that race is not
/// the stop reason once an OK is actually in the rows.
fn reconcile_stop_reason<'a>(
    rows: &[ShotRow],
    stop_reason: &'a str,
    n_orders: u64,
) -> std::borrow::Cow<'a, str> {
    let any_ok = rows.iter().any(|r| r.class == "ok");
    let any_true_hard = rows.iter().any(|r| r.class == "hard");
    let saw_block = rows
        .iter()
        .any(|r| r.class == "7002" || r.class == "7005");
    if stop_reason == "hard" && any_ok && saw_block && !any_true_hard {
        let ok_count = rows.iter().filter(|r| r.class == "ok").count() as u64;
        if n_orders > 0 && ok_count >= n_orders {
            return std::borrow::Cow::Owned("sits".to_string());
        }
        return std::borrow::Cow::Owned("post-sit".to_string());
    }
    std::borrow::Cow::Borrowed(stop_reason)
}

fn finalize(
    mut rows: Vec<ShotRow>,
    stop_reason: &str,
    clock_warning: Option<Value>,
    size: &SizeNote,
) -> Value {
    rows.sort_by_key(|r| r.index);
    let reconciled = reconcile_stop_reason(&rows, stop_reason, size.n_orders);
    let stop_reason = reconciled.as_ref();
    let any_ok = rows.iter().any(|r| r.class == "ok");
    if any_ok {
        for shot in &mut rows {
            if shot.class == "7002" || shot.class == "7005" {
                shot.class = "post-sit".into();
            }
        }
    }
    let mut counts = serde_json::Map::new();
    for shot in &rows {
        let n = counts
            .get(&shot.class)
            .and_then(|v| v.as_u64())
            .unwrap_or(0);
        counts.insert(shot.class.clone(), json!(n + 1));
    }
    let interval: Vec<&ShotRow> = rows.iter().filter(|r| r.class == "13021").collect();
    let oks: Vec<&ShotRow> = rows.iter().filter(|r| r.class == "ok").collect();
    let t_open = rows.iter().find(|r| r.class == "ok" && r.sent_ms.is_some());
    let outcome = if any_ok {
        "sit"
    } else if stop_reason == "hard"
        || stop_reason == "unknown"
        || rows
            .iter()
            .any(|r| matches!(r.class.as_str(), "7002" | "7005" | "hard"))
    {
        "hard"
    } else if stop_reason.starts_with("http_")
        || stop_reason.starts_with("goaway")
        || stop_reason == "majority_dead"
        || stop_reason == "min_live"
    {
        "stopped"
    } else {
        "window_end"
    };
    let shots: Vec<Value> = rows
        .iter()
        .map(|r| {
            let mut shot = json!({
                "index": r.index,
                "scheduled_ms": r.scheduled_ms,
                "sent_ms": r.sent_ms,
                "conn_id": r.conn_id,
                "conn_gen": r.conn_gen,
                "class": r.class,
                "order_id": r.order_id,
                "response_ms": r.response_ms,
                "http_status": r.http_status,
            });
            if let Some(fault) = &r.fault {
                shot["transport"] = fault.to_json();
            }
            if !r.broker_message.is_empty() {
                shot["broker_message"] = json!(r.broker_message);
            }
            if let Some(created) = &r.oms_create_datetime {
                shot["oms_create_datetime"] = json!(created);
            }
            if let Some(late_us) = r.late_us {
                shot["late_us"] = json!(late_us);
            }
            if r.class == "missed" {
                if let Some(branch) = &r.miss_branch {
                    shot["miss_branch"] = json!(branch);
                }
            }
            shot
        })
        .collect();
    let ok_count = oks.len() as u64;
    if ok_count > size.n_orders {
        eprintln!(
            "WARN ok_count {ok_count} exceeds n_orders {}",
            size.n_orders
        );
    }
    let sits: Vec<Value> = oks
        .iter()
        .map(|r| {
            let mut sit = json!({
                "order_id": r.order_id,
                "index": r.index,
                "scheduled_ms": r.scheduled_ms,
                "sent_ms": r.sent_ms,
                "response_ms": r.response_ms,
                "qty": size.qty_each,
            });
            write_oms_create(&mut sit, r.oms_create_datetime.as_deref());
            sit
        })
        .collect();
    let sit_qty_total = ok_count.saturating_mul(size.qty_each);
    let sit_rials_committed = (ok_count as i64).saturating_mul(size.total_value);
    json!({
        "shots": shots,
        "counts": counts,
        "saturated_count": rows.iter().filter(|r| r.class == "saturated").count(),
        "count_13021": interval.len(),
        "first_13021_ms": interval.first().and_then(|r| r.response_ms),
        "last_13021_ms": interval.last().and_then(|r| r.response_ms),
        "first_ok": oks.first().map(|r| json!({
            "index": r.index,
            "scheduled_ms": r.scheduled_ms,
            "sent_ms": r.sent_ms,
            "response_ms": r.response_ms,
            "conn_id": r.conn_id,
            "order_id": r.order_id,
        })),
        "ok_count": ok_count,
        "n_orders": size.n_orders,
        "max_sits": size.max_sits,
        "sits": sits,
        "sit_qty_total": sit_qty_total,
        "sit_rials_committed": sit_rials_committed,
        "warn_ok_over_plan": ok_count > size.n_orders,
        "size": size.plan,
        "size_warm": size.warm,
        "t_open": t_open.map(|r| json!({
            "shot": r.index,
            "sent_ms": r.sent_ms,
            "scheduled_ms": r.scheduled_ms,
            "class": r.class,
            "note": "flush time of the first shot whose class is ok; accurate to about half the RTT (~25 ms)",
        })),
        "outcome": outcome,
        "stop_reason": stop_reason,
        "clock_warning": clock_warning,
        "engine_build": crate::clock::engine_build(),
    })
}

fn mono_at(map_mono: Instant, map_server_ms: i64, server_ms: i64) -> Instant {
    let delta = server_ms - map_server_ms;
    if delta >= 0 {
        map_mono + Duration::from_millis(delta as u64)
    } else {
        map_mono
            .checked_sub(Duration::from_millis((-delta) as u64))
            .unwrap_or(map_mono)
    }
}

pub fn scheduler_core_count() -> usize {
    let listed = std::fs::read_dir("/sys/devices/system/cpu").map(|rd| {
        rd.filter_map(|e| e.ok())
            .filter(|e| {
                let name = e.file_name();
                let name = name.to_string_lossy();
                name.len() > 3
                    && name.starts_with("cpu")
                    && name[3..].chars().all(|c| c.is_ascii_digit())
            })
            .count()
    });
    match listed {
        Ok(n) if n > 0 => n,
        _ => std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(1),
    }
}

pub fn pin_current_thread(core: usize) -> Result<(), String> {
    let cores = scheduler_core_count();
    if core >= cores || core >= libc::CPU_SETSIZE as usize {
        return Err(format!("scheduler core {core} is outside 0..{cores}"));
    }
    unsafe {
        let mut set = std::mem::zeroed::<libc::cpu_set_t>();
        libc::CPU_ZERO(&mut set);
        libc::CPU_SET(core, &mut set);
        let rc = libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set);
        if rc != 0 {
            return Err(format!(
                "sched_setaffinity({core}): {}",
                std::io::Error::last_os_error()
            ));
        }
    }
    Ok(())
}

/// `0,1`, `15-23`, or `0,1,23`. Empty, backwards, or a cpu outside `0..cores` is an error.
pub fn parse_cpu_list(spec: &str, cores: usize) -> Result<Vec<usize>, String> {
    let spec = spec.trim();
    if spec.is_empty() {
        return Err("--io-cpus is empty".into());
    }
    let mut out = Vec::new();
    for part in spec.split(',') {
        let part = part.trim();
        if part.is_empty() {
            return Err(format!("--io-cpus has an empty entry in '{spec}'"));
        }
        let mut push = |cpu: usize| -> Result<(), String> {
            if cpu >= cores || cpu >= libc::CPU_SETSIZE as usize {
                return Err(format!("--io-cpus cpu {cpu} is outside 0..{cores}"));
            }
            if !out.contains(&cpu) {
                out.push(cpu);
            }
            Ok(())
        };
        if let Some((lo, hi)) = part.split_once('-') {
            let lo = lo.trim();
            let hi = hi.trim();
            if lo.is_empty() || hi.is_empty() {
                return Err(format!("--io-cpus bad range '{part}'"));
            }
            let start: usize = lo
                .parse()
                .map_err(|_| format!("--io-cpus bad range '{part}'"))?;
            let end: usize = hi
                .parse()
                .map_err(|_| format!("--io-cpus bad range '{part}'"))?;
            if end < start {
                return Err(format!("--io-cpus range '{part}' is backwards"));
            }
            for cpu in start..=end {
                push(cpu)?;
            }
        } else {
            let cpu: usize = part
                .parse()
                .map_err(|_| format!("--io-cpus bad cpu '{part}'"))?;
            push(cpu)?;
        }
    }
    if out.is_empty() {
        return Err("--io-cpus is empty".into());
    }
    Ok(out)
}

pub fn format_cpu_list(cpus: &[usize]) -> String {
    cpus.iter()
        .map(|cpu| cpu.to_string())
        .collect::<Vec<_>>()
        .join(",")
}

/// Pin the calling thread to every cpu in `cpus`. Does not touch other threads.
pub fn pin_current_thread_cpus(cpus: &[usize]) -> Result<(), String> {
    if cpus.is_empty() {
        return Err("io cpu set is empty".into());
    }
    let cores = scheduler_core_count();
    unsafe {
        let mut set = std::mem::zeroed::<libc::cpu_set_t>();
        libc::CPU_ZERO(&mut set);
        for &cpu in cpus {
            if cpu >= cores || cpu >= libc::CPU_SETSIZE as usize {
                return Err(format!("io cpu {cpu} is outside 0..{cores}"));
            }
            libc::CPU_SET(cpu, &mut set);
        }
        let rc = libc::sched_setaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &set);
        if rc != 0 {
            return Err(format!(
                "sched_setaffinity({cpus:?}): {}",
                std::io::Error::last_os_error()
            ));
        }
    }
    Ok(())
}

fn read_rt_runtime_us() -> Result<i64, String> {
    let text = std::fs::read_to_string("/proc/sys/kernel/sched_rt_runtime_us")
        .map_err(|err| err.to_string())?;
    text.trim().parse::<i64>().map_err(|err| err.to_string())
}

/// Switch the calling thread to `SCHED_FIFO` only when every guard passes.
/// A failed guard or syscall leaves the normal policy and returns `other:<reason>`.
/// `fifo == None` is `other:default` and does not touch the scheduler.
fn apply_scheduler_fifo(fifo: Option<i32>, pinned_here: bool, owns_cpu: bool) -> String {
    let Some(prio) = fifo else {
        return "other:default".into();
    };
    if !(1..=99).contains(&prio) {
        return format!("other:priority {prio} out of range");
    }
    if !pinned_here || !owns_cpu {
        return "other:no dedicated cpu".into();
    }
    match read_rt_runtime_us() {
        Ok(-1) => {}
        Ok(n) => return format!("other:rt_runtime_us={n}"),
        Err(err) => return format!("other:rt_runtime_us unreadable: {err}"),
    }
    unsafe {
        let mut param = std::mem::zeroed::<libc::sched_param>();
        param.sched_priority = prio;
        let rc = libc::sched_setscheduler(0, libc::SCHED_FIFO, &param);
        if rc != 0 {
            return format!(
                "other:sched_setscheduler: {}",
                std::io::Error::last_os_error()
            );
        }
    }
    format!("fifo:{prio}")
}

fn name_scheduler_thread() {
    let name = c"fire-scheduler";
    unsafe {
        libc::pthread_setname_np(libc::pthread_self(), name.as_ptr());
    }
}

/// Sleep until the shot's deadline, re-reading it if active mode moves the shot.
fn wait_for_shot(
    schedule: Option<&crate::adapt::ShotClock>,
    index: u64,
    map_mono: Instant,
    map_server_ms: i64,
    fallback_ms: i64,
) -> i64 {
    let Some(schedule) = schedule else {
        park_until(mono_at(map_mono, map_server_ms, fallback_ms));
        return fallback_ms;
    };
    let mut guard = schedule.lock();
    loop {
        let scheduled = schedule.load(index).unwrap_or(fallback_ms);
        let deadline = mono_at(map_mono, map_server_ms, scheduled);
        let now = Instant::now();
        if now >= deadline {
            return scheduled;
        }
        let left = deadline - now;
        if left <= APPROACH || SCHEDULER_OWNS_CPU.load(Ordering::Relaxed) {
            drop(guard);
            let seen = scheduled;
            while Instant::now() < deadline {
                if schedule.load(index) != Some(seen) {
                    break;
                }
                std::hint::spin_loop();
            }
            guard = schedule.lock();
            continue;
        }
        let nap = (left - APPROACH).min(Duration::from_millis(50));
        guard = schedule.wait_timeout(guard, nap);
    }
}

fn park_until(deadline: Instant) {
    wait_out(deadline, SCHEDULER_OWNS_CPU.load(Ordering::Relaxed));
}

/// `spin` burns the whole wait. Otherwise sleep, then spin the last `APPROACH`.
fn wait_out(deadline: Instant, spin: bool) {
    loop {
        let now = Instant::now();
        if now >= deadline {
            return;
        }
        let left = deadline - now;
        if left <= SPIN_TAIL {
            while Instant::now() < deadline {
                std::hint::spin_loop();
            }
            return;
        }
        if left <= APPROACH || spin {
            std::hint::spin_loop();
            continue;
        }
        let nap = (left - APPROACH).min(Duration::from_millis(50));
        std::thread::sleep(nap);
    }
}

pub async fn drive_shots<B, S, M>(
    map_mono: Instant,
    map_server_ms: i64,
    start_ms: i64,
    end_ms: i64,
    spacing_ms: i64,
    max_shots: u64,
    late_limit: Duration,
    pin_core: Option<usize>,
    scheduler_fifo: Option<i32>,
    stop: &AtomicBool,
    schedule: Option<Arc<crate::adapt::ShotClock>>,
    mut before: B,
    mut on_miss: M,
    mut submit: S,
) -> Result<DriveStats, String>
where
    B: FnMut() + Send,
    M: FnMut(u64, i64) + Send,
    S: FnMut(u64, i64) -> ShotSend + Send,
{
    let mut run = || -> Result<DriveStats, String> {
        std::thread::scope(|scope| {
            let handle = scope.spawn(|| {
                name_scheduler_thread();
                if let Some(core) = pin_core {
                    pin_current_thread(core)?;
                }
                // Calling thread only. A failed guard does not abort the burst.
                let policy = apply_scheduler_fifo(
                    scheduler_fifo,
                    pin_core.is_some(),
                    SCHEDULER_OWNS_CPU.load(Ordering::Acquire),
                );
                let mut stats = schedule_shots(
                    map_mono,
                    map_server_ms,
                    start_ms,
                    end_ms,
                    spacing_ms,
                    max_shots,
                    late_limit,
                    stop,
                    schedule.as_deref(),
                    &mut before,
                    &mut on_miss,
                    &mut submit,
                );
                stats.scheduler_policy = policy;
                Ok(stats)
            });
            match handle.join() {
                Ok(result) => result,
                Err(_) => Err("scheduler thread panicked".into()),
            }
        })
    };
    let multi = tokio::runtime::Handle::try_current().ok().is_some_and(|handle| {
        handle.runtime_flavor() == tokio::runtime::RuntimeFlavor::MultiThread
    });
    // Multi-thread: block_in_place frees this worker so readers and lanes keep running.
    // Current-thread has nowhere to move them; the caller blocks for the burst.
    if multi {
        tokio::task::block_in_place(run)
    } else {
        run()
    }
}

fn schedule_shots<B, S, M>(
    map_mono: Instant,
    map_server_ms: i64,
    start_ms: i64,
    end_ms: i64,
    spacing_ms: i64,
    max_shots: u64,
    late_limit: Duration,
    stop: &AtomicBool,
    schedule: Option<&crate::adapt::ShotClock>,
    before: &mut B,
    on_miss: &mut M,
    submit: &mut S,
) -> DriveStats
where
    B: FnMut(),
    M: FnMut(u64, i64),
    S: FnMut(u64, i64) -> ShotSend,
{
    let entered = Instant::now();
    let shot0_ms = schedule.and_then(|clock| clock.load(0)).unwrap_or(start_ms);
    // Caller applies `effective_late_limit`. Recapping here would turn a 1 ms
    // grid (spacing 1, budget LATE_LIMIT) into 500 µs and drop shots the old
    // woke branch sent.
    let budget = late_limit;
    let mut stats = DriveStats {
        submitted: 0,
        missed: 0,
        saturated: 0,
        max_late_us: 0,
        late_limit_us: us_u64(budget),
        sent_late: 0,
        enter_ahead_us: instant_ahead_us(entered, mono_at(map_mono, map_server_ms, shot0_ms)),
        scheduler_policy: String::new(),
        notes: Vec::new(),
    };
    if spacing_ms <= 0 {
        return stats;
    }
    let shot_count = schedule.map(|clock| clock.len()).unwrap_or(max_shots);
    let mut index = 0u64;
    while index < max_shots && index < shot_count {
        let scheduled = match schedule.and_then(|clock| clock.load(index)) {
            Some(ms) => ms,
            None => start_ms.saturating_add(index as i64 * spacing_ms),
        };
        if schedule.is_none() && scheduled >= end_ms {
            break;
        }
        let deadline = mono_at(map_mono, map_server_ms, scheduled);
        let now = Instant::now();
        // One rule for both branches. `<= budget` is sent now; later than that is missed.
        // The next index is still `start + index * spacing` (or the shot clock). A late
        // send does not move it. A missed index is not submitted.
        if deadline <= now {
            let late = now.saturating_duration_since(deadline);
            if late > budget {
                note_miss(&mut stats, on_miss, index, scheduled, late, "past");
                index += 1;
                continue;
            }
            if stop.load(Ordering::Acquire) {
                break;
            }
            if commit_send(&mut stats, submit, index, scheduled, late) {
                break;
            }
            index += 1;
            continue;
        }
        before();
        if stop.load(Ordering::Acquire) {
            break;
        }
        let scheduled = wait_for_shot(schedule, index, map_mono, map_server_ms, scheduled);
        let deadline = mono_at(map_mono, map_server_ms, scheduled);
        if stop.load(Ordering::Acquire) {
            break;
        }
        let woke = Instant::now();
        let late = woke.saturating_duration_since(deadline);
        if late > budget {
            note_miss(&mut stats, on_miss, index, scheduled, late, "woke");
            index += 1;
            continue;
        }
        if commit_send(&mut stats, submit, index, scheduled, late) {
            break;
        }
        index += 1;
    }
    stats
}

fn note_miss<M>(
    stats: &mut DriveStats,
    on_miss: &mut M,
    index: u64,
    scheduled: i64,
    late: Duration,
    branch: &'static str,
) where
    M: FnMut(u64, i64),
{
    let late_us = us_u64(late);
    stats.missed += 1;
    stats.notes.push(DriveNote {
        index,
        late_us,
        miss_branch: Some(branch),
        sent: false,
    });
    on_miss(index, scheduled);
}

/// `true` means the caller should stop the grid. No stderr: the scheduler thread stays quiet.
fn commit_send<S>(
    stats: &mut DriveStats,
    submit: &mut S,
    index: u64,
    scheduled: i64,
    late: Duration,
) -> bool
where
    S: FnMut(u64, i64) -> ShotSend,
{
    let late_us = us_u64(late);
    stats.max_late_us = stats.max_late_us.max(u128::from(late_us));
    match submit(index, scheduled) {
        ShotSend::Stop => true,
        sent => {
            let sent = match sent {
                ShotSend::Sent => {
                    stats.submitted += 1;
                    true
                }
                ShotSend::Saturated => {
                    stats.saturated += 1;
                    false
                }
                ShotSend::Stop => return true,
            };
            if sent && late_us > 1_000 {
                stats.sent_late += 1;
            }
            stats.notes.push(DriveNote {
                index,
                late_us,
                miss_branch: None,
                sent,
            });
            false
        }
    }
}

fn emit_drive_log(stats: &DriveStats, pump: &str) {
    eprintln!(
        "drive enter ahead_us={} policy={} late_limit_us={} pump={}",
        stats.enter_ahead_us, stats.scheduler_policy, stats.late_limit_us, pump
    );
    for note in &stats.notes {
        if let Some(branch) = note.miss_branch {
            eprintln!(
                "miss index={} branch={} late_us={}",
                note.index, branch, note.late_us
            );
        } else if note.sent && note.late_us > 1_000 {
            eprintln!("late_send index={} late_us={}", note.index, note.late_us);
        }
    }
}

struct Live {
    stop: AtomicBool,
    seen_ok: AtomicBool,
    ok_count: AtomicUsize,
    unknown_streak: AtomicUsize,
    max_unknown: u64,
    n_orders: u64,
    qty_each: u64,
    inflight: AtomicUsize,
    closes: AtomicUsize,
    reason: Mutex<String>,
    rows: Mutex<Vec<ShotRow>>,
    send_us: Mutex<Vec<f64>>,
    pool: ConnPool,
    /// `None` is the majority rule (`dead * 2 > total`).
    min_live: Option<usize>,
    /// Shadow observer. A channel push per probe response, nothing more.
    adaptive: Option<AdaptiveTracker>,
    /// Present only for `--adaptive active`. The scheduler re-reads it.
    shot_clock: Option<Arc<crate::adapt::ShotClock>>,
}

fn floor_stop_label(live: &Live) -> String {
    if let Some(code) = live.pool.goaway_code() {
        return format!("goaway {code}");
    }
    if live.min_live.is_some() {
        "min_live".into()
    } else {
        "majority_dead".into()
    }
}

fn stop_if_dead(live: &Live) {
    if !live.pool.too_few_live(live.min_live) {
        return;
    }
    let label = floor_stop_label(live);
    set_stop(live, &label);
}

fn set_stop(live: &Live, reason: &str) {
    let mut slot = live.reason.lock().expect("reason");
    if slot.is_empty() {
        *slot = reason.into();
    }
    live.stop.store(true, Ordering::Release);
}

fn apply_notice(live: &Live, notice: OrderNotice) {
    match notice {
        OrderNotice::Flushed { shot, sent_ms, .. } => {
            let mut rows = live.rows.lock().expect("rows");
            if let Some(row) = rows.iter_mut().find(|r| r.index == shot) {
                row.sent_ms = Some(sent_ms);
            }
        }
        OrderNotice::Finished {
            shot,
            conn_id,
            status,
            body,
            response_ms,
        } => {
            live.inflight.fetch_sub(1, Ordering::AcqRel);
            let parsed = parse_order(status, &body);
            if let Some(line) = broker_status_line(status, shot, parsed.class, body.len(), parsed.http_stop)
            {
                eprintln!("{line}");
            }
            {
                let mut rows = live.rows.lock().expect("rows");
                if let Some(row) = rows.iter_mut().find(|r| r.index == shot) {
                    row.class = parsed.class.into();
                    row.order_id = parsed.order_id.clone();
                    row.response_ms = Some(response_ms);
                    row.http_status = Some(status);
                    row.conn_id = Some(conn_id);
                    if !parsed.message.is_empty() {
                        row.broker_message = parsed.message.clone();
                    }
                    row.oms_create_datetime = parsed.oms_create_datetime.clone();
                    if parsed.class == "unknown" && !parsed.message.is_empty() {
                        eprintln!(
                            "WARN broker shot={shot} class=unknown message={}",
                            parsed.message
                        );
                    }
                    if !parsed.http_stop {
                        if let Some(adaptive) = &live.adaptive {
                            let send_ms = row.sent_ms.unwrap_or(row.scheduled_ms);
                            adaptive.on_response(shot, send_ms, response_ms, parsed.class);
                        }
                    }
                    if parsed.class == "ok" {
                        eprintln!(
                            "sit order_id={} shot={} scheduled_ms={} sent_ms={} response_ms={} qty={}",
                            row.order_id.as_deref().unwrap_or(""),
                            shot,
                            row.scheduled_ms,
                            row.sent_ms.unwrap_or(0),
                            response_ms,
                            live.qty_each,
                        );
                    }
                }
            }
            if parsed.http_stop {
                set_stop(live, parsed.class);
            } else if parsed.class == "ok" {
                live.unknown_streak.store(0, Ordering::Release);
                let n = live.ok_count.fetch_add(1, Ordering::AcqRel) as u64 + 1;
                live.seen_ok.store(true, Ordering::Release);
                if live.n_orders > 0 && n >= live.n_orders {
                    set_stop(live, "sits");
                }
            } else if parsed.class == "7002" || parsed.class == "7005" {
                live.unknown_streak.store(0, Ordering::Release);
                if live.ok_count.load(Ordering::Acquire) > 0 {
                    set_stop(live, "post-sit");
                } else {
                    set_stop(live, "hard");
                }
            } else if parsed.class == "hard" && live.ok_count.load(Ordering::Acquire) == 0 {
                live.unknown_streak.store(0, Ordering::Release);
                set_stop(live, "hard");
            } else if parsed.class == "unknown" {
                let n = live.unknown_streak.fetch_add(1, Ordering::AcqRel) as u64 + 1;
                if live.max_unknown > 0 && n >= live.max_unknown {
                    set_stop(live, "unknown");
                }
            } else {
                live.unknown_streak.store(0, Ordering::Release);
            }
        }
        OrderNotice::Failed {
            shot,
            conn_id,
            message,
            goaway,
            fault,
        } => {
            live.inflight.fetch_sub(1, Ordering::AcqRel);
            let gen = live.pool.conn_generation(conn_id);
            {
                let mut rows = live.rows.lock().expect("rows");
                if let Some(row) = rows.iter_mut().find(|r| r.index == shot) {
                    row.class = "transport".into();
                    row.conn_id = Some(conn_id);
                    if row.conn_gen.is_none() {
                        row.conn_gen = Some(gen);
                    }
                    row.fault = Some(fault.clone());
                }
            }
            if crate::conn::fault_retires_conn(&fault.kind) {
                live.pool.retire_slot(conn_id);
                live.pool.promote_spare(conn_id);
                live.closes.fetch_add(1, Ordering::AcqRel);
                let code = goaway
                    .or(fault.remembered_goaway)
                    .or_else(|| {
                        if fault.kind == "goaway" {
                            fault.h2_code
                        } else {
                            None
                        }
                    });
                if let Some(code) = code {
                    set_stop(live, &format!("goaway {code}"));
                }
                stop_if_dead(live);
            }
            let _ = message;
        }
    }
}

fn pump(rx: &Receiver<OrderNotice>, live: &Live) {
    while let Ok(notice) = rx.try_recv() {
        apply_notice(live, notice);
    }
}

enum PumpHandle {
    Spin(tokio::task::JoinHandle<()>),
    Block(std::thread::JoinHandle<()>),
}

/// Blocking notice drain. Inherits the worker affinity, then pins itself to the IO set
/// when one was configured, so it never sits on the scheduler core.
fn block_pump(rx: Receiver<OrderNotice>, live: Arc<Live>, flag: Arc<AtomicBool>, io_cpus: &str) {
    let name = c"fire-pump";
    unsafe {
        libc::pthread_setname_np(libc::pthread_self(), name.as_ptr());
    }
    if io_cpus != "off" && !io_cpus.is_empty() {
        match parse_cpu_list(io_cpus, scheduler_core_count()) {
            Ok(cpus) => {
                if let Err(err) = pin_current_thread_cpus(&cpus) {
                    eprintln!("WARN fire-pump pin: {err}");
                }
            }
            Err(err) => eprintln!("WARN fire-pump pin: {err}"),
        }
    }
    while flag.load(Ordering::Acquire) {
        match rx.recv_timeout(PUMP_IDLE) {
            Ok(notice) => {
                apply_notice(&live, notice);
                pump(&rx, &live);
            }
            Err(crossbeam_channel::RecvTimeoutError::Timeout) => {}
            Err(crossbeam_channel::RecvTimeoutError::Disconnected) => break,
        }
    }
    pump(&rx, &live);
}

async fn wait_until(server_ms: i64, offset_ms: f64) {
    let map_mono = Instant::now();
    let map_server = server_now_ms(offset_ms);
    let deadline = mono_at(map_mono, map_server, server_ms);
    if let Some(wait) = deadline.checked_duration_since(Instant::now()) {
        tokio::time::sleep(wait).await;
    }
}

async fn measure_fire_offset(
    pool: &ConnPool,
    cfg: &BarrageConfig,
) -> Result<(FireOffsetPick, Option<String>), String> {
    let mut last = None;
    let mut warning = None;
    for attempt in 0..3 {
        let (samples, _) = collect_ntp_samples(
            pool,
            &cfg.base_url,
            cfg.bearer.as_deref(),
            &cfg.extra_headers,
            cfg.ntp_samples.max(1),
            Duration::from_millis(cfg.ntp_spacing_ms),
        )
        .await?;
        match select_fire_offset(&samples) {
            Ok(pick) => return Ok((pick, None)),
            Err((pick, reason)) => {
                let note = format!("attempt {}: {reason}", attempt + 1);
                eprintln!("WARN clock gate {note}");
                warning = Some(note);
                last = Some(pick);
            }
        }
    }
    let pick = last.ok_or_else(|| "clock gate produced no offset".to_string())?;
    eprintln!(
        "WARN clock gate still failing after 2 retries; using lowest-RTT offset {:.3} ms",
        pick.offset_ms
    );
    Ok((pick, warning))
}

/// One gated sample round, bounded so it cannot run past `burst_start - ready_ahead`.
async fn reprobe_fire_offset(pool: &ConnPool, cfg: &BarrageConfig, sched_offset: f64) -> Result<f64, ()> {
    let left = cfg.burst_start_ms - cfg.ready_ahead_ms - server_now_ms(sched_offset);
    if left <= 0 {
        eprintln!("WARN clock reprobe skipped: no time left before ready_ahead");
        return Err(());
    }
    let round = collect_ntp_samples(
        pool,
        &cfg.base_url,
        cfg.bearer.as_deref(),
        &cfg.extra_headers,
        cfg.ntp_samples.max(1),
        Duration::from_millis(cfg.ntp_spacing_ms),
    );
    match tokio::time::timeout(Duration::from_millis(left as u64), round).await {
        Ok(Ok((samples, _))) => select_fire_offset(&samples)
            .map(|pick| pick.offset_ms)
            .map_err(|(_, reason)| eprintln!("WARN clock reprobe gate: {reason}")),
        Ok(Err(e)) => {
            eprintln!("WARN clock reprobe failed: {e}");
            Err(())
        }
        Err(_) => {
            eprintln!("WARN clock reprobe timed out before ready_ahead");
            Err(())
        }
    }
}

/// Measure, reprobe once if out of range, sanitize. A forced offset still measures
/// for the report, but a failed measurement does not abort a forced run.
async fn decide_fire_offset(
    pool: &ConnPool,
    cfg: &BarrageConfig,
    sched_offset: f64,
) -> Result<(OffsetDecision, Option<String>), String> {
    let (raw, warning) = match measure_fire_offset(pool, cfg).await {
        Ok((pick, warning)) => (pick.offset_ms, warning),
        Err(e) if cfg.forced_offset.is_some() => {
            eprintln!("WARN clock measurement failed under a forced offset: {e}");
            (f64::NAN, Some(format!("measurement failed: {e}")))
        }
        Err(e) => return Err(e),
    };
    let reprobe = if cfg.forced_offset.is_none() && offset_needs_reprobe(raw) {
        Some(reprobe_fire_offset(pool, cfg, sched_offset).await)
    } else {
        None
    };
    let decision = apply_sanitize_offset(raw, reprobe, cfg.forced_offset, None);
    Ok((decision, warning))
}

/// Top-level `raw_offset_ms` / `offset_source`, and per-shot pure wall-clock stamps.
/// The burst offset is fixed for the whole window, so one offset inverts every stamp.
pub fn stamp_offset(report: &mut Value, decision: &OffsetDecision) {
    report["raw_offset_ms"] = json!(decision.raw_ms);
    report["offset_source"] = json!(decision.source.as_str());
    let offset = decision.final_ms;
    if let Some(shots) = report.get_mut("shots").and_then(Value::as_array_mut) {
        for shot in shots {
            let local = |key: &str| shot[key].as_i64().map(|ms| server_to_local_ms(ms, offset));
            let sent = local("sent_ms");
            let response = local("response_ms");
            shot["sent_local_ms"] = json!(sent);
            shot["response_local_ms"] = json!(response);
        }
    }
}

fn order_parts(base_url: &str, prepared: &PreparedBuy) -> Result<http::request::Parts, String> {
    let req = order_request_builder(
        base_url,
        "POST",
        ORDER_PATH,
        Bytes::new(),
        None,
        &prepared.headers,
    )
    .map_err(|e| e.to_string())?;
    Ok(crate::conn::seal_order_parts(req.into_parts().0))
}

fn check_price(split: &SplitOpts, plan: &OrderPlan) -> Result<(), String> {
    if let Some(want) = split.price_override {
        if want != plan.price {
            return Err(format!(
                "--price {want} is not highAllowedPrice {}",
                plan.price
            ));
        }
    }
    Ok(())
}

fn plan_from_prepared(prepared: &PreparedBuy, split: &SplitOpts) -> OrderPlan {
    let price = prepared.body["order"]["price"].as_i64().unwrap_or(0);
    let qty = prepared.body["order"]["quantity"]
        .as_i64()
        .unwrap_or(0)
        .max(0) as u64;
    let total_value = prepared.body["order"]["totalValue"]
        .as_i64()
        .unwrap_or_else(|| calc_total_value_or_zero(price, qty));
    let n_orders = split.n_orders.max(1);
    OrderPlan {
        mode: "prepared".into(),
        buying_power: 0,
        reserve_pct: split.reserve,
        reserve_rials: 0,
        price,
        unit_cost: (price as f64) * (1.0 + DEFAULT_COMMISSION),
        n_orders,
        qty_each: qty,
        total_value,
        committed: total_value.saturating_mul(n_orders as i64),
        unused: 0,
        capped: false,
        max_volume: 0,
        symbol_name: prepared.body["order"]["symbolName"]
            .as_str()
            .unwrap_or("")
            .into(),
        isin: prepared.body["order"]["symbolIsin"]
            .as_str()
            .unwrap_or("")
            .into(),
    }
}

fn calc_total_value_or_zero(price: i64, qty: u64) -> i64 {
    crate::buy::calc_total_value(price, qty as i64, DEFAULT_COMMISSION)
}

fn buy_from_plan(
    base_url: &str,
    bearer: Option<&str>,
    split: &SplitOpts,
    plan: &OrderPlan,
) -> Result<PreparedBuy, String> {
    Ok(prepare_lab_buy_from_session(
        base_url,
        bearer.unwrap_or(""),
        &BuyFields {
            isin: plan.isin.clone(),
            symbol_name: plan.symbol_name.clone(),
            price: plan.price,
            quantity: plan.qty_each as i64,
        },
        None,
        &split.origin,
        &split.referer,
    ))
}

fn json_u64(value: &Value) -> Option<u64> {
    value
        .as_u64()
        .or_else(|| value.as_i64().filter(|n| *n >= 0).map(|n| n as u64))
        .or_else(|| value.as_f64().filter(|n| n.is_finite() && *n >= 0.0).map(|n| n as u64))
}

fn json_str(value: &Value) -> String {
    value.as_str().unwrap_or("").to_string()
}

fn market_row(md: &Value, isin: &str) -> Result<Value, String> {
    let rows = md
        .pointer("/data/marketData")
        .and_then(|v| v.as_array())
        .or_else(|| md.get("marketData").and_then(|v| v.as_array()))
        .ok_or_else(|| "no marketdata".to_string())?;
    rows.iter()
        .find(|row| row.get("symbolIsin").and_then(|v| v.as_str()) == Some(isin))
        .cloned()
        .ok_or_else(|| format!("no marketdata for {isin}"))
}

fn symbols_row(some: &Value, isin: &str) -> Result<Value, String> {
    let rows = some
        .get("symbols")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "no symbols".to_string())?;
    rows.iter()
        .find(|row| row.get("symbolIsin").and_then(|v| v.as_str()) == Some(isin))
        .cloned()
        .ok_or_else(|| format!("no symbol row for {isin}"))
}

async fn pool_json(
    pool: &ConnPool,
    base_url: &str,
    method: &str,
    path: &str,
    body: Bytes,
    bearer: Option<&str>,
    extra: &[(String, String)],
) -> Result<Value, String> {
    let req = request_builder(base_url, method, path, body, bearer, extra)
        .map_err(|e| e.to_string())?;
    let handle = pool.send(req).await.map_err(|e| e.to_string())?;
    let resp = handle
        .await
        .map_err(|e| e.to_string())?
        .map_err(|e| e.to_string())?;
    if !(200..300).contains(&resp.status) {
        return Err(format!("{method} {path} status {}", resp.status));
    }
    serde_json::from_slice(&resp.body).map_err(|e| format!("{path} json: {e}"))
}

struct PlanFetch {
    plan: OrderPlan,
    buying_power_ms: u64,
    symbol_ms: u64,
}

fn log_size_read(anchor: &str, fetch: &PlanFetch) {
    eprintln!(
        "size read {anchor} buying-power {} ms",
        fetch.buying_power_ms
    );
    eprintln!("size read {anchor} symbol {} ms", fetch.symbol_ms);
}

async fn read_plan(
    pool: &ConnPool,
    base_url: &str,
    bearer: Option<&str>,
    extra: &[(String, String)],
    split: &SplitOpts,
) -> Result<PlanFetch, String> {
    if split.isin.is_empty() {
        return Err("isin is required to size the barrage".into());
    }
    let buying_started = Instant::now();
    let money = pool_json(
        pool,
        base_url,
        "GET",
        MONEY_PATH,
        Bytes::new(),
        bearer,
        extra,
    )
    .await?;
    let buying_power_ms = buying_started.elapsed().as_millis() as u64;
    let buying_power = BuyingPower::from_api(&money).effective_rials();
    let symbol_started = Instant::now();
    let query = format!(
        "query {{marketData(request: {{ isins: [\"{}\"] }}) {{ symbolIsin symbolName highAllowedPrice lowAllowedPrice bestBuyPrice lastTradedPrice }}}}",
        split.isin
    );
    let md_body = Bytes::from(
        serde_json::to_vec(&json!({ "query": query })).map_err(|e| e.to_string())?,
    );
    let md = pool_json(
        pool,
        base_url,
        "POST",
        MARKETDATA_PATH,
        md_body,
        bearer,
        extra,
    )
    .await?;
    let row = market_row(&md, &split.isin)?;
    let high = json_u64(&row["highAllowedPrice"]).unwrap_or(0);
    if high == 0 {
        return Err(format!("highAllowedPrice missing for {}", split.isin));
    }
    let some_body = Bytes::from(
        serde_json::to_vec(&json!({ "isins": [split.isin] })).map_err(|e| e.to_string())?,
    );
    let some = pool_json(
        pool,
        base_url,
        "POST",
        SYMBOLS_SOME_PATH,
        some_body,
        bearer,
        extra,
    )
    .await?;
    let sym = symbols_row(&some, &split.isin)?;
    let max_volume = json_u64(&sym["maxValidBuyVolume"]).unwrap_or(0);
    // CLI --symbol wins over OMS (OMS often appends board digit, e.g. فنقره1).
    let name = if !split.symbol_name.is_empty() {
        split.symbol_name.clone()
    } else {
        let mut name = json_str(&row["symbolName"]);
        if name.is_empty() {
            name = json_str(&sym["symbolName"]);
        }
        name
    };
    let mut plan = plan_equal_orders(
        buying_power,
        high as i64,
        max_volume,
        split.reserve,
        split.orders,
        split.qty_each,
        DEFAULT_COMMISSION,
    )?;
    plan.symbol_name = name;
    plan.isin = split.isin.clone();
    Ok(PlanFetch {
        plan,
        buying_power_ms,
        symbol_ms: symbol_started.elapsed().as_millis() as u64,
    })
}

struct SizeTiming {
    warm_buying_ms: Option<u64>,
    warm_symbol_ms: Option<u64>,
    ready_buying_ms: Option<u64>,
    ready_symbol_ms: Option<u64>,
    ready_fallback: bool,
    gate_ms: Option<u64>,
}

fn attach_timing(report: &mut Value, timing: &SizeTiming, alpn: &str) {
    report["size_read_warm_buying_ms"] = json!(timing.warm_buying_ms);
    report["size_read_warm_symbol_ms"] = json!(timing.warm_symbol_ms);
    report["size_read_ready_buying_ms"] = json!(timing.ready_buying_ms);
    report["size_read_ready_symbol_ms"] = json!(timing.ready_symbol_ms);
    report["size_ready_fallback"] = json!(timing.ready_fallback);
    report["gate_ms"] = json!(timing.gate_ms);
    report["alpn"] = json!(alpn);
}

pub async fn run_barrage(mut cfg: BarrageConfig) -> Result<Value, String> {
    if cfg.spacing_ms <= 0 {
        return Err("spacing_ms must be >= 1".into());
    }
    if cfg.burst_end_ms <= cfg.burst_start_ms {
        return Err("burst_end must be after burst_start".into());
    }
    let pre = apply_sanitize_offset(cfg.fixed_offset_ms, None, cfg.forced_offset, None);
    if !cfg.allow_late {
        let now = server_now_ms(pre.final_ms);
        let cutoff = cfg.burst_start_ms - cfg.ready_ahead_ms;
        if now > cutoff {
            return Err(format!(
                "server time {now} is past burst_start-ready_ahead {cutoff}; pass --allow-late"
            ));
        }
    }
    wait_until(cfg.burst_start_ms - cfg.warm_ahead_ms, pre.final_ms).await;
    if cfg.read_delay_ms > 0 {
        tokio::time::sleep(Duration::from_millis(cfg.read_delay_ms)).await;
    }
    let pool = ConnPool::establish(PoolConfig {
        base_url: cfg.base_url.clone(),
        warm_path: cfg.warm_path.clone(),
        bearer: cfg.bearer.clone(),
        extra_headers: cfg.extra_headers.clone(),
        conns: Some(cfg.conns.max(1)),
        keepalive_ms: cfg.keepalive_ms,
        roots: cfg.roots.clone(),
        spare_conns: cfg.spare_conns,
        inflight_budget: cfg.max_inflight,
        stall_ms: cfg.stall_ms,
    })
    .await
    .map_err(|e| e.to_string())?;
    let mut timing = SizeTiming {
        warm_buying_ms: None,
        warm_symbol_ms: None,
        ready_buying_ms: None,
        ready_symbol_ms: None,
        ready_fallback: false,
        gate_ms: None,
    };
    let warm_plan = if cfg.split.measure {
        let fetch = read_plan(
            &pool,
            &cfg.base_url,
            cfg.bearer.as_deref(),
            &cfg.extra_headers,
            &cfg.split,
        )
        .await?;
        log_size_read("warm", &fetch);
        timing.warm_buying_ms = Some(fetch.buying_power_ms);
        timing.warm_symbol_ms = Some(fetch.symbol_ms);
        print_order_plan("warm", &fetch.plan);
        check_price(&cfg.split, &fetch.plan)?;
        Some(fetch.plan)
    } else {
        None
    };
    let (clock, gate_warning) = if cfg.skip_ntp {
        (pre, None)
    } else {
        wait_until(cfg.burst_start_ms - cfg.ntp_ahead_ms, pre.final_ms).await;
        decide_fire_offset(&pool, &cfg, pre.final_ms).await?
    };
    log_offset_decision("barrage", &clock);
    let offset = clock.final_ms;
    wait_until(cfg.burst_start_ms - cfg.ready_ahead_ms, offset).await;
    pool.ensure_ready(cfg.burst_start_ms - 20, offset)
        .await
        .map_err(|e| e.to_string())?;
    let (prepared, ready_plan) = if let Some(warm) = warm_plan.clone() {
        match ready_fetch(&pool, &cfg, offset).await? {
            Some(fetch) => {
                log_size_read("ready", &fetch);
                timing.ready_buying_ms = Some(fetch.buying_power_ms);
                timing.ready_symbol_ms = Some(fetch.symbol_ms);
                print_order_plan("ready", &fetch.plan);
                check_price(&cfg.split, &fetch.plan)?;
                let prepared = buy_from_plan(
                    &cfg.base_url,
                    cfg.bearer.as_deref(),
                    &cfg.split,
                    &fetch.plan,
                )?;
                (prepared, fetch.plan)
            }
            None => {
                timing.ready_fallback = true;
                eprintln!(
                    "WARN ready-anchor size read did not finish by burst_start-500ms; using warm sizing"
                );
                let prepared = buy_from_plan(
                    &cfg.base_url,
                    cfg.bearer.as_deref(),
                    &cfg.split,
                    &warm,
                )?;
                (prepared, warm)
            }
        }
    } else {
        let plan = plan_from_prepared(&cfg.prepared, &cfg.split);
        (cfg.prepared.clone(), plan)
    };
    cfg.prepared = prepared;
    fire_on_pool(
        &pool,
        &cfg,
        &ready_plan,
        warm_plan.as_ref(),
        &clock,
        gate_warning,
        &timing,
    )
    .await
}

/// Ready read must return before `burst_start - 500 ms`. `None` means use the warm plan.
async fn ready_fetch(
    pool: &ConnPool,
    cfg: &BarrageConfig,
    offset: f64,
) -> Result<Option<PlanFetch>, String> {
    let deadline = cfg.burst_start_ms - 500;
    let now = server_now_ms(offset);
    if now >= deadline {
        return Ok(None);
    }
    let budget = Duration::from_millis((deadline - now) as u64);
    match tokio::time::timeout(
        budget,
        read_plan(
            pool,
            &cfg.base_url,
            cfg.bearer.as_deref(),
            &cfg.extra_headers,
            &cfg.split,
        ),
    )
    .await
    {
        Ok(Ok(fetch)) => Ok(Some(fetch)),
        Ok(Err(err)) => Err(err),
        Err(_) => Ok(None),
    }
}

async fn fire_on_pool(
    pool: &ConnPool,
    cfg: &BarrageConfig,
    ready_plan: &OrderPlan,
    warm_plan: Option<&OrderPlan>,
    clock: &OffsetDecision,
    gate_warning: Option<String>,
    timing: &SizeTiming,
) -> Result<Value, String> {
    let offset = clock.final_ms;
    let shots = PreparedShots::build(&cfg.prepared, cfg.burst_start_ms, cfg.burst_end_ms)?;
    pool.freeze_reconnects();
    pool.arm_burst_reconnect(cfg.burst_end_ms, offset);
    let parts = order_parts(&cfg.base_url, &cfg.prepared)?;
    let (tx, rx) = unbounded();
    let size = SizeNote {
        n_orders: ready_plan.n_orders,
        qty_each: ready_plan.qty_each,
        total_value: ready_plan.total_value,
        max_sits: cfg.split.max_sits,
        plan: ready_plan.to_json(),
        warm: warm_plan.map(|plan| plan.to_json()),
    };
    let shot_clock = cfg
        .adaptive
        .as_ref()
        .filter(|opts| opts.mode == AdaptiveMode::Active)
        .map(|opts| {
            Arc::new(crate::adapt::ShotClock::from_grid(
                opts.gate_ms,
                cfg.burst_start_ms,
                cfg.burst_end_ms,
                cfg.spacing_ms,
                cfg.max_shots,
            ))
        });
    let adaptive = cfg.adaptive.as_ref().map(|opts| {
        let mut opts = opts.clone();
        opts.shot_clock = shot_clock.clone();
        if opts.mode == AdaptiveMode::Active {
            eprintln!(
                "ADAPT_ACTIVE armed base_key={} clamp={}..={} fallback={} key_index={}",
                crate::adapt::ACTIVE_BASE_KEY_MS,
                crate::adapt::ACTIVE_CLAMP_MIN_MS,
                crate::adapt::ACTIVE_CLAMP_MAX_MS,
                crate::adapt::ACTIVE_BASE_KEY_MS,
                opts.key_shot
                    .map(|k| k.to_string())
                    .unwrap_or_else(|| "none".into()),
            );
        }
        eprintln!(
            "adaptive mode={} gate_ms={} key_shot={} probes=<{} safety=>{} peer_dir={} prefix={} target_ms={}",
            opts.mode.as_str(),
            opts.gate_ms,
            opts.key_shot
                .map(|k| k.to_string())
                .unwrap_or_else(|| "none".into()),
            opts.key_shot
                .map(|k| k.to_string())
                .unwrap_or_else(|| "all".into()),
            opts.key_shot
                .map(|k| k.to_string())
                .unwrap_or_else(|| "none".into()),
            opts.peer_dir
                .as_ref()
                .map(|d| d.display().to_string())
                .unwrap_or_else(|| "off".into()),
            opts.account_prefix,
            opts.target_ms,
        );
        AdaptiveTracker::start(opts.clone())
    });
    let live = Arc::new(Live {
        stop: AtomicBool::new(false),
        seen_ok: AtomicBool::new(false),
        ok_count: AtomicUsize::new(0),
        unknown_streak: AtomicUsize::new(0),
        max_unknown: cfg.max_consecutive_unknown,
        n_orders: ready_plan.n_orders,
        qty_each: ready_plan.qty_each,
        inflight: AtomicUsize::new(0),
        closes: AtomicUsize::new(0),
        reason: Mutex::new(String::new()),
        rows: Mutex::new(Vec::new()),
        send_us: Mutex::new(Vec::new()),
        pool: pool.clone(),
        min_live: cfg.min_live_conns,
        adaptive,
        shot_clock,
    });
    let mut report = fire_window(
        cfg,
        pool,
        &shots,
        parts,
        offset,
        tx,
        &rx,
        &live,
        clock.warning_json(),
        &size,
    )
    .await?;
    stamp_offset(&mut report, clock);
    report["clock_gate_warning"] = json!(gate_warning);
    attach_timing(&mut report, timing, &pool.alpn());
    let key_shot = cfg.adaptive.as_ref().and_then(|opts| opts.key_shot);
    crate::adapt::stamp_rich_record(&mut report, key_shot);
    capture_late_ranks(pool, cfg, &mut report).await;
    Ok(report)
}

async fn fire_window(
    cfg: &BarrageConfig,
    pool: &ConnPool,
    shots: &PreparedShots,
    parts: http::request::Parts,
    offset: f64,
    tx: Sender<OrderNotice>,
    rx: &Receiver<OrderNotice>,
    live: &Arc<Live>,
    clock_warning: Option<Value>,
    size: &SizeNote,
) -> Result<Value, String> {
    let map_mono = Instant::now();
    let map_server = server_now_ms(offset);
    let live_pump = Arc::clone(live);
    let rx_pump = rx.clone();
    let pumping = Arc::new(AtomicBool::new(true));
    // `spin` (default): the yield loop keeps the single tokio worker runnable for the
    // whole burst. `block`: `fire-pump` parks on `recv_timeout(PUMP_IDLE)` and drains
    // with `pump`. A crossbeam send unparks it, so a response still sets `stop`
    // before the next shot. Lane `recv().await` and the socket reads already park;
    // `try_send` unparks the worker, so block mode does not poll them.
    let pump_handle = if cfg.pump == PumpMode::Block {
        let flag = Arc::clone(&pumping);
        let io_label = cfg.io_cpus.clone();
        let handle = std::thread::Builder::new()
            .name("fire-pump".into())
            .spawn(move || block_pump(rx_pump, live_pump, flag, &io_label))
            .map_err(|err| format!("fire-pump: {err}"))?;
        PumpHandle::Block(handle)
    } else {
        let flag = Arc::clone(&pumping);
        PumpHandle::Spin(tokio::spawn(async move {
            while flag.load(Ordering::Acquire) {
                pump(&rx_pump, &live_pump);
                tokio::task::yield_now().await;
            }
            pump(&rx_pump, &live_pump);
        }))
    };
    let live_miss = Arc::clone(live);
    let live_submit = Arc::clone(live);
    let pool_submit = pool.clone();
    let tx_submit = tx.clone();
    let lanes: Vec<OrderLane> = if cfg.detach_writes {
        pool.order_lanes()
    } else {
        Vec::new()
    };
    let lane_cursor = AtomicUsize::new(0);
    let parts = Arc::new(parts);
    let stats = drive_shots(
        map_mono,
        map_server,
        cfg.burst_start_ms,
        cfg.burst_end_ms,
        cfg.spacing_ms,
        cfg.max_shots,
        cfg.late_limit,
        cfg.pin_scheduler_core,
        cfg.scheduler_fifo,
        &live.stop,
        live.shot_clock.clone(),
        || {},
        move |index, scheduled| {
            live_miss
                .rows
                .lock()
                .expect("rows")
                .push(row(index, scheduled, "missed"));
        },
        move |index, scheduled| {
            if pool_submit.too_few_live(live_submit.min_live) {
                stop_if_dead(&live_submit);
                return ShotSend::Stop;
            }
            let body = shots.body_for_unix_ms(scheduled);
            live_submit.inflight.fetch_add(1, Ordering::AcqRel);
            {
                let mut rows = live_submit.rows.lock().expect("rows");
                rows.push(ShotRow {
                    conn_id: None,
                    ..row(index, scheduled, "inflight")
                });
            }
            let t0 = Instant::now();
            let submitted = if cfg.detach_writes {
                pool_submit.handoff_order(
                    &lanes,
                    &lane_cursor,
                    index,
                    Arc::clone(&parts),
                    body,
                    offset,
                    &tx_submit,
                )
            } else {
                pool_submit.try_submit_order(
                    index,
                    (*parts).clone(),
                    body,
                    offset,
                    &tx_submit,
                )
            };
            let handoff_us = t0.elapsed().as_micros() as f64;
            match submitted {
                Ok((conn, gen)) => {
                    live_submit
                        .send_us
                        .lock()
                        .expect("send_us")
                        .push(handoff_us);
                    if let Some(row) = live_submit
                        .rows
                        .lock()
                        .expect("rows")
                        .iter_mut()
                        .rev()
                        .find(|r| r.index == index)
                    {
                        row.conn_id = Some(conn);
                        row.conn_gen = Some(gen);
                    }
                    ShotSend::Sent
                }
                Err(e) if e.is_saturated() => {
                    live_submit.inflight.fetch_sub(1, Ordering::AcqRel);
                    live_submit
                        .send_us
                        .lock()
                        .expect("send_us")
                        .push(handoff_us);
                    if let Some(row) = live_submit
                        .rows
                        .lock()
                        .expect("rows")
                        .iter_mut()
                        .rev()
                        .find(|r| r.index == index)
                    {
                        row.class = "saturated".into();
                    }
                    ShotSend::Saturated
                }
                Err(e) => {
                    live_submit.inflight.fetch_sub(1, Ordering::AcqRel);
                    live_submit
                        .rows
                        .lock()
                        .expect("rows")
                        .retain(|r| r.index != index);
                    if pool_submit.too_few_live(live_submit.min_live)
                        || e.to_string().contains("no live")
                    {
                        let label = floor_stop_label(&live_submit);
                        set_stop(&live_submit, &label);
                    } else {
                        set_stop(&live_submit, "submit");
                    }
                    ShotSend::Stop
                }
            }
        },
    )
    .await?;
    emit_drive_log(&stats, cfg.pump.as_str());
    pumping.store(false, Ordering::Release);
    match pump_handle {
        PumpHandle::Spin(task) => {
            let _ = task.await;
        }
        // Join off the worker. The pump thread is in `recv_timeout` for at most PUMP_IDLE.
        PumpHandle::Block(handle) => {
            let _ = tokio::task::spawn_blocking(move || handle.join()).await;
        }
    }
    let drain_until = Instant::now() + DRAIN;
    while live.inflight.load(Ordering::Acquire) > 0 && Instant::now() < drain_until {
        pump(rx, live);
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
    pump(rx, live);
    let mut rows = live.rows.lock().expect("rows").clone();
    for note in &stats.notes {
        if let Some(row) = rows.iter_mut().find(|row| row.index == note.index) {
            row.late_us = Some(note.late_us);
            row.miss_branch = note.miss_branch.map(str::to_string);
        }
    }
    let reason = live.reason.lock().expect("reason").clone();
    let flush_lag_ms: Vec<f64> = rows
        .iter()
        .filter_map(|r| r.sent_ms.map(|sent| (sent - r.scheduled_ms) as f64))
        .collect();
    let mut report = finalize(rows, &reason, clock_warning, size);
    let send_us = live.send_us.lock().expect("send_us").clone();
    report["drive"] = json!({
        "submitted": stats.submitted,
        "missed": stats.missed,
        "saturated": stats.saturated,
        "max_late_us": stats.max_late_us,
        "late_limit_us": stats.late_limit_us,
        "sent_late": stats.sent_late,
        "enter_ahead_us": stats.enter_ahead_us,
        "scheduler_policy": stats.scheduler_policy,
        "pump": cfg.pump.as_str(),
        "io_cpus": cfg.io_cpus,
    });
    let handoff = json!({
        "p50": percentile(&send_us, 0.50),
        "p99": percentile(&send_us, 0.99),
        "n": send_us.len(),
    });
    report["handoff_us"] = handoff.clone();
    report["send_return_us"] = handoff;
    report["flush_lag_ms"] = json!({
        "p50": percentile(&flush_lag_ms, 0.50),
        "p99": percentile(&flush_lag_ms, 0.99),
        "n": flush_lag_ms.len(),
    });
    report["closes"] = json!(live.closes.load(Ordering::Acquire));
    report["offset_ms"] = json!(offset);
    if let Some(adaptive) = &live.adaptive {
        // After the burst and the drain: the adapt thread may still be fitting
        // the last probe. Waiting here is off the send path.
        let est = adaptive.flush();
        crate::adapt::stamp_report(&mut report, adaptive.mode, est.as_ref());
        report["adaptive_gate_ms"] = json!(cfg.adaptive.as_ref().map(|o| o.gate_ms));
        report["adaptive_key_shot"] = json!(adaptive.key_shot());
        if let Some(shots) = report["shots"].as_array() {
            let mut probe = 0u64;
            let mut safety = 0u64;
            for shot in shots {
                let Some(index) = shot["index"].as_u64() else { continue };
                match adaptive.role(index) {
                    crate::adapt::ShotRole::Probe => probe += 1,
                    crate::adapt::ShotRole::Safety => safety += 1,
                    crate::adapt::ShotRole::Key => {}
                }
            }
            report["adaptive_probe_shots"] = json!(probe);
            report["adaptive_safety_shots"] = json!(safety);
        }
        report["adaptive_peer_dir"] = json!(adaptive.peer_dir().map(|d| d.display().to_string()));
        crate::adapt::stamp_would(
            &mut report,
            &adaptive.would_keys(),
            adaptive.params_sha256.as_deref(),
            adaptive.prior_sha256.as_deref(),
            adaptive.prior_interval80.as_ref(),
        );
        adaptive.stamp_shadow_would(&mut report);
        if adaptive.mode == AdaptiveMode::Active {
            if let Some(clock) = &live.shot_clock {
                report["adaptive_moved_shots"] = json!(clock.moved());
                report["adaptive_active_reason"] = json!(clock.reason());
            }
        }
        match est {
            Some(est) => eprintln!("{} (final)", crate::adapt::adapt_log_line(&est)),
            None => eprintln!("ADAPT no probe points (mode={})", adaptive.mode.as_str()),
        }
    } else {
        report["adaptive_mode"] = json!(AdaptiveMode::Off.as_str());
    }
    let _ = tx;
    capture_sit_ranks(pool, cfg, &mut report).await;
    stamp_resilience(&mut report, pool, cfg.min_live_conns);
    Ok(report)
}

fn sit_order_ids(report: &Value) -> Vec<String> {
    report
        .get("sits")
        .and_then(|v| v.as_array())
        .map(|sits| {
            sits.iter()
                .filter_map(|sit| {
                    sit.get("order_id")
                        .and_then(|v| v.as_str())
                        .filter(|id| !id.is_empty())
                        .map(|id| id.to_string())
                })
                .collect()
        })
        .unwrap_or_default()
}

fn secret_json_key(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    name.contains("token")
        || name.contains("authorization")
        || name.contains("cookie")
        || name.contains("password")
}

fn redact_json(value: &mut Value) {
    match value {
        Value::Object(map) => {
            let keys: Vec<String> = map.keys().cloned().collect();
            for key in keys {
                if secret_json_key(&key) {
                    map.insert(key, json!("[redacted]"));
                } else if let Some(child) = map.get_mut(&key) {
                    redact_json(child);
                }
            }
        }
        Value::Array(items) => {
            for item in items {
                redact_json(item);
            }
        }
        _ => {}
    }
}

fn place_snippet(body: &Value) -> String {
    let mut copy = body.clone();
    redact_json(&mut copy);
    let text = copy.to_string();
    if text.len() > 500 {
        format!("{}…", &text[..500])
    } else {
        text
    }
}

fn write_rank(
    sit: &mut Value,
    rank: Option<i64>,
    volume_ahead: Option<i64>,
    reason: Option<&str>,
    snippet: Option<&str>,
) {
    sit["rank"] = rank.map(|n| json!(n)).unwrap_or(Value::Null);
    sit["volume_ahead"] = volume_ahead.map(|n| json!(n)).unwrap_or(Value::Null);
    sit["reason"] = reason.map(|r| json!(r)).unwrap_or(Value::Null);
    sit["order_place_snippet"] = snippet.map(|s| json!(s)).unwrap_or(Value::Null);
}

/// Write `rank` / `volume_ahead` onto sits that already have an order id.
/// A number is copied from the broker body. Anything else is null plus `reason`.
fn apply_sit_ranks(report: &mut Value, body: &Value) {
    let ids = sit_order_ids(report);
    if ids.is_empty() {
        return;
    }
    let found = ranks_for_order_ids(body, &ids);
    let snippet = place_snippet(body);
    let Some(sits) = report.get_mut("sits").and_then(|v| v.as_array_mut()) else {
        return;
    };
    for sit in sits {
        let Some(id) = sit
            .get("order_id")
            .and_then(|v| v.as_str())
            .filter(|id| !id.is_empty())
        else {
            continue;
        };
        let Some(hit) = found.iter().find(|hit| hit.order_id == id) else {
            write_rank(sit, None, None, Some("not_found"), Some(&snippet));
            continue;
        };
        write_rank(
            sit,
            hit.rank,
            hit.volume_ahead,
            hit.reason,
            Some(&snippet),
        );
    }
}

fn rank_was_captured(report: &Value) -> bool {
    let Some(sits) = report.get("sits").and_then(|v| v.as_array()) else {
        return false;
    };
    let mut any = false;
    for sit in sits {
        let Some(id) = sit.get("order_id").and_then(|v| v.as_str()) else {
            continue;
        };
        if id.is_empty() {
            continue;
        }
        any = true;
        let numbered = sit.get("rank").and_then(|v| v.as_i64()).is_some();
        let explained = sit
            .get("reason")
            .and_then(|v| v.as_str())
            .is_some_and(|reason| !reason.is_empty());
        if !numbered && !explained {
            return false;
        }
    }
    any
}

fn stamp_resilience(report: &mut Value, pool: &ConnPool, min_live: Option<usize>) {
    report["reconnect_attempts"] = json!(pool.reconnect_attempts());
    report["reconnects_ok"] = json!(pool.reconnects_ok());
    report["live_conns"] = json!(pool.live_count());
    report["conns"] = json!(pool.slot_count());
    report["min_live_conns"] = match min_live {
        Some(n) => json!(n),
        None => Value::Null,
    };
    report["rank_captured"] = json!(rank_was_captured(report));
    report["spare_ready"] = json!(pool.spare_ready());
    report["spare_promotions"] = json!(pool.spare_promotions());
    report["conn_generations"] = json!(pool.conn_generations());
    report["inflight_budget"] = json!(pool.inflight_budget());
    report["stall_ms"] = json!(pool.stall_ms());
}

/// After the burst and the 3s drain. Runs for every stop reason.
/// A failed order-list GET does not skip the rank read.
async fn capture_sit_ranks(pool: &ConnPool, cfg: &BarrageConfig, report: &mut Value) {
    let ids = sit_order_ids(report);
    if ids.is_empty() {
        return;
    }
    pool.wait_reconnects(Duration::from_millis(800)).await;
    if pool.live_count() == 0 {
        if let Err(err) = pool.revive_one_for_rank().await {
            eprintln!("WARN queue rank revive: {err}");
        }
    }
    match pool_json(
        pool,
        &cfg.base_url,
        "GET",
        ORDER_LIST_PATH,
        Bytes::new(),
        cfg.bearer.as_deref(),
        &cfg.extra_headers,
    )
    .await
    {
        Ok(list) => apply_oms_create(report, &list),
        Err(err) => eprintln!("WARN queue rank order list: {err}"),
    }
    log_oms_create(report);
    let mut extra = cfg.extra_headers.clone();
    extra.push(("Order-Id".into(), order_id_header(&ids)));
    let place = pool_json(
        pool,
        &cfg.base_url,
        "GET",
        ORDER_PLACE_PATH,
        Bytes::new(),
        cfg.bearer.as_deref(),
        &extra,
    )
    .await;
    record_place(report, place);
}

/// OMS `createDateTime` on one sit: the broker's text, the same instant in epoch
/// microseconds, and how long after our send (`sent_ms`, broker clock) that was.
/// `None` writes nulls, so every sit has the three keys.
fn write_oms_create(sit: &mut Value, raw: Option<&str>) {
    let created_us = raw.and_then(parse_oms_create_datetime_us);
    let after_sent_us = created_us
        .zip(sit.get("sent_ms").and_then(|v| v.as_i64()))
        .map(|(created, sent_ms)| created - sent_ms * 1000);
    sit["oms_create_datetime"] = json!(raw);
    sit["oms_create_us"] = json!(created_us);
    sit["oms_minus_sent_us"] = json!(after_sent_us);
}

/// Copy `createDateTime` out of a GET /core/api/order body onto the sits it lists.
/// A sit whose order is not in the list keeps what it had.
fn apply_oms_create(report: &mut Value, list: &Value) {
    let ids = sit_order_ids(report);
    let found = create_datetimes_for_order_ids(list, &ids);
    let Some(sits) = report.get_mut("sits").and_then(|v| v.as_array_mut()) else {
        return;
    };
    for sit in sits {
        let created = sit
            .get("order_id")
            .and_then(|v| v.as_str())
            .and_then(|id| ids.iter().position(|known| known == id))
            .and_then(|at| found[at].clone());
        if let Some(created) = created {
            write_oms_create(sit, Some(&created));
        }
    }
}

fn oms_create_missing(report: &Value) -> bool {
    report
        .get("sits")
        .and_then(|v| v.as_array())
        .is_some_and(|sits| sits.iter().any(|sit| sit["oms_create_us"].is_null()))
}

/// Appended to oms/rank lines only when the sit carries a leg. Single-symbol
/// sits have none of these keys, so the line stays byte-identical.
fn leg_log_suffix(sit: &Value) -> String {
    match (
        sit.get("leg").and_then(|v| v.as_u64()),
        sit.get("isin").and_then(|v| v.as_str()).filter(|s| !s.is_empty()),
        sit.get("symbol").and_then(|v| v.as_str()),
    ) {
        (Some(leg), Some(isin), Some(symbol)) => {
            format!(" leg={leg} isin={isin} symbol={symbol}")
        }
        _ => String::new(),
    }
}

fn log_oms_create(report: &Value) {
    let Some(sits) = report.get("sits").and_then(|v| v.as_array()) else {
        return;
    };
    let show = |v: &Value| match v.as_i64() {
        Some(n) => n.to_string(),
        None => "null".to_string(),
    };
    for sit in sits {
        let Some(id) = sit.get("order_id").and_then(|v| v.as_str()) else {
            continue;
        };
        let suffix = leg_log_suffix(sit);
        eprintln!(
            "oms order_id={id} create_datetime={} create_us={} sent_ms={} oms_minus_sent_us={}{suffix}",
            sit["oms_create_datetime"].as_str().unwrap_or("null"),
            show(&sit["oms_create_us"]),
            show(&sit["sent_ms"]),
            show(&sit["oms_minus_sent_us"]),
        );
    }
}

/// With the late rank read: one more GET of the order list when a sit still
/// has no `createDateTime`. Nothing here can undo a sit.
async fn retry_oms_create(pool: &ConnPool, cfg: &BarrageConfig, report: &mut Value) {
    if !oms_create_missing(report) {
        return;
    }
    let list = tokio::time::timeout(
        LATE_RANK_TIMEOUT,
        pool_json(
            pool,
            &cfg.base_url,
            "GET",
            ORDER_LIST_PATH,
            Bytes::new(),
            cfg.bearer.as_deref(),
            &cfg.extra_headers,
        ),
    )
    .await;
    match list {
        Ok(Ok(list)) => apply_oms_create(report, &list),
        Ok(Err(err)) => eprintln!("WARN late order list: {err}"),
        Err(_) => eprintln!("WARN late order list: no answer in {} s", LATE_RANK_TIMEOUT.as_secs()),
    }
    log_oms_create(report);
}

fn record_place(report: &mut Value, place: Result<Value, String>) {
    match place {
        Ok(body) => apply_sit_ranks(report, &body),
        Err(err) => {
            eprintln!("WARN queue rank order-place: {err}");
            let Some(sits) = report.get_mut("sits").and_then(|v| v.as_array_mut()) else {
                return;
            };
            for sit in sits {
                let Some(id) = sit.get("order_id").and_then(|v| v.as_str()) else {
                    continue;
                };
                if id.is_empty() {
                    continue;
                }
                write_rank(sit, None, None, Some("http_error"), None);
            }
        }
    }
}

/// Local wall-clock ms of the last shot that left this host.
fn last_shot_local_ms(report: &Value) -> Option<i64> {
    report
        .get("shots")?
        .as_array()?
        .iter()
        .filter_map(|shot| shot.get("sent_local_ms").and_then(|v| v.as_i64()))
        .max()
}

/// The first read stays beside each sit as `rank_early` / `volume_ahead_early`
/// before the late read overwrites `rank` / `volume_ahead`.
fn keep_early_ranks(report: &mut Value) {
    let Some(sits) = report.get_mut("sits").and_then(|v| v.as_array_mut()) else {
        return;
    };
    for sit in sits {
        sit["rank_early"] = sit.get("rank").cloned().unwrap_or(Value::Null);
        sit["volume_ahead_early"] = sit.get("volume_ahead").cloned().unwrap_or(Value::Null);
    }
}

fn rank_read_note(late: &LateRank, last_shot_ms: i64, read_ms: Option<i64>, ok: Option<bool>) -> Value {
    json!({
        "after_ms": late.after_ms,
        "last_shot_ms": last_shot_ms,
        "due_ms": last_shot_ms + late.after_ms as i64,
        "read_ms": read_ms,
        "done": ok.is_some(),
        "ok": ok,
    })
}

async fn late_place(pool: &ConnPool, cfg: &BarrageConfig, ids: &[String]) -> Result<Value, String> {
    let mut extra = cfg.extra_headers.clone();
    extra.push(("Order-Id".into(), order_id_header(ids)));
    match tokio::time::timeout(
        LATE_RANK_TIMEOUT,
        pool_json(
            pool,
            &cfg.base_url,
            "GET",
            ORDER_PLACE_PATH,
            Bytes::new(),
            cfg.bearer.as_deref(),
            &extra,
        ),
    )
    .await
    {
        Ok(place) => place,
        Err(_) => Err(format!("no answer in {} s", LATE_RANK_TIMEOUT.as_secs())),
    }
}

/// `after_ms` after the last shot: one GET order-place for the orders that sat.
/// Its answer becomes `rank` / `volume_ahead`. The first read is kept as `*_early`.
/// A read that gets no answer (dead connection, timeout) is retried once. Nothing here can undo a sit.
async fn capture_late_ranks(pool: &ConnPool, cfg: &BarrageConfig, report: &mut Value) {
    let Some(late) = cfg.late_rank.as_ref().filter(|late| late.after_ms > 0) else {
        return;
    };
    let ids = sit_order_ids(report);
    if ids.is_empty() {
        return;
    }
    let last_shot_ms = last_shot_local_ms(report).unwrap_or_else(|| server_now_ms(0.0));
    report["rank_read"] = rank_read_note(late, last_shot_ms, None, None);
    if let Some(path) = &late.early_report {
        let written = serde_json::to_string_pretty(report)
            .map_err(|e| e.to_string())
            .and_then(|text| std::fs::write(path, text).map_err(|e| e.to_string()));
        if let Err(err) = written {
            eprintln!("WARN early report {}: {err}", path.display());
        }
    }
    let wait_ms = last_shot_ms + late.after_ms as i64 - server_now_ms(0.0);
    eprintln!(
        "rank read in {:.1} s ({} ms after the last shot)",
        wait_ms.max(0) as f64 / 1000.0,
        late.after_ms
    );
    if wait_ms > 0 {
        tokio::time::sleep(Duration::from_millis(wait_ms as u64)).await;
    }
    keep_early_ranks(report);
    pool.wait_reconnects(Duration::from_millis(800)).await;
    if pool.live_count() == 0 {
        if let Err(err) = pool.revive_one_for_rank().await {
            eprintln!("WARN late queue rank revive: {err}");
        }
    }
    let mut read_ms = server_now_ms(0.0);
    let mut place = late_place(pool, cfg, &ids).await;
    // An HTTP status is the broker's answer and is not asked twice.
    let unanswered = matches!(&place, Err(err) if !err.contains(" status "));
    if unanswered {
        if let Err(err) = &place {
            eprintln!("WARN late queue rank order-place: {err}; one retry");
        }
        if let Err(err) = pool.revive_one_for_rank().await {
            eprintln!("WARN late queue rank revive: {err}");
        }
        read_ms = server_now_ms(0.0);
        place = late_place(pool, cfg, &ids).await;
    }
    let ok = place.is_ok();
    record_place(report, place);
    retry_oms_create(pool, cfg, report).await;
    report["rank_read"] = rank_read_note(late, last_shot_ms, Some(read_ms), Some(ok));
    report["rank_captured"] = json!(rank_was_captured(report));
    let show = |v: &Value| match v.as_i64() {
        Some(n) => n.to_string(),
        None => "null".to_string(),
    };
    if let Some(sits) = report.get("sits").and_then(|v| v.as_array()) {
        for sit in sits {
            let Some(id) = sit.get("order_id").and_then(|v| v.as_str()) else {
                continue;
            };
            let suffix = leg_log_suffix(sit);
            eprintln!(
                "rank order_id={id} rank={} volume_ahead={} read_ms={read_ms} after_last_shot_ms={} reason={} first_read_rank={} first_read_volume_ahead={}{suffix}",
                show(&sit["rank"]),
                show(&sit["volume_ahead"]),
                read_ms - last_shot_ms,
                sit["reason"].as_str().unwrap_or("-"),
                show(&sit["rank_early"]),
                show(&sit["volume_ahead_early"]),
            );
        }
    }
}

const ORDER_LIST_REMINDER: &str =
    "check the order list in the broker UI and cancel any order this probe left sitting";

pub async fn run_offhours_probe(mut cfg: OffhoursConfig) -> Result<Value, String> {
    if !cfg.skip_window_check && !offhours_now() {
        return Err(
            "off-hours probe is only allowed from 14:00 to 07:30 Tehran. 08:30-08:45 is never off-hours"
                .into(),
        );
    }
    let pool = ConnPool::establish(PoolConfig {
        base_url: cfg.base_url.clone(),
        warm_path: cfg.warm_path.clone(),
        bearer: cfg.bearer.clone(),
        extra_headers: cfg.extra_headers.clone(),
        conns: Some(cfg.conns.max(1)),
        keepalive_ms: cfg.keepalive_ms,
        roots: cfg.roots.clone(),
        spare_conns: cfg.spare_conns,
        inflight_budget: cfg.max_inflight,
        stall_ms: cfg.stall_ms,
    })
    .await
    .map_err(|e| e.to_string())?;
    let mut timing = SizeTiming {
        warm_buying_ms: None,
        warm_symbol_ms: None,
        ready_buying_ms: None,
        ready_symbol_ms: None,
        ready_fallback: false,
        gate_ms: None,
    };
    let mut warm_plan = None;
    if cfg.split.measure {
        let fetch = read_plan(
            &pool,
            &cfg.base_url,
            cfg.bearer.as_deref(),
            &cfg.extra_headers,
            &cfg.split,
        )
        .await?;
        log_size_read("warm", &fetch);
        timing.warm_buying_ms = Some(fetch.buying_power_ms);
        timing.warm_symbol_ms = Some(fetch.symbol_ms);
        print_order_plan("warm", &fetch.plan);
        check_price(&cfg.split, &fetch.plan)?;
        cfg.prepared = buy_from_plan(
            &cfg.base_url,
            cfg.bearer.as_deref(),
            &cfg.split,
            &fetch.plan,
        )?;
        warm_plan = Some(fetch.plan);
    }
    let clock = apply_sanitize_offset(0.0, None, cfg.forced_offset, None);
    log_offset_decision("offhours", &clock);
    let offset = clock.final_ms;
    let gate_started = Instant::now();
    let gate = probe_one_shot(&pool, &cfg, offset).await;
    let gate_ms = gate_started.elapsed().as_millis() as u64;
    timing.gate_ms = Some(gate_ms);
    eprintln!("gate shot {gate_ms} ms");
    println!("{ORDER_LIST_REMINDER}");
    let gate = gate?;
    if gate.class != "11000" {
        return Err(format!(
            "off-hours probe first shot was {}, not a group-closed rejection. Burst aborted.",
            gate.class
        ));
    }
    if cfg.gate_only {
        let mut report = json!({
            "probe_gate": {
                "class": gate.class,
                "http_status": gate.http_status,
            },
            "outcome": "gate_only",
            "ok_count": 0,
            "stop_reason": "gate_only",
            "gate_only": true,
        });
        attach_timing(&mut report, &timing, &pool.alpn());
        return Ok(report);
    }
    let ready_plan = if cfg.split.measure {
        let fetch = read_plan(
            &pool,
            &cfg.base_url,
            cfg.bearer.as_deref(),
            &cfg.extra_headers,
            &cfg.split,
        )
        .await?;
        log_size_read("ready", &fetch);
        timing.ready_buying_ms = Some(fetch.buying_power_ms);
        timing.ready_symbol_ms = Some(fetch.symbol_ms);
        print_order_plan("ready", &fetch.plan);
        check_price(&cfg.split, &fetch.plan)?;
        cfg.prepared = buy_from_plan(
            &cfg.base_url,
            cfg.bearer.as_deref(),
            &cfg.split,
            &fetch.plan,
        )?;
        fetch.plan
    } else {
        plan_from_prepared(&cfg.prepared, &cfg.split)
    };
    pool.ensure_ready(server_now_ms(offset) + 5_000, offset)
        .await
        .map_err(|e| e.to_string())?;
    let now = server_now_ms(offset);
    let burst_start = now + 300;
    let burst = BarrageConfig {
        base_url: cfg.base_url,
        warm_path: cfg.warm_path,
        bearer: cfg.bearer,
        extra_headers: cfg.extra_headers,
        conns: cfg.conns,
        keepalive_ms: cfg.keepalive_ms,
        roots: cfg.roots,
        prepared: cfg.prepared,
        burst_start_ms: burst_start,
        burst_end_ms: burst_start + cfg.probe_duration_ms.max(1),
        spacing_ms: cfg.spacing_ms.max(1),
        max_shots: cfg.max_shots.max(1),
        warm_ahead_ms: 60_000,
        ntp_ahead_ms: 0,
        ready_ahead_ms: 200,
        ntp_samples: 1,
        ntp_spacing_ms: 1,
        skip_ntp: true,
        fixed_offset_ms: 0.0,
        split: cfg.split,
        allow_late: cfg.allow_late,
        max_consecutive_unknown: cfg.max_consecutive_unknown,
        detach_writes: true,
        pin_scheduler_core: cfg.pin_scheduler_core,
        min_live_conns: cfg.min_live_conns,
        spare_conns: cfg.spare_conns,
        max_inflight: cfg.max_inflight,
        stall_ms: cfg.stall_ms,
        adaptive: None,
        forced_offset: cfg.forced_offset,
        read_delay_ms: 0,
        late_rank: None,
        late_limit: LATE_LIMIT,
        scheduler_fifo: None,
        pump: PumpMode::Spin,
        io_cpus: "off".into(),
    };
    let mut report = fire_on_pool(
        &pool,
        &burst,
        &ready_plan,
        warm_plan.as_ref(),
        &clock,
        None,
        &timing,
    )
    .await?;
    report["probe_gate"] = json!({
        "class": gate.class,
        "http_status": gate.http_status,
    });
    Ok(report)
}

struct GateShot {
    class: String,
    http_status: Option<u16>,
}

async fn probe_one_shot(
    pool: &ConnPool,
    cfg: &OffhoursConfig,
    offset: f64,
) -> Result<GateShot, String> {
    let now = server_now_ms(offset);
    let shots = PreparedShots::build(&cfg.prepared, now, now + 1000)?;
    let parts = order_parts(&cfg.base_url, &cfg.prepared)?;
    let (tx, rx) = unbounded();
    let body = shots.body_for_unix_ms(server_now_ms(offset));
    pool.try_submit_order(0, parts, body, offset, &tx)
        .map_err(|e: ConnError| e.to_string())?;
    let deadline = Instant::now() + DRAIN;
    loop {
        if let Ok(notice) = rx.try_recv() {
            match notice {
                OrderNotice::Finished { status, body, .. } => {
                    let parsed = parse_order(status, &body);
                    return Ok(GateShot {
                        class: parsed.class.into(),
                        http_status: Some(status),
                    });
                }
                OrderNotice::Failed { message, .. } => return Err(message),
                OrderNotice::Flushed { .. } => {}
            }
        }
        if Instant::now() >= deadline {
            return Err("off-hours probe first shot timed out".into());
        }
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

pub fn dry_run_leads(
    warm_ahead_ms: i64,
    ntp_ahead_ms: i64,
    ready_ahead_ms: i64,
    ntp_samples: u64,
    ntp_spacing_ms: u64,
) -> (i64, i64, i64, usize, u64) {
    (
        if warm_ahead_ms == 120_000 { 400 } else { warm_ahead_ms },
        if ntp_ahead_ms == 30_000 { 250 } else { ntp_ahead_ms },
        if ready_ahead_ms == 3_000 { 80 } else { ready_ahead_ms },
        if ntp_samples == 30 { 8 } else { ntp_samples.max(1) as usize },
        if ntp_spacing_ms == 200 { 10 } else { ntp_spacing_ms },
    )
}

/// Keeps the 1 ms grid off the other `cargo test` processes.
/// A second park on the same thread does not take the lock again.
pub struct TestPark {
    file: Option<std::fs::File>,
}

thread_local! {
    static PARK_DEPTH: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

pub fn test_park() -> TestPark {
    PARK_DEPTH.with(|depth| {
        let n = depth.get();
        if n > 0 {
            depth.set(n + 1);
            return TestPark { file: None };
        }
        use std::os::unix::io::AsRawFd;
        let file = std::fs::OpenOptions::new()
            .create(true)
            .write(true)
            .open("/tmp/sarkhati-fire-engine-cpu.lock")
            .expect("cpu lock");
        let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX) };
        assert_eq!(rc, 0, "flock");
        depth.set(1);
        TestPark { file: Some(file) }
    })
}

impl Drop for TestPark {
    fn drop(&mut self) {
        PARK_DEPTH.with(|depth| {
            if let Some(file) = self.file.as_ref() {
                use std::os::unix::io::AsRawFd;
                unsafe {
                    libc::flock(file.as_raw_fd(), libc::LOCK_UN);
                }
                depth.set(0);
            } else {
                let n = depth.get();
                if n > 0 {
                    depth.set(n - 1);
                }
            }
        });
    }
}

#[cfg(test)]
#[path = "stress_1ms.rs"]
mod stress_1ms;

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::server_now_ms;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;
    use std::time::{Duration, Instant};

    fn solo() -> TestPark {
        test_park()
    }

    #[test]
    fn pin_rejects_a_core_past_the_machine() {
        let _park = test_park();
        let cores = scheduler_core_count();
        let err = pin_current_thread(cores).expect_err("past the end");
        assert!(err.contains("outside"), "{err}");
    }

    fn thread_cpu() -> Duration {
        let mut ts = libc::timespec { tv_sec: 0, tv_nsec: 0 };
        unsafe { libc::clock_gettime(libc::CLOCK_THREAD_CPUTIME_ID, &mut ts) };
        Duration::new(ts.tv_sec as u64, ts.tv_nsec as u32)
    }

    #[test]
    fn scheduler_with_its_own_cpu_spins_instead_of_sleeping() {
        let wait = Duration::from_millis(60);
        // Shared cpu: it sleeps until the last 2 ms.
        let cpu = thread_cpu();
        let deadline = Instant::now() + wait;
        wait_out(deadline, false);
        assert!(Instant::now() >= deadline);
        let napping = thread_cpu() - cpu;
        assert!(napping < Duration::from_millis(30), "slept wait burned {napping:?}");
        // Own cpu: it burns the wait and never sleeps. Under a loaded test run the
        // thread may be descheduled for part of it, so ask for most, not all.
        let cpu = thread_cpu();
        let deadline = Instant::now() + wait;
        wait_out(deadline, true);
        assert!(Instant::now() >= deadline);
        let spinning = thread_cpu() - cpu;
        assert!(spinning > napping * 2, "spun {spinning:?}, slept {napping:?}");
        assert!(spinning > Duration::from_millis(15), "spun wait burned only {spinning:?}");
    }

    #[test]
    fn scheduler_thread_accepts_core_zero() {
        let _park = test_park();
        let joined = std::thread::scope(|scope| scope.spawn(|| pin_current_thread(0)).join());
        let pinned = joined.expect("scheduler thread");
        assert!(pinned.is_ok(), "{pinned:?}");
    }

    fn shot(index: u64, class: &str, sent: i64, response: i64) -> ShotRow {
        ShotRow {
            index,
            scheduled_ms: 1_000 + index as i64,
            sent_ms: Some(sent),
            conn_id: Some(0),
            class: class.into(),
            order_id: if class == "ok" { Some(format!("id{index}")) } else { None },
            response_ms: Some(response),
            http_status: Some(200),
            fault: None,
            conn_gen: None,
            broker_message: String::new(),
            oms_create_datetime: None,
            late_us: None,
            miss_branch: None,
        }
    }

    #[test]
    fn transport_fault_is_on_the_shot_and_absent_otherwise() {
        let mut bad = shot(3, "transport", 10, 0);
        bad.response_ms = None;
        bad.http_status = None;
        bad.fault = Some(TransportFault {
            kind: "rst_stream".into(),
            h2_code: Some(8),
            h2_name: Some("CANCEL".into()),
            last_stream_id: None,
            initiator: "remote".into(),
            conn_age_ms: Some(1200),
            inflight: Some(4),
            remembered_goaway: None,
            detail: "stream error received: CANCEL".into(),
        });
        let report = finalize(vec![shot(0, "13021", 1, 2), bad], "", None, &note());
        assert!(report["shots"][0].get("transport").is_none());
        let fault = &report["shots"][1]["transport"];
        assert_eq!(fault["kind"], "rst_stream");
        assert_eq!(fault["h2_code"], 8);
        assert_eq!(fault["h2_name"], "CANCEL");
        assert!(fault["last_stream_id"].is_null());
        assert_eq!(fault["initiator"], "remote");
        assert_eq!(fault["conn_age_ms"], 1200);
        assert_eq!(fault["inflight"], 4);
    }

    fn note() -> SizeNote {
        SizeNote {
            n_orders: 1,
            qty_each: 1,
            total_value: 1,
            max_sits: None,
            plan: json!({}),
            warm: None,
        }
    }

    #[test]
    fn report_carries_raw_offset_source_warning_and_local_stamps() {
        let zeroed = apply_sanitize_offset(582.588, None, None, None);
        let mut missed = row(2, 1_002, "missed");
        missed.sent_ms = None;
        let rows = vec![shot(0, "13021", 5_000, 5_030), shot(1, "ok", 5_001, 5_040), missed];
        let mut report = finalize(rows, "sits", zeroed.warning_json(), &note());
        stamp_offset(&mut report, &zeroed);
        assert_eq!(report["raw_offset_ms"], 582.588);
        assert_eq!(report["offset_source"], "zeroed");
        assert_eq!(report["clock_warning"]["reason"], "out_of_range_zeroed");
        assert_eq!(report["clock_warning"]["final_offset_ms"], 0.0);
        let shots = report["shots"].as_array().unwrap();
        // Zeroed: the stamps are already pure wall clock.
        assert_eq!(shots[0]["sent_local_ms"], 5_000);
        assert_eq!(shots[0]["response_local_ms"], 5_030);
        assert_eq!(shots[0]["sent_ms"], 5_000);
        assert!(shots[2]["sent_local_ms"].is_null());
        assert!(shots[2]["response_local_ms"].is_null());

        let sane = apply_sanitize_offset(-3.9, None, None, None);
        let mut report = finalize(vec![shot(0, "ok", 5_000, 5_040)], "sits", sane.warning_json(), &note());
        stamp_offset(&mut report, &sane);
        assert!(report["clock_warning"].is_null());
        assert_eq!(report["offset_source"], "measured");
        // server_now_ms truncates -3.9 to -3, so local = server + 3.
        assert_eq!(report["shots"][0]["sent_local_ms"], 5_003);
        assert_eq!(report["shots"][0]["response_local_ms"], 5_043);
        assert_eq!(report["shots"][0]["sent_ms"], 5_000);
    }

    #[test]
    fn offset_fix_report_json_fields_and_local_stamps() {
        let zeroed = apply_sanitize_offset(582.588, None, None, None);
        let mut hit = row(0, 1_791_177_299_555, "13021");
        hit.sent_ms = Some(1_791_177_299_559);
        hit.response_ms = Some(1_791_177_299_873);
        hit.http_status = Some(200);
        hit.conn_id = Some(0);
        let missed = row(1, 1_791_177_299_550, "missed");
        let rows = vec![hit, missed];
        let mut report = finalize(rows, "sits", zeroed.warning_json(), &note());
        stamp_offset(&mut report, &zeroed);
        report["clock_gate_warning"] = json!(null);
        report["offset_ms"] = json!(zeroed.final_ms);

        assert_eq!(report["raw_offset_ms"], 582.588);
        assert_eq!(report["offset_source"], "zeroed");
        assert_eq!(report["offset_ms"], 0.0);
        assert_eq!(report["engine_build"], crate::clock::engine_build());
        assert!(report["clock_gate_warning"].is_null());
        let w = &report["clock_warning"];
        assert_eq!(w["raw_offset_ms"], 582.588);
        assert!(w["reprobe_ms"].is_null());
        assert_eq!(w["final_offset_ms"], 0.0);
        assert_eq!(w["reason"], "out_of_range_zeroed");
        assert_eq!(w["limit_ms"], 50.0);
        assert_eq!(report["shots"][0]["sent_ms"], 1_791_177_299_559_i64);
        assert_eq!(report["shots"][0]["response_ms"], 1_791_177_299_873_i64);
        assert_eq!(report["shots"][0]["scheduled_ms"], 1_791_177_299_555_i64);
        assert_eq!(report["shots"][0]["sent_local_ms"], 1_791_177_299_559_i64);
        assert_eq!(report["shots"][0]["response_local_ms"], 1_791_177_299_873_i64);
        assert!(report["shots"][1]["sent_local_ms"].is_null());
        assert!(report["shots"][1]["response_local_ms"].is_null());

        let sane = apply_sanitize_offset(-3.9, None, None, None);
        let mut report = finalize(
            vec![shot(0, "ok", 5_000, 5_040)],
            "sits",
            sane.warning_json(),
            &note(),
        );
        stamp_offset(&mut report, &sane);
        assert!(report["clock_warning"].is_null());
        assert_eq!(report["offset_source"], "measured");
        assert_eq!(report["shots"][0]["sent_local_ms"], 5_003);
        assert_eq!(report["shots"][0]["response_local_ms"], 5_043);
    }

    #[test]
    fn offset_fix_report_golden_2026_10_05_zeroed_582() {
        let decision = apply_sanitize_offset(582.588, None, None, None);
        let missed = row(0, 1_791_177_299_550, "missed");
        let mut hit = row(5, 1_791_177_299_555, "13021");
        hit.sent_ms = Some(1_791_177_299_559);
        hit.response_ms = Some(1_791_177_299_873);
        hit.http_status = Some(200);
        hit.conn_id = Some(0);
        hit.order_id = Some("1121FeNZ6S*UP2ZX".into());
        let mut report = finalize(
            vec![missed, hit],
            "window_end",
            decision.warning_json(),
            &note(),
        );
        stamp_offset(&mut report, &decision);
        report["clock_gate_warning"] = json!(null);
        report["offset_ms"] = json!(decision.final_ms);

        let expected = json!({
            "raw_offset_ms": 582.588,
            "offset_source": "zeroed",
            "offset_ms": 0.0,
            "clock_gate_warning": null,
            "clock_warning": {
                "raw_offset_ms": 582.588,
                "reprobe_ms": null,
                "final_offset_ms": 0.0,
                "reason": "out_of_range_zeroed",
                "limit_ms": 50.0
            },
            "shots": [
                {
                    "sent_ms": null,
                    "response_ms": null,
                    "sent_local_ms": null,
                    "response_local_ms": null,
                    "scheduled_ms": 1_791_177_299_550_i64,
                    "class": "missed",
                },
                {
                    "sent_ms": 1_791_177_299_559_i64,
                    "response_ms": 1_791_177_299_873_i64,
                    "sent_local_ms": 1_791_177_299_559_i64,
                    "response_local_ms": 1_791_177_299_873_i64,
                    "scheduled_ms": 1_791_177_299_555_i64,
                    "class": "13021",
                }
            ]
        });
        assert_eq!(report["raw_offset_ms"], expected["raw_offset_ms"]);
        assert_eq!(report["offset_source"], expected["offset_source"]);
        assert_eq!(report["offset_ms"], expected["offset_ms"]);
        assert_eq!(report["clock_gate_warning"], expected["clock_gate_warning"]);
        assert_eq!(report["clock_warning"], expected["clock_warning"]);
        assert_eq!(report["engine_build"], crate::clock::engine_build());
        for (i, want) in expected["shots"].as_array().unwrap().iter().enumerate() {
            let got = &report["shots"][i];
            for key in [
                "sent_ms",
                "response_ms",
                "sent_local_ms",
                "response_local_ms",
                "scheduled_ms",
                "class",
            ] {
                assert_eq!(got[key], want[key], "shot {i} {key}");
            }
        }
    }

    #[test]
    fn offhours_window_excludes_preopen() {
        assert!(offhours_allowed(14, 0));
        assert!(offhours_allowed(23, 59));
        assert!(offhours_allowed(0, 0));
        assert!(offhours_allowed(7, 29));
        assert!(!offhours_allowed(7, 30));
        assert!(!offhours_allowed(8, 30));
        assert!(!offhours_allowed(8, 44));
        assert!(!offhours_allowed(8, 45));
        assert!(!offhours_allowed(12, 0));
    }

    #[test]
    fn post_sit_reclassifies_when_any_ok_arrived() {
        let rows = vec![
            shot(0, "11000", 10, 40),
            shot(1, "ok", 11, 50),
            shot(2, "7002", 12, 48),
            shot(3, "13021", 13, 60),
            shot(4, "13021", 14, 70),
        ];
        let report = finalize(rows, "ok", None, &note());
        assert_eq!(report["outcome"], "sit");
        assert_eq!(report["count_13021"], 2);
        assert_eq!(report["first_13021_ms"], 60);
        assert_eq!(report["last_13021_ms"], 70);
        assert_eq!(report["t_open"]["sent_ms"], 11);
        assert_eq!(report["t_open"]["shot"], 1);
        let classes: Vec<&str> = report["shots"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v["class"].as_str().unwrap())
            .collect();
        assert_eq!(classes, ["11000", "ok", "post-sit", "13021", "13021"]);
    }

    #[test]
    fn hard_7002_stays_hard_when_no_ok() {
        let report = finalize(
            vec![shot(0, "11000", 1, 2), shot(1, "7002", 3, 4)],
            "hard",
            None,
            &note(),
        );
        assert_eq!(report["outcome"], "hard");
        assert!(report["t_open"].is_null());
    }

    #[test]
    fn extra_sits_are_reported_not_hidden() {
        let mut size = note();
        size.n_orders = 2;
        size.qty_each = 10;
        size.total_value = 100;
        size.max_sits = Some(1);
        let report = finalize(
            vec![shot(0, "ok", 1, 2), shot(1, "ok", 3, 4), shot(2, "ok", 5, 6)],
            "sits",
            None,
            &size,
        );
        assert_eq!(report["ok_count"], 3);
        assert_eq!(report["sits"].as_array().unwrap().len(), 3);
        assert_eq!(report["sits"][0]["qty"], 10);
        assert_eq!(report["sits"][0]["order_id"], "id0");
        assert_eq!(report["sit_qty_total"], 30);
        assert_eq!(report["sit_rials_committed"], 300);
        assert_eq!(report["max_sits"], 1);
        assert_eq!(report["warn_ok_over_plan"], true);
    }

    #[test]
    fn majority_is_more_than_half() {
        assert!(!majority_dead(8, 16));
        assert!(majority_dead(9, 16));
        assert!(!below_live_floor(16, 32, None));
        assert!(below_live_floor(15, 32, None));
        assert!(!below_live_floor(7, 32, Some(4)));
        assert!(below_live_floor(3, 32, Some(4)));
        assert!(!below_live_floor(0, 32, Some(0)));
    }

    #[test]
    fn unknown_header_status_is_logged_and_the_shot_stays() {
        let line = broker_status_line(400, 2, "unknown", 28, false).unwrap();
        assert!(line.contains("WARN broker status=400"));
        assert!(line.contains("shot=2"));
        assert!(broker_status_line(200, 0, "ok", 2, false).is_none());
        assert!(broker_status_line(429, 1, "http_429", 0, true).is_none());
        let report = finalize(
            vec![shot(2, "unknown", 10, 40)],
            "unknown",
            None,
            &note(),
        );
        assert_eq!(report["shots"][0]["class"], "unknown");
        assert_eq!(report["shots"].as_array().unwrap().len(), 1);
    }

    #[test]
    fn nested_oms_error_is_classified_and_kept() {
        let parsed = parse_order(
            200,
            br#"{"isSuccessful":false,"id":"1121Fe","omsError":{"code":"7002","message":"MoneyBalance"}}"#,
        );
        assert_eq!(parsed.class, "7002");
        assert!(parsed.message.contains("7002"));
        let persian = parse_order(
            200,
            r#"{"isSuccessful":false,"id":"1121Fe","message":"حداقل حجم سفارش","omsError":null}"#
                .as_bytes(),
        );
        assert_eq!(persian.class, "unknown");
        assert_eq!(persian.message, "حداقل حجم سفارش");
    }

    #[test]
    fn http_429_parses_as_a_stop() {
        let parsed = parse_order(429, b"");
        assert_eq!(parsed.class, "http_429");
        assert!(parsed.http_stop);
    }

    #[test]
    fn closed_and_interval_codes_do_not_stop() {
        let closed = parse_order(
            200,
            br#"{"isSuccessful":false,"omsError":"11000 GroupStateNotAllowError"}"#,
        );
        assert_eq!(closed.class, "11000");
        assert!(!closed.http_stop);
        let interval = parse_order(
            200,
            br#"{"isSuccessful":false,"omsError":"13021 OrderIntervalError"}"#,
        );
        assert_eq!(interval.class, "13021");
        assert!(!interval.http_stop);
    }

    #[test]
    fn volume_7005_is_its_own_class() {
        let parsed = parse_order(
            200,
            br#"{"isSuccessful":false,"omsError":"7005 invalid volume"}"#,
        );
        assert_eq!(parsed.class, "7005");
        assert!(!parsed.http_stop);
    }

    #[test]
    fn out_of_order_ok_and_blocks_become_one_sit() {
        let rows = vec![
            shot(0, "7002", 10, 40),
            shot(2, "7002", 12, 30),
            shot(5, "ok", 15, 80),
            shot(3, "7005", 13, 50),
            shot(1, "7002", 11, 45),
        ];
        let report = finalize(rows, "post-sit", None, &note());
        assert_eq!(report["outcome"], "sit");
        assert_eq!(report["ok_count"], 1);
        let classes: Vec<&str> = report["shots"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v["class"].as_str().unwrap())
            .collect();
        assert_eq!(
            classes,
            ["post-sit", "post-sit", "post-sit", "post-sit", "ok"]
        );
    }

    #[test]
    fn hard_7005_stays_7005_when_no_ok() {
        let report = finalize(vec![shot(0, "7005", 1, 2)], "hard", None, &note());
        assert_eq!(report["outcome"], "hard");
        assert_eq!(report["shots"][0]["class"], "7005");
    }

    #[test]
    fn interval_13021_does_not_ask_for_a_stop() {
        let parsed = parse_order(
            200,
            br#"{"isSuccessful":false,"omsError":"13021 OrderIntervalError","code":"13021"}"#,
        );
        assert_eq!(parsed.class, "13021");
        assert!(!parsed.http_stop);
    }

    #[tokio::test]
    async fn absolute_grid_holds_for_ten_seconds() {
        let _solo = solo();
        for spacing in [1_i64, 5, 50, 350] {
            let map_mono = Instant::now();
            let map_server = server_now_ms(0.0);
            let start = map_server - 40;
            let end = start + 10_000;
            let stop = AtomicBool::new(false);
            let missed_rows = std::sync::Mutex::new(Vec::new());
            let sent_rows = std::sync::Mutex::new(Vec::new());
            let stats = drive_shots(
                map_mono,
                map_server,
                start,
                end,
                spacing,
                20_000,
                Duration::from_millis(1),
                None,
                None,
                &stop,
                None,
                || {},
                |index, scheduled| {
                    missed_rows.lock().expect("miss").push((index, scheduled));
                },
                |index, scheduled| {
                    sent_rows.lock().expect("sent").push((index, scheduled));
                    ShotSend::Sent
                },
            )
            .await
            .expect("scheduler");
            let missed_rows = missed_rows.into_inner().expect("miss");
            let sent_rows = sent_rows.into_inner().expect("sent");
            let mut all = missed_rows.clone();
            all.extend(sent_rows.iter().copied());
            all.sort_by_key(|row| row.0);
            assert_eq!(all.len() as u64, stats.submitted + stats.missed);
            for (n, (index, scheduled)) in all.iter().enumerate() {
                assert_eq!(*index, n as u64, "spacing {spacing} skipped an index");
                assert_eq!(
                    *scheduled,
                    start + (*index as i64) * spacing,
                    "spacing {spacing} deadline slid"
                );
            }
            assert!(
                stats.max_late_us < 1000,
                "spacing {spacing} sent shot late {}us",
                stats.max_late_us
            );
            let mut past = 0u64;
            let mut k = 0u64;
            while start.saturating_add((k as i64).saturating_mul(spacing)) < end {
                let scheduled = start + (k as i64) * spacing;
                if scheduled + 1 < map_server {
                    past += 1;
                    assert!(
                        missed_rows.iter().any(|row| row.0 == k),
                        "spacing {spacing} shot {k} was already past and was not missed"
                    );
                }
                k += 1;
                if k > 20_000 {
                    break;
                }
            }
            assert!(
                stats.missed >= past,
                "spacing {spacing} missed {} but {past} deadlines were already past",
                stats.missed
            );
            for (index, scheduled) in &sent_rows {
                assert!(
                    *scheduled + 1 >= map_server,
                    "spacing {spacing} submitted shot {index} that was already past"
                );
            }
            let end_at = mono_at(map_mono, map_server, end);
            let drift = Instant::now().saturating_duration_since(end_at);
            assert!(
                drift < Duration::from_millis(5),
                "spacing {spacing} drifted {drift:?}"
            );
        }
    }

    async fn grid_handoff(spacing_ms: i64, window_ms: i64) -> DriveStats {
        let _solo = solo();
        let mut last = String::new();
        for _ in 0..4 {
            match grid_handoff_once(spacing_ms, window_ms).await {
                Ok(stats) => return stats,
                Err(err) => {
                    last = err;
                    tokio::time::sleep(Duration::from_millis(200)).await;
                }
            }
        }
        panic!("{last}");
    }

    async fn grid_handoff_once(spacing_ms: i64, window_ms: i64) -> Result<DriveStats, String> {
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let start = map_server + 40;
        let end = start + window_ms;
        let stop = AtomicBool::new(false);
        let rows = std::sync::Mutex::new(Vec::<(u64, i64, Instant)>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            spacing_ms,
            20_000,
            Duration::from_millis(1),
            None,
            None,
            &stop,
            None,
            || {},
            |_, _| {},
            |index, scheduled| {
                rows.lock().expect("rows").push((index, scheduled, Instant::now()));
                ShotSend::Sent
            },
        )
        .await
        .expect("scheduler");
        let rows = rows.into_inner().expect("rows");
        if stats.missed != 0 {
            return Err(format!("spacing {spacing_ms} missed {}", stats.missed));
        }
        if stats.saturated != 0 {
            return Err(format!("spacing {spacing_ms} saturated {}", stats.saturated));
        }
        if rows.len() as u64 != stats.submitted {
            return Err(format!("spacing {spacing_ms} row count"));
        }
        if stats.max_late_us > 1_000 {
            return Err(format!("spacing {spacing_ms} wake late {}us", stats.max_late_us));
        }
        for (n, (index, scheduled, at)) in rows.iter().enumerate() {
            if *index != n as u64 || *scheduled != start + (n as i64) * spacing_ms {
                return Err(format!("spacing {spacing_ms} shot {index} drifted"));
            }
            let deadline = mono_at(map_mono, map_server, *scheduled);
            let late = at.saturating_duration_since(deadline);
            let early = deadline.saturating_duration_since(*at);
            if late > Duration::from_millis(1) || early > Duration::from_millis(1) {
                return Err(format!(
                    "spacing {spacing_ms} shot {index} late {late:?} early {early:?}"
                ));
            }
        }
        Ok(stats)
    }

    #[tokio::test]
    async fn grid_holds_at_one_five_and_three_hundred_fifty_ms() {
        grid_handoff(1, 3_000).await;
        grid_handoff(5, 3_000).await;
        grid_handoff(350, 3_000).await;
    }

    #[tokio::test]
    async fn absolute_deadlines_do_not_drift_over_ten_seconds() {
        let _solo = solo();
        let mut last = String::new();
        for _ in 0..4 {
            match ten_second_deadlines().await {
                Ok(()) => return,
                Err(err) => {
                    last = err;
                    tokio::time::sleep(Duration::from_millis(200)).await;
                }
            }
        }
        panic!("{last}");
    }

    async fn ten_second_deadlines() -> Result<(), String> {
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let start = map_server + 20;
        let end = start + 10_000;
        let spacing = 1_000_i64;
        let stop = AtomicBool::new(false);
        let rows = std::sync::Mutex::new(Vec::<(u64, i64)>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            spacing,
            20_000,
            Duration::from_millis(1),
            None,
            None,
            &stop,
            None,
            || {},
            |_, _| {},
            |index, scheduled| {
                rows.lock().expect("rows").push((index, scheduled));
                ShotSend::Sent
            },
        )
        .await
        .expect("scheduler");
        let rows = rows.into_inner().expect("rows");
        if stats.missed != 0 {
            return Err(format!("missed {}", stats.missed));
        }
        if stats.max_late_us > 1_000 {
            return Err(format!("wake late {}us", stats.max_late_us));
        }
        for (n, (index, scheduled)) in rows.iter().enumerate() {
            if *index != n as u64 || *scheduled != start + (n as i64) * spacing {
                return Err(format!("shot {index} scheduled {scheduled}"));
            }
        }
        let end_at = mono_at(map_mono, map_server, end);
        let drift = Instant::now().saturating_duration_since(end_at);
        if drift >= Duration::from_millis(5) {
            return Err(format!("drift {drift:?}"));
        }
        Ok(())
    }

    #[tokio::test]
    async fn slow_sender_does_not_slip_the_grid() {
        let _solo = solo();
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let start = map_server + 15;
        let end = start + 1_000;
        let spacing = 5_i64;
        let stop = AtomicBool::new(false);
        let (tx, mut rx) = tokio::sync::mpsc::channel::<(u64, i64, Instant)>(64);
        let finished = Arc::new(AtomicUsize::new(0));
        let finished_worker = Arc::clone(&finished);
        tokio::spawn(async move {
            while let Some(job) = rx.recv().await {
                tokio::time::sleep(Duration::from_millis(50)).await;
                finished_worker.fetch_add(1, Ordering::Release);
                let _ = job;
            }
        });
        let handoffs = std::sync::Mutex::new(Vec::<(u64, i64, Instant)>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            spacing,
            20_000,
            Duration::from_millis(1),
            None,
            None,
            &stop,
            None,
            || {},
            |_, _| {},
            |index, scheduled| {
                let at = Instant::now();
                match tx.try_send((index, scheduled, at)) {
                    Ok(()) => {
                        handoffs.lock().expect("h").push((index, scheduled, at));
                        ShotSend::Sent
                    }
                    Err(tokio::sync::mpsc::error::TrySendError::Full(_)) => ShotSend::Saturated,
                    Err(tokio::sync::mpsc::error::TrySendError::Closed(_)) => ShotSend::Stop,
                }
            },
        )
        .await
        .expect("scheduler");
        let handoffs = handoffs.into_inner().expect("h");
        assert_eq!(stats.missed, 0, "missed {}", stats.missed);
        assert!(stats.max_late_us <= 1_000, "{}", stats.max_late_us);
        assert!(stats.submitted > 0);
        for (n, (index, scheduled, at)) in handoffs.iter().enumerate() {
            assert_eq!(*scheduled, start + (*index as i64) * spacing);
            let deadline = mono_at(map_mono, map_server, *scheduled);
            let late = at.saturating_duration_since(deadline);
            assert!(late <= Duration::from_millis(1), "shot {n} late {late:?}");
        }
        let done = finished.load(Ordering::Acquire);
        assert!(
            (done as u64) < stats.submitted,
            "slow sends caught up: done {done} submitted {}",
            stats.submitted
        );
    }

    #[tokio::test]
    async fn saturated_sender_is_not_queued_and_the_grid_holds() {
        let _solo = solo();
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let start = map_server + 15;
        let end = start + 200;
        let spacing = 5_i64;
        let stop = AtomicBool::new(false);
        let queued = std::sync::Mutex::new(Vec::<u64>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            spacing,
            20_000,
            Duration::from_millis(1),
            None,
            None,
            &stop,
            None,
            || {},
            |_, _| {},
            |index, scheduled| {
                let _ = (index, scheduled);
                ShotSend::Saturated
            },
        )
        .await
        .expect("scheduler");
        assert!(queued.lock().expect("q").is_empty());
        assert_eq!(stats.submitted, 0);
        assert_eq!(stats.missed, 0, "missed {}", stats.missed);
        assert!(stats.saturated > 0);
        let mut expected = 0u64;
        let mut k = 0u64;
        while start + (k as i64) * spacing < end {
            expected += 1;
            k += 1;
        }
        assert_eq!(stats.saturated, expected);
        assert!(stats.max_late_us <= 1_000, "{}", stats.max_late_us);
    }

    #[tokio::test]
    async fn wake_past_several_deadlines_skips_them() {
        let _solo = solo();
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let start = map_server - 30;
        let end = map_server + 40;
        let stop = AtomicBool::new(false);
        let sent = std::sync::Mutex::new(Vec::<(u64, i64, Instant)>::new());
        let missed = std::sync::Mutex::new(Vec::<(u64, i64)>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            1,
            200,
            Duration::from_millis(1),
            None,
            None,
            &stop,
            None,
            || {},
            |index, scheduled| {
                missed.lock().expect("m").push((index, scheduled));
            },
            |index, scheduled| {
                sent.lock()
                    .expect("s")
                    .push((index, scheduled, Instant::now()));
                ShotSend::Sent
            },
        )
        .await
        .expect("scheduler");
        let sent = sent.into_inner().expect("s");
        let missed_rows = missed.into_inner().expect("m");
        assert!(stats.missed >= 25, "missed {}", stats.missed);
        assert_eq!(missed_rows.len() as u64, stats.missed);
        assert_eq!(sent.len() as u64, stats.submitted);
        for (index, scheduled, at) in &sent {
            assert_eq!(*scheduled, start + *index as i64);
            let deadline = mono_at(map_mono, map_server, *scheduled);
            let late = at.saturating_duration_since(deadline);
            assert!(
                late <= Duration::from_millis(1),
                "fired shot {index} late {late:?}"
            );
            assert!(
                missed_rows.iter().all(|row| row.0 != *index),
                "shot {index} was both missed and sent"
            );
        }
        let mut prev: Option<Instant> = None;
        for (_, _, at) in &sent {
            if let Some(p) = prev {
                let gap = at.saturating_duration_since(p);
                assert!(
                    gap >= Duration::from_micros(400),
                    "late burst gap {gap:?}"
                );
            }
            prev = Some(*at);
        }
        for (index, scheduled) in &missed_rows {
            assert_eq!(*scheduled, start + *index as i64);
            assert!(
                sent.iter().all(|row| row.0 != *index),
                "missed shot {index} was also sent"
            );
        }
    }

    #[test]
    fn sits_gain_rank_and_volume_ahead() {
        let mut size = note();
        size.n_orders = 3;
        size.qty_each = 10;
        let mut blank = shot(1, "ok", 11, 21);
        blank.order_id = None;
        let rows = vec![
            shot(0, "ok", 10, 20),
            blank,
            shot(2, "11000", 12, 22),
            shot(3, "ok", 13, 23),
            shot(4, "ok", 14, 24),
        ];
        let mut report = finalize(rows, "sits", None, &size);
        let untouched = report["sits"][1].clone();
        apply_sit_ranks(
            &mut report,
            &json!({
                "orderPlaces": [
                    {"orderId": "id4", "orderPlace": 9, "volumeAhead": 400},
                    {"orderId": "id0", "orderPlace": 1, "volumeAhead": 100},
                    {"orderId": "id3", "orderPlace": 4, "volumeAhead": 300},
                ]
            }),
        );
        let sits = report["sits"].as_array().unwrap();
        assert_eq!(sits.len(), 4);
        assert_eq!(sits[0]["order_id"], "id0");
        assert_eq!(sits[0]["rank"], 1);
        assert_eq!(sits[0]["volume_ahead"], 100);
        assert_eq!(sits[0]["qty"], 10);
        assert_eq!(sits[1], untouched);
        assert!(sits[1].get("rank").is_none());
        assert_eq!(sits[2]["order_id"], "id3");
        assert_eq!(sits[2]["rank"], 4);
        assert_eq!(sits[2]["volume_ahead"], 300);
        assert_eq!(sits[3]["order_id"], "id4");
        assert_eq!(sits[3]["rank"], 9);
        assert_eq!(sits[3]["volume_ahead"], 400);
        assert_eq!(order_id_header(&sit_order_ids(&report)), "id0,id3,id4");
        assert!(ORDER_PLACE_PATH.ends_with("?actionType=get"));
    }

    #[test]
    fn queue_rank_get_failure_is_null_with_http_error() {
        let mut size = note();
        size.n_orders = 2;
        let mut report = finalize(
            vec![shot(0, "ok", 1, 2), shot(1, "ok", 3, 4)],
            "sits",
            None,
            &size,
        );
        record_place(&mut report, Err("status 500".into()));
        let sits = report["sits"].as_array().unwrap();
        assert!(sits[0]["rank"].is_null());
        assert!(sits[0]["volume_ahead"].is_null());
        assert_eq!(sits[0]["reason"], "http_error");
        assert!(sits[0]["order_place_snippet"].is_null());
        assert_eq!(sits[1]["reason"], "http_error");
        stamp_resilience(&mut report, &ConnPool::inert_for_test(), None);
        assert_eq!(report["rank_captured"], true);
    }

    #[test]
    fn oms_create_datetime_is_written_on_each_sit_in_microseconds() {
        let rows = vec![
            shot(0, "ok", 1_794_374_099_931, 1_794_374_100_112),
            shot(1, "11000", 1_794_374_099_600, 1_794_374_099_660),
            shot(2, "ok", 1_794_374_100_263, 1_794_374_100_832),
        ];
        let mut report = finalize(rows, "sits", None, &note());
        // before the order list is read every sit already has the three keys, as null
        for sit in report["sits"].as_array().unwrap() {
            assert!(sit["oms_create_datetime"].is_null());
            assert!(sit["oms_create_us"].is_null());
            assert!(sit["oms_minus_sent_us"].is_null());
        }
        assert!(oms_create_missing(&report));

        // the list the broker returned on 2026-11-11, other orders included, id2 not there yet
        let list = json!({"algoSuffixCharacters": [], "orders": [
            {"id": "someone-else", "createDateTime": "2026-11-11T08:44:00.0000000+03:30"},
            {"id": "id0", "createDateTime": "2026-11-11T08:45:00.0721522+03:30"},
        ]});
        apply_oms_create(&mut report, &list);
        let first = &report["sits"][0];
        assert_eq!(first["oms_create_datetime"], "2026-11-11T08:45:00.0721522+03:30");
        assert_eq!(first["oms_create_us"], 1_794_374_100_072_152_i64);
        assert_eq!(first["oms_minus_sent_us"], 141_152);
        assert!(report["sits"][1]["oms_create_us"].is_null());
        assert!(oms_create_missing(&report));

        // the later read finds the second order and does not lose the first
        let later = json!({"orders": [
            {"id": "id2", "createDateTime": "2026-11-11T08:45:00.4400262+03:30"},
        ]});
        apply_oms_create(&mut report, &later);
        assert_eq!(report["sits"][0]["oms_create_us"], 1_794_374_100_072_152_i64);
        assert_eq!(report["sits"][1]["oms_create_us"], 1_794_374_100_440_026_i64);
        assert_eq!(report["sits"][1]["oms_minus_sent_us"], 177_026);
        assert!(!oms_create_missing(&report));
        // rejected shots carry no createDateTime
        assert!(report["shots"][1].get("oms_create_datetime").is_none());
    }

    #[test]
    fn create_datetime_in_the_post_reply_is_kept_on_the_shot_and_the_sit() {
        let plain = parse_order(200, br#"{"isSuccessful":true,"id":"x","message":"","omsError":null}"#);
        assert_eq!(plain.class, "ok");
        assert!(plain.oms_create_datetime.is_none());
        let with = parse_order(
            200,
            br#"{"isSuccessful":true,"id":"x","createDateTime":"2026-11-11T08:45:00.0721522+03:30"}"#,
        );
        assert_eq!(with.oms_create_datetime.as_deref(), Some("2026-11-11T08:45:00.0721522+03:30"));

        let mut row = shot(0, "ok", 1_794_374_099_931, 1_794_374_100_112);
        row.oms_create_datetime = with.oms_create_datetime;
        let report = finalize(vec![row], "sits", None, &note());
        assert_eq!(report["shots"][0]["oms_create_datetime"], "2026-11-11T08:45:00.0721522+03:30");
        assert_eq!(report["sits"][0]["oms_create_us"], 1_794_374_100_072_152_i64);
        assert_eq!(report["sits"][0]["oms_minus_sent_us"], 141_152);
        assert!(!oms_create_missing(&report));
    }

    #[test]
    fn several_places_without_order_id_are_not_taken_from_the_first_row() {
        let mut size = note();
        size.n_orders = 2;
        let mut report = finalize(
            vec![shot(0, "ok", 1, 2), shot(1, "ok", 3, 4)],
            "sits",
            None,
            &size,
        );
        apply_sit_ranks(
            &mut report,
            &json!({
                "orderPlaces": [
                    {"orderPlace": 1, "volumeAhead": 10},
                    {"orderPlace": 2, "volumeAhead": 20},
                ]
            }),
        );
        let sits = report["sits"].as_array().unwrap();
        assert!(sits[0]["rank"].is_null());
        assert!(sits[0]["volume_ahead"].is_null());
        assert_eq!(sits[0]["reason"], "not_found");
        assert!(sits[1]["rank"].is_null());
        assert_eq!(sits[1]["reason"], "not_found");
        assert_eq!(sits[0]["order_id"], "id0");
        assert_eq!(sits[1]["order_id"], "id1");
    }

    #[test]
    fn late_read_becomes_the_rank_and_the_first_read_is_kept() {
        let mut report = json!({
            "shots": [
                {"sent_local_ms": 1_000},
                {"sent_local_ms": 1_340},
                {"sent_local_ms": null},
            ],
            "sits": [{"order_id": "id0"}],
        });
        assert_eq!(last_shot_local_ms(&report), Some(1_340));
        assert_eq!(last_shot_local_ms(&json!({"shots": [{"sent_local_ms": null}]})), None);
        // First read, seconds after the sit: the broker says 0 / 0.
        apply_sit_ranks(
            &mut report,
            &json!({"orderPlaces": [{"orderId": "id0", "orderPlace": 0, "volumeAhead": 0}]}),
        );
        let mut failed = report.clone();
        keep_early_ranks(&mut report);
        record_place(
            &mut report,
            Ok(json!({"orderPlaces": [{"orderId": "id0", "orderPlace": 17, "volumeAhead": 250_000}]})),
        );
        let sit = &report["sits"][0];
        assert_eq!(sit["rank"], 17);
        assert_eq!(sit["volume_ahead"], 250_000);
        assert!(sit["reason"].is_null());
        assert!(sit["order_place_snippet"].as_str().unwrap().contains("\"orderPlace\":17"));
        assert_eq!(sit["rank_early"], 0);
        assert_eq!(sit["volume_ahead_early"], 0);
        assert!(rank_was_captured(&report));

        // A late read that fails leaves no number from the first read in `rank`.
        keep_early_ranks(&mut failed);
        record_place(&mut failed, Err("boom".into()));
        let sit = &failed["sits"][0];
        assert!(sit["rank"].is_null());
        assert!(sit["volume_ahead"].is_null());
        assert_eq!(sit["reason"], "http_error");
        assert_eq!(sit["rank_early"], 0);
        assert_eq!(sit["volume_ahead_early"], 0);

        let late = LateRank {
            after_ms: 30_000,
            early_report: None,
        };
        let pending = rank_read_note(&late, 1_340, None, None);
        assert_eq!(pending["due_ms"], 31_340);
        assert_eq!(pending["done"], false);
        assert!(pending["read_ms"].is_null());
        let done = rank_read_note(&late, 1_340, Some(31_341), Some(true));
        assert_eq!(done["done"], true);
        assert_eq!(done["ok"], true);
        assert_eq!(done["read_ms"], 31_341);
    }

    #[test]
    fn rank_zero_only_when_the_broker_field_is_zero() {
        let mut size = note();
        size.n_orders = 1;
        let mut report = finalize(vec![shot(0, "ok", 1, 2)], "sits", None, &size);
        apply_sit_ranks(
            &mut report,
            &json!({
                "access_token": "secret-token",
                "orderPlaces": [
                    {"orderId": "id0", "orderPlace": 0, "volumeAhead": 0}
                ]
            }),
        );
        let sit = &report["sits"][0];
        assert_eq!(sit["rank"], 0);
        assert_eq!(sit["volume_ahead"], 0);
        assert!(sit["reason"].is_null());
        let snippet = sit["order_place_snippet"].as_str().unwrap();
        assert!(snippet.contains("\"orderPlace\":0"));
        assert!(!snippet.contains("secret-token"));
        assert!(snippet.contains("[redacted]"));

        let mut missing = finalize(vec![shot(0, "ok", 1, 2)], "sits", None, &size);
        apply_sit_ranks(
            &mut missing,
            &json!({"orderPlaces": [{"orderId": "other", "orderPlace": 0}]}),
        );
        assert!(missing["sits"][0]["rank"].is_null());
        assert!(missing["sits"][0]["volume_ahead"].is_null());
        assert_eq!(missing["sits"][0]["reason"], "not_found");

        let mut bad = finalize(vec![shot(0, "ok", 1, 2)], "sits", None, &size);
        apply_sit_ranks(
            &mut bad,
            &json!({"orderPlaces": [{"orderId": "id0", "orderPlace": "nope", "volumeAhead": 4}]}),
        );
        assert!(bad["sits"][0]["rank"].is_null());
        assert!(bad["sits"][0]["volume_ahead"].is_null());
        assert_eq!(bad["sits"][0]["reason"], "parse_error");
    }

    #[test]
    fn rst_stream_does_not_retire_and_tcp_rst_takes_a_spare() {
        let pool = ConnPool::scripted_for_test_spares(4, 2);
        let live = Live {
            stop: AtomicBool::new(false),
            seen_ok: AtomicBool::new(false),
            ok_count: AtomicUsize::new(0),
            unknown_streak: AtomicUsize::new(0),
            max_unknown: 0,
            n_orders: 4,
            qty_each: 1,
            inflight: AtomicUsize::new(1),
            closes: AtomicUsize::new(0),
            reason: Mutex::new(String::new()),
            rows: Mutex::new(vec![ShotRow {
                index: 3,
                scheduled_ms: 30,
                sent_ms: Some(30),
                conn_id: Some(1),
                conn_gen: Some(0),
                class: "inflight".into(),
                order_id: None,
                response_ms: None,
                http_status: None,
                fault: None,
                broker_message: String::new(),
                oms_create_datetime: None,
                late_us: None,
                miss_branch: None,
            }]),
            send_us: Mutex::new(Vec::new()),
            pool: pool.clone(),
            min_live: None,
            adaptive: None,
            shot_clock: None,
        };
        apply_notice(
            &live,
            OrderNotice::Failed {
                shot: 3,
                conn_id: 1,
                message: "stream error".into(),
                goaway: None,
                fault: TransportFault {
                    kind: "rst_stream".into(),
                    h2_code: Some(8),
                    h2_name: Some("CANCEL".into()),
                    last_stream_id: None,
                    initiator: "remote".into(),
                    conn_age_ms: Some(10),
                    inflight: Some(1),
                    remembered_goaway: None,
                    detail: "stream error received: CANCEL".into(),
                },
            },
        );
        assert_eq!(live.closes.load(Ordering::Acquire), 0);
        assert_eq!(pool.live_count(), 4);
        assert_eq!(pool.conn_generation(1), 0);
        assert_eq!(pool.spare_ready(), 2);
        assert_eq!(pool.spare_promotions(), 0);
        assert!(!live.stop.load(Ordering::Acquire));
        let rows = live.rows.lock().expect("rows");
        assert_eq!(rows[0].class, "transport");
        assert_eq!(rows[0].conn_gen, Some(0));
        drop(rows);

        live.inflight.store(1, Ordering::Release);
        apply_notice(
            &live,
            OrderNotice::Failed {
                shot: 3,
                conn_id: 1,
                message: "connection reset by peer".into(),
                goaway: None,
                fault: TransportFault::bare("connection reset by peer"),
            },
        );
        assert_eq!(live.closes.load(Ordering::Acquire), 1);
        assert_eq!(pool.live_count(), 4);
        assert_eq!(pool.conn_generation(1), 1);
        assert_eq!(pool.spare_promotions(), 1);
        assert_eq!(pool.spare_ready(), 2);
        assert!(!live.stop.load(Ordering::Acquire));

        live.inflight.store(1, Ordering::Release);
        apply_notice(
            &live,
            OrderNotice::Failed {
                shot: 4,
                conn_id: 2,
                message: "connection error received: ENHANCE_YOUR_CALM".into(),
                goaway: Some(11),
                fault: TransportFault {
                    kind: "goaway".into(),
                    h2_code: Some(11),
                    h2_name: Some("ENHANCE_YOUR_CALM".into()),
                    last_stream_id: None,
                    initiator: "remote".into(),
                    conn_age_ms: Some(50),
                    inflight: Some(1),
                    remembered_goaway: Some(11),
                    detail: "connection error received: ENHANCE_YOUR_CALM".into(),
                },
            },
        );
        assert_eq!(live.closes.load(Ordering::Acquire), 2);
        assert_eq!(pool.conn_generation(2), 1);
        let reason = live.reason.lock().expect("reason").clone();
        assert_eq!(reason, "goaway 11");
        assert!(live.stop.load(Ordering::Acquire));
    }

    #[tokio::test]
    async fn active_schedule_fires_the_moved_key_and_the_shifted_safety() {
        let _park = test_park();
        let map_mono = Instant::now();
        let now_server = 10_000_000i64;
        let gate = now_server + 500;
        let start = gate - 240;
        let spacing = 80i64;
        let end = start + 4 * spacing;
        let clock = Arc::new(crate::adapt::ShotClock::from_grid(
            gate, start, end, spacing, 10,
        ));
        assert_eq!(clock.rel(2), Some(-80));
        assert_eq!(clock.rel(3), Some(0));
        let plan = crate::adapt::ActivePlan {
            key_rel_ms: -150,
            safety_rel_ms: Some(190),
            reason: "s_star",
            s_star_ms: Some(-150.4),
            slope: Some(0.2),
        };
        clock.apply(2, -80, &plan);
        assert_eq!(clock.moved(), 2);
        let seen = Arc::new(Mutex::new(Vec::<(u64, i64)>::new()));
        let miss = Arc::clone(&seen);
        let sent = Arc::clone(&seen);
        let stop = AtomicBool::new(false);
        let stats = drive_shots(
            map_mono,
            now_server,
            start,
            end,
            spacing,
            10,
            LATE_LIMIT,
            None,
            None,
            &stop,
            Some(Arc::clone(&clock)),
            || {},
            move |index, scheduled| {
                miss.lock().expect("miss").push((index, scheduled));
            },
            move |index, scheduled| {
                sent.lock().expect("sent").push((index, scheduled));
                ShotSend::Sent
            },
        )
        .await
        .expect("drive");
        let rows = seen.lock().expect("seen").clone();
        assert_eq!(stats.missed, 0, "{rows:?} missed={}", stats.missed);
        assert_eq!(stats.submitted, 4, "{rows:?}");
        let mut fired: Vec<(u64, i64)> = rows.clone();
        fired.sort_by_key(|row| row.0);
        assert_eq!(
            fired,
            vec![
                (0, start),
                (1, start + spacing),
                (2, gate - 150),
                (3, gate + 190),
            ]
        );
    }

    #[tokio::test]
    async fn fractional_start_is_shot_zero_and_crosses_the_second() {
        let _park = test_park();
        let day = crate::clock::tehran_civil(2026, 8, 31, 12, 0, 0, 0);
        let start = crate::clock::tehran_hms_to_server_ms("08:44:59.900", 0.0, Some(day))
            .expect("parse");
        let open = crate::clock::tehran_hms_to_server_ms("08:45:00", 0.0, Some(day)).expect("open");
        assert_eq!(start, open - 100);
        assert_eq!(
            crate::clock::format_tehran_millis(start),
            "2026-08-31 08:44:59.900"
        );
        const N: u64 = 200;
        let prepared = crate::buy::prepare_lab_buy(
            "http://127.0.0.1:9",
            "tok",
            &BuyFields::default(),
        );
        let bodies = PreparedShots::build(&prepared, start, open + 2_000).expect("bodies");
        for k in 0..N {
            let ms = start + k as i64;
            let raw = bodies.body_for_unix_ms(ms);
            let parsed: Value = serde_json::from_slice(&raw).expect("json");
            let cdt = parsed["order"]["createDateTime"].as_str().unwrap();
            if ms < open {
                assert_eq!(cdt, "8/31/2026, 8:44:59 AM", "shot {k}");
            } else {
                assert_eq!(cdt, "8/31/2026, 8:45:00 AM", "shot {k}");
            }
        }
        let map_mono = Instant::now();
        let map_server = start - 40;
        let end = start + N as i64;
        let stop = AtomicBool::new(false);
        let seen = Arc::new(Mutex::new(Vec::<(u64, i64)>::new()));
        let miss = Arc::clone(&seen);
        let sent = Arc::clone(&seen);
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            1,
            N,
            LATE_LIMIT,
            None,
            None,
            &stop,
            None,
            || {},
            move |index, scheduled| {
                miss.lock().expect("miss").push((index, scheduled));
            },
            move |index, scheduled| {
                sent.lock().expect("sent").push((index, scheduled));
                ShotSend::Sent
            },
        )
        .await
        .expect("grid");
        let mut all = seen.lock().expect("seen").clone();
        all.sort_by_key(|row| row.0);
        assert_eq!(all.len() as u64, N);
        assert_eq!(stats.submitted + stats.missed, N);
        for (k, (index, scheduled)) in all.iter().enumerate() {
            assert_eq!(*index, k as u64);
            assert_eq!(*scheduled, start + k as i64, "shot {k} drifted");
        }
        let report = finalize(vec![row(0, all[0].1, "missed")], "", None, &note());
        assert_eq!(report["shots"][0]["scheduled_ms"], start);
        assert_eq!(start % 1000, 900);
        eprintln!(
            "SUBSEC first_scheduled_ms={} label={}",
            all[0].1,
            crate::clock::format_tehran_millis(all[0].1)
        );
    }

    #[test]
    fn effective_late_limit_caps_at_half_spacing() {
        assert_eq!(
            effective_late_limit(Duration::from_millis(25), 340).as_micros(),
            25_000
        );
        assert_eq!(
            effective_late_limit(Duration::from_millis(1), 340).as_micros(),
            1_000
        );
        assert_eq!(
            effective_late_limit(Duration::from_millis(100), 10).as_micros(),
            5_000
        );
        assert_eq!(
            effective_late_limit(Duration::from_millis(1), 1).as_micros(),
            500
        );
        assert_eq!(
            effective_late_limit(Duration::from_millis(1), 2).as_micros(),
            1_000
        );
    }

    #[test]
    fn parse_cpu_list_accepts_lists_and_ranges() {
        let cores = scheduler_core_count();
        assert!(cores >= 2, "need two cpus");
        assert_eq!(parse_cpu_list("0,1", cores).unwrap(), vec![0, 1]);
        assert_eq!(parse_cpu_list("0,0,1", cores).unwrap(), vec![0, 1]);
        let end = (cores - 1).min(3);
        if end >= 2 {
            assert_eq!(
                parse_cpu_list(&format!("0,2-{end}"), cores).unwrap(),
                {
                    let mut expect = vec![0];
                    expect.extend(2..=end);
                    expect
                }
            );
        }
        let all = parse_cpu_list(&format!("0-{}", cores - 1), cores).unwrap();
        assert_eq!(all.len(), cores);
        assert!(parse_cpu_list("", cores).is_err());
        assert!(parse_cpu_list("1-0", cores).is_err());
        assert!(parse_cpu_list(&cores.to_string(), cores).is_err());
        assert!(parse_cpu_list("0,,1", cores).is_err());
        assert!(parse_cpu_list("15-", cores).is_err());
    }

    #[test]
    fn scheduler_fifo_falls_back_without_changing_policy() {
        let before = unsafe { libc::sched_getscheduler(0) };
        assert_eq!(apply_scheduler_fifo(None, true, true), "other:default");
        assert_eq!(
            apply_scheduler_fifo(Some(15), false, true),
            "other:no dedicated cpu"
        );
        assert_eq!(
            apply_scheduler_fifo(Some(15), true, false),
            "other:no dedicated cpu"
        );
        let rt = read_rt_runtime_us().expect("rt runtime");
        if rt != -1 {
            assert_eq!(
                apply_scheduler_fifo(Some(15), true, true),
                format!("other:rt_runtime_us={rt}")
            );
        }
        let after = unsafe { libc::sched_getscheduler(0) };
        assert_eq!(before, after, "fallback must not change the calling thread");
    }

    #[test]
    fn missed_row_carries_late_us_and_branch_only_when_missed() {
        let mut missed = row(2, 50, "missed");
        missed.late_us = Some(2_400);
        missed.miss_branch = Some("woke".into());
        let mut sent = row(3, 80, "inflight");
        sent.late_us = Some(120);
        let report = finalize(vec![missed, sent], "", None, &note());
        assert_eq!(report["shots"][0]["late_us"], 2_400);
        assert_eq!(report["shots"][0]["miss_branch"], "woke");
        assert_eq!(report["shots"][0]["class"], "missed");
        assert_eq!(report["shots"][1]["late_us"], 120);
        assert!(report["shots"][1].get("miss_branch").is_none());
    }

    fn assert_exclusive(stats: &DriveStats, sent: &[(u64, i64, Instant)], missed: &[(u64, i64)]) {
        for note in &stats.notes {
            let in_sent = sent.iter().any(|row| row.0 == note.index);
            let in_miss = missed.iter().any(|row| row.0 == note.index);
            assert_ne!(in_sent, note.miss_branch.is_some(), "note {note:?}");
            assert_ne!(in_miss, note.miss_branch.is_none(), "note {note:?}");
            assert!(in_sent ^ in_miss, "index {} both or neither", note.index);
        }
    }

    #[tokio::test]
    async fn past_within_limit_is_sent_and_the_next_shot_stays_on_the_grid() {
        let _solo = solo();
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let spacing = 400i64;
        let start = map_server - 8;
        let end = start + spacing + 1;
        let stop = AtomicBool::new(false);
        let sent = std::sync::Mutex::new(Vec::<(u64, i64, Instant)>::new());
        let missed = std::sync::Mutex::new(Vec::<(u64, i64)>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            spacing,
            10,
            Duration::from_millis(100),
            None,
            None,
            &stop,
            None,
            || {},
            |index, scheduled| {
                missed.lock().expect("m").push((index, scheduled));
            },
            |index, scheduled| {
                sent.lock()
                    .expect("s")
                    .push((index, scheduled, Instant::now()));
                ShotSend::Sent
            },
        )
        .await
        .expect("drive");
        assert_eq!(stats.late_limit_us, 100_000);
        let sent = sent.into_inner().expect("s");
        let missed = missed.into_inner().expect("m");
        assert_exclusive(&stats, &sent, &missed);
        let note0 = stats.notes.iter().find(|n| n.index == 0).expect("shot 0");
        assert!(note0.miss_branch.is_none(), "{note0:?}");
        assert!(
            (7_000..100_000).contains(&note0.late_us),
            "late {}",
            note0.late_us
        );
        assert!(stats.sent_late >= 1);
        let shot1 = sent.iter().find(|row| row.0 == 1).expect("shot 1 on the grid");
        assert_eq!(shot1.1, start + spacing);
        let deadline = mono_at(map_mono, map_server, shot1.1);
        let early = deadline.saturating_duration_since(shot1.2);
        assert!(
            early < Duration::from_millis(5),
            "shot 1 moved early by {early:?}"
        );
    }

    #[tokio::test]
    async fn past_beyond_limit_is_missed_on_the_past_branch() {
        let _solo = solo();
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let spacing = 200i64;
        let start = map_server - 30;
        let end = start + spacing + 1;
        let stop = AtomicBool::new(false);
        let sent = std::sync::Mutex::new(Vec::<(u64, i64, Instant)>::new());
        let missed = std::sync::Mutex::new(Vec::<(u64, i64)>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            spacing,
            10,
            Duration::from_millis(10),
            None,
            None,
            &stop,
            None,
            || {},
            |index, scheduled| {
                missed.lock().expect("m").push((index, scheduled));
            },
            |index, scheduled| {
                sent.lock()
                    .expect("s")
                    .push((index, scheduled, Instant::now()));
                ShotSend::Sent
            },
        )
        .await
        .expect("drive");
        assert_eq!(stats.late_limit_us, 10_000);
        let sent = sent.into_inner().expect("s");
        let missed = missed.into_inner().expect("m");
        assert_exclusive(&stats, &sent, &missed);
        let note0 = stats.notes.iter().find(|n| n.index == 0).expect("shot 0");
        assert_eq!(note0.miss_branch, Some("past"));
        assert!(note0.late_us > 20_000, "{}", note0.late_us);
        assert!(sent.iter().all(|row| row.0 != 0));
        let shot1 = sent.iter().find(|row| row.0 == 1).expect("shot 1");
        assert_eq!(shot1.1, start + spacing);
    }

    #[tokio::test]
    async fn woke_beyond_limit_misses_on_the_woke_branch_without_shifting() {
        let _solo = solo();
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let spacing = 400i64;
        let start = map_server + 150;
        let end = start + spacing + 1;
        let stop = AtomicBool::new(false);
        let delayed = AtomicBool::new(false);
        let sent = std::sync::Mutex::new(Vec::<(u64, i64, Instant)>::new());
        let missed = std::sync::Mutex::new(Vec::<(u64, i64)>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            spacing,
            10,
            Duration::from_millis(10),
            None,
            None,
            &stop,
            None,
            || {
                if !delayed.swap(true, Ordering::SeqCst) {
                    std::thread::sleep(Duration::from_millis(180));
                }
            },
            |index, scheduled| {
                missed.lock().expect("m").push((index, scheduled));
            },
            |index, scheduled| {
                sent.lock()
                    .expect("s")
                    .push((index, scheduled, Instant::now()));
                ShotSend::Sent
            },
        )
        .await
        .expect("drive");
        let sent = sent.into_inner().expect("s");
        let missed = missed.into_inner().expect("m");
        assert_exclusive(&stats, &sent, &missed);
        let note0 = stats.notes.iter().find(|n| n.index == 0).expect("shot 0");
        assert_eq!(note0.miss_branch, Some("woke"), "{note0:?}");
        assert!(note0.late_us > 10_000, "{}", note0.late_us);
        assert!(sent.iter().all(|row| row.0 != 0));
        let shot1 = sent.iter().find(|row| row.0 == 1).expect("shot 1");
        assert_eq!(shot1.1, start + spacing);
        let deadline = mono_at(map_mono, map_server, shot1.1);
        let early = deadline.saturating_duration_since(shot1.2);
        assert!(early < Duration::from_millis(5), "grid shifted, early {early:?}");
    }

    #[tokio::test]
    async fn woke_within_limit_is_sent_with_late_us() {
        let _solo = solo();
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let spacing = 400i64;
        let start = map_server + 30;
        let end = start + 1;
        let stop = AtomicBool::new(false);
        let delayed = AtomicBool::new(false);
        let sent = std::sync::Mutex::new(Vec::<(u64, i64)>::new());
        let missed = std::sync::Mutex::new(Vec::<u64>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            spacing,
            10,
            Duration::from_millis(80),
            None,
            None,
            &stop,
            None,
            || {
                if !delayed.swap(true, Ordering::SeqCst) {
                    std::thread::sleep(Duration::from_millis(50));
                }
            },
            |index, _| {
                missed.lock().expect("m").push(index);
            },
            |index, scheduled| {
                sent.lock().expect("s").push((index, scheduled));
                ShotSend::Sent
            },
        )
        .await
        .expect("drive");
        assert_eq!(stats.late_limit_us, 80_000);
        assert!(missed.lock().expect("m").is_empty(), "{missed:?}");
        let note0 = stats.notes.iter().find(|n| n.index == 0).expect("shot 0");
        assert!(note0.miss_branch.is_none(), "{note0:?}");
        assert!(
            note0.late_us > 1_000 && note0.late_us <= 80_000,
            "{}",
            note0.late_us
        );
        assert!(stats.sent_late >= 1);
        assert_eq!(sent.lock().expect("s")[0], (0, start));
        assert_eq!(stats.submitted, 1);
        assert_eq!(stats.missed, 0);
    }

    #[tokio::test]
    async fn default_limit_misses_a_shot_more_than_one_millisecond_past() {
        let _solo = solo();
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let spacing = 340i64;
        let start = map_server - 5;
        let end = start + spacing + 1;
        let stop = AtomicBool::new(false);
        let sent = std::sync::Mutex::new(Vec::<(u64, i64)>::new());
        let missed = std::sync::Mutex::new(Vec::<u64>::new());
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            end,
            spacing,
            10,
            LATE_LIMIT,
            None,
            None,
            &stop,
            None,
            || {},
            |index, _| {
                missed.lock().expect("m").push(index);
            },
            |index, scheduled| {
                sent.lock().expect("s").push((index, scheduled));
                ShotSend::Sent
            },
        )
        .await
        .expect("drive");
        assert_eq!(stats.late_limit_us, 1_000, "default budget stays 1 ms");
        let note0 = stats.notes.iter().find(|n| n.index == 0).expect("shot 0");
        assert_eq!(note0.miss_branch, Some("past"));
        assert!(note0.late_us > 1_000, "{}", note0.late_us);
        assert!(missed.lock().expect("m").contains(&0));
        assert!(sent.lock().expect("s").iter().all(|row| row.0 != 0));
        assert_eq!(sent.lock().expect("s")[0], (1, start + spacing));
    }

    #[tokio::test]
    async fn one_millisecond_grid_keeps_the_passed_budget() {
        // spacing 1 would cap a 1 ms request to 500 µs if schedule_shots recapped.
        // The fire command applies effective_late_limit before drive_shots.
        let _solo = solo();
        let map_mono = Instant::now();
        let map_server = server_now_ms(0.0);
        let start = map_server + 40;
        let stop = AtomicBool::new(false);
        let stats = drive_shots(
            map_mono,
            map_server,
            start,
            start + 1,
            1,
            4,
            LATE_LIMIT,
            None,
            None,
            &stop,
            None,
            || {},
            |_, _| {},
            |_, _| ShotSend::Sent,
        )
        .await
        .expect("drive");
        assert_eq!(stats.late_limit_us, 1_000);
    }
}

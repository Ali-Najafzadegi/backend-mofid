//! One-connection fire: splice createDateTime, POST, classify.
//! Dynamic arm-time params live in `FireParams`. Policy locks stay in `policy.rs`.

use crate::account::{fetch_buying_power_rials, ORDER_LIST_PATH};
use crate::auth::SessionCache;
use crate::bcc_offset::{probe_offset, probe_with_curl};
use crate::burst::{
    compute_first_shot_windows, walk_first_shot_windows, BurstFireReply, BurstWalkResult,
    BurstWindow,
};
use crate::buy::{header_refs, order_create_datetime, prepared_body_bytes, PreparedBuy};
use crate::clock::{
    apply_sanitize_offset, log_offset_decision, offset_needs_reprobe, server_now_ms,
    wait_until_server_ms, ForcedOffset, OffsetDecision, OffsetSource, WaitConfig, FIRE_EARLY_MS,
    MIN_INTERVAL_MS,
};
use crate::oms::{
    fetch_symbol_info, is_hard_oms_error, probe_oms_reject, OmsClass, SubmitResult,
};
use crate::policy::{W1_OFFSET_MS, W2_OFFSET_MS, W3_OFFSET_MS};
use crate::transport::{Transport, TransportError};
use chrono::{DateTime, NaiveDate, TimeZone, Utc};
use chrono_tz::Asia::Tehran;
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::thread;
use std::time::Duration;

pub use crate::policy::{PRE_QUEUE_MAX_MS, PRE_QUEUE_MIN_MS};

/// Seconds to wait after a sit before GET /core/api/order (createDateTime).
/// Off the send path. Does not change W1/W2/W3 or FIRE_EARLY_MS.
pub const W1_ORDER_SETTLE_S: u64 = 3;
/// GET MarketSheet/order-place — rank / volumeAhead. Header `Order-Id`.
/// `actionType=get` is what the broker UI sends (`payloads/market/15-order-place.json`).
pub const ORDER_PLACE_PATH: &str = "/ms/api/MarketSheet/order-place?actionType=get";

/// Sequential pre-T0 POSTs (max_inflight=1). Not fire-and-forget barrage.
/// Library callers pass 0. CLI default is T−30s / 310ms.
pub const CADENCE_AHEAD_MS: i64 = 30_000;
pub const CADENCE_INTERVAL_MS: i64 = 310;
pub const CADENCE_13021_BACKOFF_MS: i64 = 300;
pub const CADENCE_AHEAD_MAX_MS: i64 = 60_000;

/// All parameters measured at arm time. Policy fields are copies of the locks.
#[derive(Debug, Clone)]
pub struct FireParams {
    pub one_way_ms: f64,
    pub drift_ms: f64,
    /// Sanitized offset the wait uses. The raw probe value is in `offset.raw_ms`.
    pub fire_offset_ms: f64,
    pub offset: OffsetDecision,
    pub jitter_ms: f64,
    pub rank_uncertainty: f64,
    pub oms_reject_ms: f64,
    pub valid: bool,
    pub price: u64,
    pub qty: u64,
    pub buying_power: u64,
    pub fire_early_ms: f64,
    pub w1_offset_ms: f64,
    pub w2_offset_ms: f64,
    pub w3_offset_ms: f64,
}

#[derive(Debug, Clone)]
pub struct MeasureNowOpts {
    pub n_probe: usize,
    pub probe_oms_reject: bool,
    pub use_bcc: bool,
    pub pause_ms: u64,
    pub forced_offset: Option<ForcedOffset>,
}

impl Default for MeasureNowOpts {
    fn default() -> Self {
        Self {
            n_probe: 8,
            probe_oms_reject: true,
            use_bcc: true,
            pause_ms: 50,
            forced_offset: None,
        }
    }
}

/// Sanitize a probe's raw offset. Out of range and not forced: one curl reprobe.
pub fn decide_probe_offset(
    tx: &mut Transport,
    session: &SessionCache,
    n: usize,
    base_url: &str,
    pause_ms: u64,
    raw_ms: f64,
    forced: Option<ForcedOffset>,
) -> OffsetDecision {
    let reprobe = if forced.is_none() && offset_needs_reprobe(raw_ms) {
        Some(
            probe_with_curl(tx, session, n, base_url, pause_ms)
                .map(|p| p.fire_offset_ms)
                .map_err(|e| eprintln!("WARN clock reprobe failed: {e}")),
        )
    } else {
        None
    };
    let decision = apply_sanitize_offset(raw_ms, reprobe, forced, None);
    log_offset_decision("probe", &decision);
    decision
}

impl FireParams {
    pub fn policy_only() -> Self {
        Self {
            one_way_ms: 0.0,
            drift_ms: 0.0,
            fire_offset_ms: 0.0,
            offset: OffsetDecision {
                raw_ms: 0.0,
                reprobe_ms: None,
                final_ms: 0.0,
                source: OffsetSource::Measured,
                reason: None,
            },
            jitter_ms: 0.0,
            rank_uncertainty: 0.0,
            oms_reject_ms: 0.0,
            valid: false,
            price: 0,
            qty: 0,
            buying_power: 0,
            fire_early_ms: FIRE_EARLY_MS,
            w1_offset_ms: W1_OFFSET_MS,
            w2_offset_ms: W2_OFFSET_MS,
            w3_offset_ms: W3_OFFSET_MS,
        }
    }

    /// Network + OMS snapshot right now. Does not change `FIRE_EARLY_MS`.
    pub fn measure_now(
        tx: &mut Transport,
        session: &SessionCache,
        isin: &str,
        symbol_name: &str,
        base_url: &str,
        opts: MeasureNowOpts,
    ) -> Result<Self, String> {
        debug_assert_eq!(FIRE_EARLY_MS, 0.0);
        let n = opts.n_probe.max(1);
        let probe = if opts.use_bcc {
            probe_offset(tx, session, n, base_url, opts.pause_ms)
        } else {
            probe_with_curl(tx, session, n, base_url, opts.pause_ms)
        }
        .map_err(|e| e.to_string())?;
        let offset = decide_probe_offset(
            tx,
            session,
            n,
            base_url,
            opts.pause_ms,
            probe.fire_offset_ms,
            opts.forced_offset,
        );

        let cookie = session.cookie_header();
        let cookie = if cookie.is_empty() {
            None
        } else {
            Some(cookie.as_str())
        };
        let buying_power = fetch_buying_power_rials(tx, &session.access_token, cookie, base_url)
            .map_err(|e| e.to_string())?;
        let symbol = fetch_symbol_info(tx, session, isin, base_url).map_err(|e| e.to_string())?;
        let price = symbol.high_allowed_price;
        let max_qty = symbol.max_valid_buy_volume;
        let qty = qty_from_buying_power(buying_power, price, max_qty);
        // CLI --symbol wins over OMS (OMS often appends board digit, e.g. فنقره1).
        let name = if !symbol_name.is_empty() {
            symbol_name
        } else {
            symbol.symbol_name.as_str()
        };

        let mut oms_reject_ms = 0.0;
        if opts.probe_oms_reject && price > 0 {
            let reject = probe_oms_reject(
                tx,
                session,
                isin,
                name,
                price,
                base_url,
                offset.final_ms,
            )
            .map_err(|e| e.to_string())?;
            oms_reject_ms = reject.ttfb_ms;
            if reject.ok {
                eprintln!("WARN: oms reject probe sat qty=1 (class={})", reject.class);
            }
        }

        Ok(Self {
            one_way_ms: probe.one_way_ms,
            drift_ms: probe.drift_ms,
            fire_offset_ms: offset.final_ms,
            offset,
            jitter_ms: probe.one_way_jitter_ms,
            rank_uncertainty: probe.rank_uncertainty,
            oms_reject_ms,
            valid: probe.valid,
            price,
            qty,
            buying_power,
            fire_early_ms: FIRE_EARLY_MS,
            w1_offset_ms: W1_OFFSET_MS,
            w2_offset_ms: W2_OFFSET_MS,
            w3_offset_ms: W3_OFFSET_MS,
        })
    }

    /// `fire_at_local = gate_ms - fire_offset_ms`
    pub fn fire_at_local_ms(&self, gate_ms: u64) -> u64 {
        let v = gate_ms as f64 - self.fire_offset_ms;
        if v <= 0.0 {
            0
        } else {
            v as u64
        }
    }

    pub fn print_summary(&self, gate_ms: u64) {
        println!("═══════════════════════════════════════");
        println!("  FireParams (all measured this moment)");
        println!("═══════════════════════════════════════");
        println!("  [DYNAMIC - Network]");
        println!("  one_way_ms:       {:.3}ms", self.one_way_ms);
        println!("  drift_ms:         {:.3}ms", self.drift_ms);
        println!(
            "  fire_offset_ms:   {:.3}ms ← به wait داده می‌شه",
            self.fire_offset_ms
        );
        println!("  jitter_ms:        {:.3}ms", self.jitter_ms);
        println!("  rank_uncertainty: ±{:.0}", self.rank_uncertainty);
        println!("  oms_reject_ms:    {:.1}ms", self.oms_reject_ms);
        println!("  valid:            {}", self.valid);
        println!();
        println!("  [DYNAMIC - OMS]");
        println!("  price:            {}", crate::account::fmt_int(self.price as i64));
        println!("  qty:              {}", crate::account::fmt_int(self.qty as i64));
        println!(
            "  buying_power:     {}",
            crate::account::fmt_int(self.buying_power as i64)
        );
        println!();
        println!("  [STATIC - Policy Lock]");
        println!("  fire_early_ms:    {} ← همیشه 0", self.fire_early_ms);
        println!(
            "  W1/W2/W3:         {}/{}/{}ms ← قفل",
            self.w1_offset_ms, self.w2_offset_ms, self.w3_offset_ms
        );
        println!();
        println!("  [FORMULA]");
        println!("  fire_at_local = T0 - {:.1}ms", self.fire_offset_ms);
        println!(
            "  packet_arrive = T0 + {:.3}ms",
            self.one_way_ms - self.fire_offset_ms + self.drift_ms
        );
        println!("  fire_at_local_ms = {}", self.fire_at_local_ms(gate_ms));
        println!("═══════════════════════════════════════");
    }
}

/// `qty = min(buying_power / price, maxValidBuyVolume)`.
pub fn qty_from_buying_power(buying_power: u64, price: u64, max_qty: u64) -> u64 {
    if price == 0 {
        return 0;
    }
    let q = buying_power / price;
    if max_qty == 0 {
        q
    } else {
        q.min(max_qty)
    }
}

pub fn validate_pre_queue_ms(pre_queue_ms: i64) -> Result<(), String> {
    if pre_queue_ms == 0 {
        return Ok(());
    }
    if !(PRE_QUEUE_MIN_MS..=PRE_QUEUE_MAX_MS).contains(&pre_queue_ms) {
        return Err(format!(
            "pre_queue_ms must be 0 or {PRE_QUEUE_MIN_MS}..={PRE_QUEUE_MAX_MS}, got {pre_queue_ms}"
        ));
    }
    Ok(())
}

pub fn validate_cadence_ahead_ms(ahead_ms: i64) -> Result<(), String> {
    if ahead_ms == 0 {
        return Ok(());
    }
    if !(CADENCE_INTERVAL_MS..=CADENCE_AHEAD_MAX_MS).contains(&ahead_ms) {
        return Err(format!(
            "cadence_ahead_ms must be 0 or {CADENCE_INTERVAL_MS}..={CADENCE_AHEAD_MAX_MS}, got {ahead_ms}"
        ));
    }
    Ok(())
}

pub fn validate_cadence_interval_ms(interval_ms: i64) -> Result<(), String> {
    if !(CADENCE_13021_BACKOFF_MS..=2_000).contains(&interval_ms) {
        return Err(format!(
            "cadence_interval_ms must be {CADENCE_13021_BACKOFF_MS}..=2000, got {interval_ms}"
        ));
    }
    Ok(())
}

/// What W1/W2/W3 should do after the extra T0−N submit. Windows stay [0,350,700].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PreQueueFollowup {
    SkipBurst,
    AbortHard,
    ContinueBurst,
}

pub fn pre_queue_followup(sub: &SubmitResult) -> PreQueueFollowup {
    if sub.ok || sub.class == OmsClass::Ok {
        return PreQueueFollowup::SkipBurst;
    }
    if sub.class == OmsClass::Hard || is_hard_oms_error(&sub.message) {
        return PreQueueFollowup::AbortHard;
    }
    PreQueueFollowup::ContinueBurst
}

#[derive(Clone, Debug)]
pub struct CadenceWalkResult {
    pub attempts: usize,
    pub ok_count: usize,
    pub sat: bool,
    pub hard_fail: bool,
    pub last: Option<SubmitResult>,
    pub last_send_ms: Option<i64>,
}

/// POST every `interval_ms` from T−ahead until just before T0. First sit wins.
/// 8702/11000 → continue. 13021 → wait 300ms. Hard → abort. W1/W2/W3 unchanged.
pub fn walk_preopen_cadence(
    tx: &mut Transport,
    prepared: &PreparedBuy,
    gate_ms: i64,
    offset_ms: f64,
    ahead_ms: i64,
    interval_ms: i64,
) -> CadenceWalkResult {
    debug_assert_eq!(FIRE_EARLY_MS, 0.0);
    let mut out = CadenceWalkResult {
        attempts: 0,
        ok_count: 0,
        sat: false,
        hard_fail: false,
        last: None,
        last_send_ms: None,
    };
    if ahead_ms <= 0 {
        return out;
    }
    let cfg = WaitConfig {
        fire_early_ms: FIRE_EARLY_MS,
        ..WaitConfig::default()
    };
    let start_ms = gate_ms - ahead_ms;
    let now = server_now_ms(offset_ms);
    if now < start_ms {
        let _ = wait_until_server_ms(start_ms, offset_ms, &cfg, None);
    }
    let mut next_ms = start_ms.max(server_now_ms(offset_ms));
    loop {
        let now = server_now_ms(offset_ms);
        if now + CONN_KEEPALIVE_STOP_MS >= gate_ms {
            break;
        }
        if now < next_ms {
            if next_ms + CONN_KEEPALIVE_STOP_MS >= gate_ms {
                break;
            }
            let _ = wait_until_server_ms(next_ms, offset_ms, &cfg, None);
        }
        let now = server_now_ms(offset_ms);
        if now + CONN_KEEPALIVE_STOP_MS >= gate_ms {
            break;
        }
        let send_ms = now;
        let cdt = order_create_datetime(None, offset_ms);
        let sub = match fire_prepared_buy(tx, prepared, &cdt) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("WARN cadence POST: {e}");
                break;
            }
        };
        out.attempts += 1;
        let t0_minus = gate_ms - send_ms;
        let tag = crate::oms::oms_code_tag(&sub.message, &sub.class);
        println!(
            "cadence n={} t0_minus_ms={} ok={} class={} tag={} ttfb_ms={}",
            out.attempts,
            t0_minus,
            sub.ok,
            sub.class.as_str(),
            tag,
            sub.curl_timing
                .starttransfer_ms
                .map(|v| format!("{v:.1}"))
                .unwrap_or_else(|| "null".into()),
        );
        let follow = pre_queue_followup(&sub);
        let backoff = if sub.class == OmsClass::Transient {
            CADENCE_13021_BACKOFF_MS
        } else {
            interval_ms
        };
        out.last = Some(sub);
        out.last_send_ms = Some(send_ms);
        match follow {
            PreQueueFollowup::SkipBurst => {
                out.ok_count += 1;
                out.sat = true;
                println!("cadence sit — skipping W1/W2/W3 (first sit wins)");
                break;
            }
            PreQueueFollowup::AbortHard => {
                out.hard_fail = true;
                println!("cadence hard OMS error — abort before W1/W2/W3");
                break;
            }
            PreQueueFollowup::ContinueBurst => {
                next_ms = server_now_ms(offset_ms) + backoff;
            }
        }
    }
    out
}

/// Same host as the order POST. Chrome impersonate already negotiates HTTP/2 over TLS.
/// Do not use reqwest / `http2_prior_knowledge` (h2c, different JA3).
pub const HEALTH_PATH: &str = "/health";
/// First GET /health at T−60s (or immediately if we arm later).
pub const CONN_WARM_AHEAD_MS: i64 = 60_000;
/// HTTP keepalive interval. LB idle timeouts are often < TCP_KEEPIDLE (30s).
pub const CONN_KEEPALIVE_EVERY_MS: i64 = 10_000;
/// No GET inside the T0 busy-spin (`SEQUENTIAL_RESYNC` last checkpoint is 0.3s).
pub const CONN_KEEPALIVE_STOP_MS: i64 = 300;

#[derive(Clone, Debug, PartialEq)]
pub struct WarmPing {
    pub ok: bool,
    pub status_code: u32,
    pub ttfb_ms: Option<f64>,
    pub total_ms: Option<f64>,
    /// 0 = curl reused the TCP/H2 session.
    pub num_connects: i64,
}

pub fn health_url(base_url: &str) -> String {
    format!("{}{HEALTH_PATH}", base_url.trim_end_matches('/'))
}

/// How long to sleep before the next GET /health. `None` = enter the final T0 wait.
pub fn keepalive_slice_ms(remaining_ms: i64) -> Option<i64> {
    if remaining_ms <= CONN_KEEPALIVE_STOP_MS {
        return None;
    }
    let until_stop = remaining_ms - CONN_KEEPALIVE_STOP_MS;
    Some(until_stop.min(CONN_KEEPALIVE_EVERY_MS).max(1))
}

pub fn ping_oms_health(
    tx: &mut Transport,
    session: &SessionCache,
    base_url: &str,
) -> Result<WarmPing, String> {
    let url = health_url(base_url);
    let resp = tx.get_session(&url, session).map_err(|e| e.to_string())?;
    Ok(WarmPing {
        ok: resp.ok(),
        status_code: resp.status_code,
        ttfb_ms: resp.curl_timing.starttransfer_ms,
        total_ms: resp.curl_timing.total_ms.or(Some(resp.duration_ms)),
        num_connects: resp.num_connects,
    })
}

fn print_warm_ping(ping: &WarmPing, remaining_ms: i64) {
    let reused = ping.num_connects == 0;
    println!(
        "conn keepalive GET {HEALTH_PATH} status={} reused={} num_connects={} ttfb_ms={} remaining_ms={}",
        ping.status_code,
        reused,
        ping.num_connects,
        ping.ttfb_ms
            .map(|v| format!("{v:.1}"))
            .unwrap_or_else(|| "null".into()),
        remaining_ms
    );
}

/// Keep the impersonate curl easy-handle's H2 session alive until just before T0.
/// Does not change `FIRE_EARLY_MS` or W1/W2/W3. Accept-latency is still OMS createDateTime.
pub fn keep_oms_conn_until(
    tx: &mut Transport,
    session: &SessionCache,
    base_url: &str,
    target_ms: i64,
    offset_ms: f64,
    cfg: &WaitConfig,
) -> Vec<WarmPing> {
    keep_oms_from_until(
        tx,
        session,
        base_url,
        target_ms - CONN_WARM_AHEAD_MS,
        target_ms,
        offset_ms,
        cfg,
    )
}

/// GET /health from `from_ms` every 10s until `until_ms` − 300ms.
pub fn keep_oms_from_until(
    tx: &mut Transport,
    session: &SessionCache,
    base_url: &str,
    from_ms: i64,
    until_ms: i64,
    offset_ms: f64,
    cfg: &WaitConfig,
) -> Vec<WarmPing> {
    debug_assert_eq!(FIRE_EARLY_MS, 0.0);
    let mut pings = Vec::new();
    let now = server_now_ms(offset_ms);
    if now < from_ms {
        println!(
            "conn warmup wait until T-{}s (GET {HEALTH_PATH} then every {}s)",
            CONN_WARM_AHEAD_MS / 1000,
            CONN_KEEPALIVE_EVERY_MS / 1000
        );
        let _ = wait_until_server_ms(from_ms, offset_ms, cfg, None);
    }

    loop {
        let now = server_now_ms(offset_ms);
        let rem = until_ms - now;
        if rem <= CONN_KEEPALIVE_STOP_MS {
            break;
        }
        match ping_oms_health(tx, session, base_url) {
            Ok(ping) => {
                print_warm_ping(&ping, rem);
                pings.push(ping);
            }
            Err(e) => eprintln!("WARN conn keepalive GET {HEALTH_PATH}: {e}"),
        }
        let now = server_now_ms(offset_ms);
        let rem = until_ms - now;
        match keepalive_slice_ms(rem) {
            None => break,
            Some(slice) => {
                let wake = now + slice;
                let _ = wait_until_server_ms(wake, offset_ms, cfg, None);
            }
        }
    }
    pings
}

pub fn fire_prepared_buy(
    tx: &mut Transport,
    prepared: &PreparedBuy,
    create_datetime: &str,
) -> Result<SubmitResult, TransportError> {
    let raw = prepared_body_bytes(prepared, create_datetime).ok_or(TransportError {
        code: -1,
        message: "buy template missing; refusing stale dict fire".into(),
    })?;
    let headers = header_refs(prepared);
    let resp = if tx.is_fire_primed() {
        tx.perform_primed_fire(Some(&raw))?
    } else {
        tx.request("POST", &prepared.url, &headers, Some(&raw))?
    };
    Ok(SubmitResult::from_http(&resp))
}

pub fn prime_prepared_buy(
    tx: &mut Transport,
    prepared: &PreparedBuy,
    create_datetime: &str,
) -> Result<(), TransportError> {
    let raw = prepared_body_bytes(prepared, create_datetime).ok_or(TransportError {
        code: -1,
        message: "buy template missing".into(),
    })?;
    let headers = header_refs(prepared);
    tx.prime_fire_post(&prepared.url, &headers, &raw)
}

/// Sequential W1/W2/W3 on one Transport. Wait is server-clock, fire_early=0.
pub fn walk_prepared_buy(
    tx: &mut Transport,
    prepared: &PreparedBuy,
    gate_ms: i64,
    offset_ms: f64,
) -> BurstWalkResult {
    let windows = compute_first_shot_windows(MIN_INTERVAL_MS as f64);
    let cfg = WaitConfig {
        fire_early_ms: FIRE_EARLY_MS,
        ..WaitConfig::default()
    };
    let qty = prepared.quantity;
    walk_first_shot_windows(
        &windows,
        |_window: &BurstWindow| {
            let cdt = order_create_datetime(None, offset_ms);
            match fire_prepared_buy(tx, prepared, &cdt) {
                Ok(sub) => burst_reply_from_submit(&sub, qty),
                Err(e) => BurstFireReply {
                    ok: false,
                    order_id: None,
                    message: e.to_string(),
                    qty,
                    ttfb_ms: None,
                    total_ms: None,
                },
            }
        },
        || server_now_ms(offset_ms) as f64,
        gate_ms as f64,
        |deadline| {
            let _ = wait_until_server_ms(deadline as i64, offset_ms, &cfg, None);
        },
        is_hard_oms_error,
    )
}

fn burst_reply_from_submit(sub: &SubmitResult, qty: i64) -> BurstFireReply {
    BurstFireReply {
        ok: sub.ok,
        order_id: sub.order_id.clone(),
        message: sub.message.clone(),
        qty,
        ttfb_ms: sub.curl_timing.starttransfer_ms,
        total_ms: sub.curl_timing.total_ms,
    }
}

/// Winning sit (W1 or pre-queue) with HTTP timings for the post-fire report.
#[derive(Clone, Debug)]
pub struct SitShot {
    pub order_id: Option<String>,
    pub ttfb_ms: Option<f64>,
    pub total_ms: Option<f64>,
    pub client_send_server_ms: i64,
    pub window: &'static str,
}

#[derive(Clone, Debug)]
pub struct OrderAcceptSnapshot {
    pub create_datetime: Option<String>,
    pub accept_latency_ms: Option<f64>,
    pub rank: Option<i64>,
    pub volume_ahead: Option<i64>,
}

#[derive(Clone, Debug)]
pub struct W1ReportMeta {
    pub session_id: String,
    pub symbol: String,
    pub isin: String,
    pub gate: String,
    pub price: u64,
    pub qty: u64,
}

pub fn new_fire_session_id() -> String {
    Utc::now()
        .with_timezone(&Tehran)
        .format("%Y%m%d-%H%M%S")
        .to_string()
}

pub fn sit_shot_from_submit(
    sub: &SubmitResult,
    client_send_server_ms: i64,
    window: &'static str,
) -> SitShot {
    SitShot {
        order_id: sub.order_id.clone(),
        ttfb_ms: sub.curl_timing.starttransfer_ms,
        total_ms: sub.curl_timing.total_ms,
        client_send_server_ms,
        window,
    }
}

pub fn sit_shot_from_walk(walk: &BurstWalkResult) -> Option<SitShot> {
    let a = walk.attempts.iter().find(|x| x.ok)?;
    Some(SitShot {
        order_id: a.order_id.clone(),
        ttfb_ms: a.ttfb_ms,
        total_ms: a.total_ms,
        client_send_server_ms: a.started_at_ms.round() as i64,
        window: match a.window_index {
            1 => "W1",
            2 => "W2",
            3 => "W3",
            _ => "W?",
        },
    })
}

/// Python `parse_oms_create_datetime_ms` — ISO (7-digit frac ok) or US 12h.
pub fn parse_oms_create_datetime_ms(raw: &str) -> Option<i64> {
    let raw = raw.trim();
    if raw.is_empty() {
        return None;
    }
    if raw.contains('T') {
        let iso = raw.replace('Z', "+00:00");
        if let Some(ms) = parse_iso_oms_ms(&iso) {
            return Some(ms);
        }
    }
    parse_us_oms_ms(raw)
}

fn parse_iso_oms_ms(iso: &str) -> Option<i64> {
    parse_iso_oms_us(iso).map(|us| us.div_euclid(1000))
}

fn parse_iso_oms_us(iso: &str) -> Option<i64> {
    let truncated = truncate_iso_frac(iso);
    if let Ok(dt) = DateTime::parse_from_rfc3339(&truncated) {
        return Some(dt.timestamp_micros());
    }
    let naive = chrono::NaiveDateTime::parse_from_str(&truncated, "%Y-%m-%dT%H:%M:%S%.f")
        .or_else(|_| chrono::NaiveDateTime::parse_from_str(&truncated, "%Y-%m-%dT%H:%M:%S"))
        .ok()?;
    Tehran
        .from_local_datetime(&naive)
        .single()
        .map(|dt| dt.timestamp_micros())
}

/// Epoch microseconds of an OMS `createDateTime`.
/// The broker sends 7 fraction digits (100 ns); the 7th is dropped.
pub fn parse_oms_create_datetime_us(raw: &str) -> Option<i64> {
    let raw = raw.trim();
    if raw.is_empty() {
        return None;
    }
    if raw.contains('T') {
        if let Some(us) = parse_iso_oms_us(&raw.replace('Z', "+00:00")) {
            return Some(us);
        }
    }
    parse_us_oms_ms(raw).map(|ms| ms * 1000)
}

fn truncate_iso_frac(iso: &str) -> String {
    let Some(dot) = iso.find('.') else {
        return iso.to_string();
    };
    let rest = &iso[dot + 1..];
    let digits: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
    let tz: String = rest.chars().skip_while(|c| c.is_ascii_digit()).collect();
    let frac = if digits.len() > 6 { &digits[..6] } else { &digits };
    format!("{}{}{}", &iso[..=dot], frac, tz)
}

fn parse_us_oms_ms(raw: &str) -> Option<i64> {
    let (date, rest) = raw.split_once(", ")?;
    let mut d = date.split('/');
    let month: u32 = d.next()?.parse().ok()?;
    let day: u32 = d.next()?.parse().ok()?;
    let year: i32 = d.next()?.parse().ok()?;
    let (time, ampm) = rest.rsplit_once(' ')?;
    let mut t = time.split(':');
    let mut hour: u32 = t.next()?.parse().ok()?;
    let min: u32 = t.next()?.parse().ok()?;
    let sec: u32 = t.next()?.parse().ok()?;
    match ampm.trim().to_ascii_uppercase().as_str() {
        "PM" if hour != 12 => hour += 12,
        "AM" if hour == 12 => hour = 0,
        "AM" | "PM" => {}
        _ => return None,
    }
    let naive = NaiveDate::from_ymd_opt(year, month, day)?.and_hms_opt(hour, min, sec)?;
    Tehran
        .from_local_datetime(&naive)
        .single()
        .map(|dt| dt.timestamp_millis())
}

/// Python `compute_accept_latency_ms`: OMS createDateTime − client send (server ms).
pub fn compute_accept_latency_ms(server_create: &str, client_send_server_ms: i64) -> Option<f64> {
    let created = parse_oms_create_datetime_ms(server_create)?;
    Some((created - client_send_server_ms) as f64)
}

pub fn extract_server_create_datetime(raw: &Value) -> Option<String> {
    raw.get("createDateTime")
        .or_else(|| raw.get("create_datetime"))
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
}

fn json_i64(v: Option<&Value>) -> Option<i64> {
    let v = v?;
    v.as_i64()
        .or_else(|| v.as_u64().map(|n| n as i64))
        .or_else(|| v.as_f64().map(|n| n as i64))
}

fn order_list_rows(raw: &Value) -> Vec<&Value> {
    if let Some(arr) = raw.as_array() {
        return arr.iter().collect();
    }
    if let Some(arr) = raw.get("orders").and_then(|v| v.as_array()) {
        return arr.iter().collect();
    }
    if let Some(arr) = raw.get("items").and_then(|v| v.as_array()) {
        return arr.iter().collect();
    }
    Vec::new()
}

/// `createDateTime` of each requested order in a GET /core/api/order body, in the order asked.
/// `None` when the order is not in the list or its row has no `createDateTime`.
pub fn create_datetimes_for_order_ids(list: &Value, order_ids: &[String]) -> Vec<Option<String>> {
    let rows = order_list_rows(list);
    order_ids
        .iter()
        .map(|id| find_order_row(&rows, id).and_then(extract_server_create_datetime))
        .collect()
}

fn order_row_id(row: &Value) -> Option<String> {
    row.get("id")
        .or_else(|| row.get("orderId"))
        .and_then(|x| {
            x.as_str()
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .or_else(|| x.as_i64().map(|n| n.to_string()))
        })
}

fn place_order_id(row: &Value) -> Option<String> {
    row.get("orderId")
        .or_else(|| row.get("order_id"))
        .and_then(|x| {
            x.as_str()
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .or_else(|| x.as_i64().map(|n| n.to_string()))
        })
}

fn read_i64_field(v: Option<&Value>) -> Result<Option<i64>, ()> {
    match v {
        None | Some(Value::Null) => Ok(None),
        Some(other) => json_i64(Some(other)).map(Some).ok_or(()),
    }
}

fn fields_from_row(row: &Value) -> (Option<i64>, Option<i64>, Option<&'static str>) {
    let rank = read_i64_field(row.get("orderPlace"));
    let volume = read_i64_field(row.get("volumeAhead"));
    if rank.is_err() || volume.is_err() {
        return (None, None, Some("parse_error"));
    }
    let rank = rank.unwrap_or(None);
    let volume = volume.unwrap_or(None);
    if rank.is_none() {
        (None, None, Some("not_found"))
    } else {
        (rank, volume, None)
    }
}

fn order_place_rows(body: &Value) -> Vec<&Value> {
    if let Some(rows) = body.get("orderPlaces").and_then(|x| x.as_array()) {
        return rows.iter().collect();
    }
    if body.get("orderPlace").is_some() || body.get("volumeAhead").is_some() {
        return vec![body];
    }
    Vec::new()
}

#[derive(Debug, Clone)]
pub struct RankHit {
    pub order_id: String,
    pub rank: Option<i64>,
    pub volume_ahead: Option<i64>,
    pub reason: Option<&'static str>,
}

/// Match each requested id to `orderPlaces[].orderId`.
/// One requested id still accepts a single row that does not echo `orderId`.
/// A missing row, a bad field, or no numeric `orderPlace` is null plus a reason.
/// `0` is returned only when the broker's field itself is the number 0.
pub fn ranks_for_order_ids(body: &Value, order_ids: &[String]) -> Vec<RankHit> {
    let rows = order_place_rows(body);
    order_ids
        .iter()
        .map(|id| {
            let matched = rows.iter().copied().find(|row| {
                place_order_id(row)
                    .as_deref()
                    .map(|row_id| row_id == id)
                    .unwrap_or(false)
            });
            let row = matched.or_else(|| {
                if order_ids.len() == 1 && rows.len() == 1 && place_order_id(rows[0]).is_none() {
                    Some(rows[0])
                } else {
                    None
                }
            });
            let (rank, volume_ahead, reason) = row
                .map(fields_from_row)
                .unwrap_or((None, None, Some("not_found")));
            RankHit {
                order_id: id.clone(),
                rank,
                volume_ahead,
                reason,
            }
        })
        .collect()
}

/// Comma-joined `Order-Id`, the same header the broker UI sends for several ids.
pub fn order_id_header(order_ids: &[String]) -> String {
    order_ids.join(",")
}

fn find_order_row<'a>(rows: &[&'a Value], order_id: &str) -> Option<&'a Value> {
    rows.iter().copied().find(|row| {
        order_row_id(row)
            .as_deref()
            .map(|id| id == order_id)
            .unwrap_or(false)
    })
}

fn get_json(
    tx: &mut Transport,
    url: &str,
    headers: &[(&str, &str)],
) -> Result<Value, String> {
    let resp = tx.request("GET", url, headers, None).map_err(|e| e.to_string())?;
    if !resp.ok() {
        return Err(format!("GET {url} status={}", resp.status_code));
    }
    serde_json::from_slice(&resp.body).map_err(|e| format!("GET {url} json: {e}"))
}

/// GET /core/api/order + GET order-place. Off the send path.
pub fn fetch_order_details(
    tx: &mut Transport,
    session: &SessionCache,
    base_url: &str,
    order_id: &str,
    client_send_server_ms: i64,
) -> Result<OrderAcceptSnapshot, String> {
    let base = base_url.trim_end_matches('/');
    let bearer = format!("Bearer {}", session.access_token);
    let cookie = session.cookie_header();
    let mut headers: Vec<(&str, &str)> = vec![
        ("Accept", "application/json, text/plain, */*"),
        ("Authorization", bearer.as_str()),
        ("Origin", session.origin.as_str()),
        ("Referer", session.referer.as_str()),
    ];
    if !cookie.is_empty() {
        headers.push(("Cookie", cookie.as_str()));
    }
    let list_url = format!("{base}{ORDER_LIST_PATH}");
    let list = get_json(tx, &list_url, &headers)?;
    let rows = order_list_rows(&list);
    let row = find_order_row(&rows, order_id);
    let create_datetime = row.and_then(extract_server_create_datetime);
    let accept_latency_ms = create_datetime
        .as_deref()
        .and_then(|cdt| compute_accept_latency_ms(cdt, client_send_server_ms));

    let mut place_headers = headers.clone();
    place_headers.push(("Order-Id", order_id));
    let place_url = format!("{base}{ORDER_PLACE_PATH}");
    let (rank, volume_ahead) = match get_json(tx, &place_url, &place_headers) {
        Ok(v) => ranks_for_order_ids(&v, &[order_id.to_string()])
            .into_iter()
            .next()
            .map(|hit| (hit.rank, hit.volume_ahead))
            .unwrap_or((None, None)),
        Err(_) => (None, None),
    };

    Ok(OrderAcceptSnapshot {
        create_datetime,
        accept_latency_ms,
        rank,
        volume_ahead,
    })
}

/// Print W1 timings, wait `settle`, GET OMS row, write `/tmp/fire-{session_id}.json`.
/// Failure here must not undo a sit. `FIRE_EARLY_MS` / windows unchanged.
pub fn report_w1_sit(
    tx: &mut Transport,
    session: &SessionCache,
    base_url: &str,
    shot: &SitShot,
    params: &FireParams,
    meta: &W1ReportMeta,
    settle: Duration,
    dest_dir: &Path,
) -> Result<PathBuf, String> {
    debug_assert_eq!(FIRE_EARLY_MS, 0.0);
    let oid = shot.order_id.clone().unwrap_or_default();
    println!("order_id: {oid}");
    println!(
        "W1_ttfb_ms: {}",
        shot.ttfb_ms
            .map(|v| format!("{v:.3}"))
            .unwrap_or_else(|| "null".into())
    );
    println!(
        "W1_total_ms: {}",
        shot.total_ms
            .map(|v| format!("{v:.3}"))
            .unwrap_or_else(|| "null".into())
    );
    if !settle.is_zero() {
        thread::sleep(settle);
    }
    let mut create_datetime: Option<String> = None;
    let mut accept_latency_ms: Option<f64> = None;
    let mut rank: Option<i64> = None;
    let mut volume_ahead: Option<i64> = None;
    if !oid.is_empty() {
        match fetch_order_details(tx, session, base_url, &oid, shot.client_send_server_ms) {
            Ok(order) => {
                create_datetime = order.create_datetime;
                accept_latency_ms = order.accept_latency_ms;
                rank = order.rank;
                volume_ahead = order.volume_ahead;
                println!(
                    "createDateTime: {}",
                    create_datetime.as_deref().unwrap_or("")
                );
                println!(
                    "accept_latency_ms: {:.0}",
                    accept_latency_ms.unwrap_or(0.0)
                );
                println!(
                    "rank: {}",
                    rank.map(|n| n.to_string()).unwrap_or_else(|| "null".into())
                );
                println!(
                    "volume_ahead: {}",
                    volume_ahead
                        .map(|n| n.to_string())
                        .unwrap_or_else(|| "null".into())
                );
            }
            Err(e) => eprintln!("WARN GET order after {} sit: {e}", shot.window),
        }
    } else {
        eprintln!("WARN {} sit had empty order_id — skip GET order", shot.window);
    }
    let report = json!({
        "session_id": meta.session_id,
        "symbol": meta.symbol,
        "isin": meta.isin,
        "gate": meta.gate,
        "price": meta.price,
        "qty": meta.qty,
        "order_id": if oid.is_empty() { Value::Null } else { json!(oid) },
        "window": shot.window,
        "w1_ttfb_ms": shot.ttfb_ms,
        "w1_total_ms": shot.total_ms,
        "client_send_server_ms": shot.client_send_server_ms,
        "fire_offset_ms": params.fire_offset_ms,
        "raw_offset_ms": params.offset.raw_ms,
        "offset_source": params.offset.source.as_str(),
        "clock_warning": params.offset.warning_json(),
        "one_way_ms": params.one_way_ms,
        "drift_ms": params.drift_ms,
        "oms_create_datetime": create_datetime,
        "accept_latency_ms": accept_latency_ms,
        "rank": rank,
        "volume_ahead": volume_ahead,
        "FIRE_EARLY_MS": FIRE_EARLY_MS,
        "engine_build": crate::clock::engine_build(),
        "note": "do_not_apply: accept_latency must not feed fire_early_ms (stays 0)",
    });
    let path = dest_dir.join(format!("fire-{}.json", meta.session_id));
    fs::write(&path, report.to_string()).map_err(|e| format!("write {}: {e}", path.display()))?;
    println!("report saved: {}", path.display());
    Ok(path)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::CurlTiming;
    use crate::oms::OmsClass;

    fn empty_timing() -> CurlTiming {
        CurlTiming {
            namelookup_ms: None,
            connect_ms: None,
            appconnect_ms: None,
            pretransfer_ms: None,
            starttransfer_ms: None,
            total_ms: None,
        }
    }

    fn sub(ok: bool, class: OmsClass, message: &str) -> SubmitResult {
        SubmitResult {
            ok,
            order_id: None,
            message: message.into(),
            class,
            status_code: 200,
            rank: None,
            quantity: None,
            curl_timing: empty_timing(),
            raw: None,
        }
    }

    #[test]
    fn pre_queue_range() {
        assert!(validate_pre_queue_ms(0).is_ok());
        assert!(validate_pre_queue_ms(2200).is_ok());
        assert!(validate_pre_queue_ms(5000).is_ok());
        assert!(validate_pre_queue_ms(10_000).is_ok());
        assert!(validate_pre_queue_ms(2199).is_err());
        assert!(validate_pre_queue_ms(10_001).is_err());
    }

    #[test]
    fn pre_queue_does_not_change_windows() {
        assert_eq!(crate::clock::WINDOW_OFFSETS_MS, [0, 350, 700]);
        assert_eq!(FIRE_EARLY_MS, 0.0);
        assert_eq!(
            pre_queue_followup(&sub(true, OmsClass::Ok, "")),
            PreQueueFollowup::SkipBurst
        );
        assert_eq!(
            pre_queue_followup(&sub(
                false,
                OmsClass::Hard,
                "7002 MoneyBalance"
            )),
            PreQueueFollowup::AbortHard
        );
        assert_eq!(
            pre_queue_followup(&sub(
                false,
                OmsClass::GroupClosed,
                "11000 GroupStateNotAllowError"
            )),
            PreQueueFollowup::ContinueBurst
        );
        assert_eq!(
            pre_queue_followup(&sub(false, OmsClass::GroupClosed, "8702 market not open")),
            PreQueueFollowup::ContinueBurst
        );
        assert_eq!(
            pre_queue_followup(&sub(
                false,
                OmsClass::Transient,
                "13021 OrderIntervalError"
            )),
            PreQueueFollowup::ContinueBurst
        );
    }

    #[test]
    fn cadence_range_and_disabled_walk() {
        assert_eq!(CADENCE_AHEAD_MS, 30_000);
        assert_eq!(CADENCE_INTERVAL_MS, 310);
        assert_eq!(CADENCE_13021_BACKOFF_MS, 300);
        assert!(validate_cadence_ahead_ms(0).is_ok());
        assert!(validate_cadence_ahead_ms(30_000).is_ok());
        assert!(validate_cadence_ahead_ms(60_000).is_ok());
        assert!(validate_cadence_ahead_ms(309).is_err());
        assert!(validate_cadence_ahead_ms(60_001).is_err());
        assert!(validate_cadence_interval_ms(310).is_ok());
        assert!(validate_cadence_interval_ms(299).is_err());
        assert!(validate_cadence_interval_ms(2001).is_err());
        assert_eq!(crate::clock::WINDOW_OFFSETS_MS, [0, 350, 700]);
        assert_eq!(FIRE_EARLY_MS, 0.0);
    }

    #[test]
    fn test_fire_params_formula() {
        let mut params = FireParams::policy_only();
        params.one_way_ms = 4.71;
        params.drift_ms = -0.71;
        params.fire_offset_ms = 4.0;
        params.jitter_ms = 0.4;
        params.rank_uncertainty = 0.4 * 17.5;
        params.valid = true;
        params.price = 18_710;
        params.qty = 26_082;
        params.buying_power = 488_000_000;
        let gate_ms = 1_789_794_900_000u64;
        let fire_at = params.fire_at_local_ms(gate_ms);
        assert_eq!(fire_at + 4, gate_ms);
        assert_eq!(params.fire_early_ms, 0.0);
        assert_eq!(params.w1_offset_ms, 0.0);
        assert_eq!(params.w2_offset_ms, 350.0);
        assert_eq!(params.w3_offset_ms, 700.0);
        assert_eq!(FIRE_EARLY_MS, 0.0);
    }

    #[test]
    fn test_qty_dynamic() {
        let bp: u64 = 488_000_000;
        let price: u64 = 18_710;
        let max_qty: u64 = 100_000;
        let qty = qty_from_buying_power(bp, price, max_qty);
        assert_eq!(qty, 26_082);
        assert_eq!(qty_from_buying_power(bp, price, 1_000), 1_000);
        assert_eq!(qty_from_buying_power(bp, 0, max_qty), 0);
    }

    #[test]
    fn iso_create_datetime_truncates_7_frac() {
        let ms = parse_oms_create_datetime_ms("2026-07-11T09:05:41.6761313+03:30");
        assert!(ms.is_some());
        let send = parse_oms_create_datetime_ms("2026-07-11T09:05:41.0000000+03:30").unwrap();
        let lag = compute_accept_latency_ms("2026-07-11T09:05:41.6761313+03:30", send).unwrap();
        assert!(lag > 600.0 && lag < 800.0, "lag={lag}");
    }

    #[test]
    fn create_datetime_in_microseconds() {
        // A8 on 2026-11-11, as the broker returned it.
        let us = parse_oms_create_datetime_us("2026-11-11T08:45:00.0721522+03:30").unwrap();
        assert_eq!(us, 1_794_374_100_072_152);
        assert_eq!(
            parse_oms_create_datetime_ms("2026-11-11T08:45:00.0721522+03:30").unwrap(),
            1_794_374_100_072
        );
        // no offset in the text means Tehran time; no fraction means a whole second
        assert_eq!(
            parse_oms_create_datetime_us("2026-11-11T08:45:00.5").unwrap(),
            1_794_374_100_500_000
        );
        assert_eq!(
            parse_oms_create_datetime_us("2026-11-11T05:15:00Z").unwrap(),
            1_794_374_100_000_000
        );
        assert_eq!(
            parse_oms_create_datetime_us("11/11/2026, 8:45:00 AM").unwrap(),
            1_794_374_100_000_000
        );
        assert!(parse_oms_create_datetime_us("").is_none());
        assert!(parse_oms_create_datetime_us("soon").is_none());
    }

    #[test]
    fn create_datetimes_follow_the_order_ids() {
        let list = json!({"algoSuffixCharacters": [], "orders": [
            {"id": "b", "createDateTime": "2026-11-11T08:45:00.4400262+03:30"},
            {"id": "a", "createDateTime": "2026-11-11T08:45:00.0721522+03:30"},
            {"id": "c"},
        ]});
        let ids: Vec<String> = ["a", "b", "c", "gone"].iter().map(|s| s.to_string()).collect();
        assert_eq!(
            create_datetimes_for_order_ids(&list, &ids),
            vec![
                Some("2026-11-11T08:45:00.0721522+03:30".to_string()),
                Some("2026-11-11T08:45:00.4400262+03:30".to_string()),
                None,
                None,
            ]
        );
        assert_eq!(create_datetimes_for_order_ids(&json!({"orders": []}), &ids), vec![None; 4]);
    }

    #[test]
    fn ghanzanjan_live_create_datetime() {
        let ms = parse_oms_create_datetime_ms("2026-09-20T08:45:00.4537429+03:30").unwrap();
        let gate = parse_oms_create_datetime_ms("2026-09-20T08:45:00+03:30").unwrap();
        assert!((ms - gate - 453).abs() <= 1);
    }

    #[test]
    fn extract_create_datetime_from_order_row() {
        let row = json!({"createDateTime": "2026-07-11T09:05:41.6761313+03:30"});
        assert_eq!(
            extract_server_create_datetime(&row).as_deref(),
            Some("2026-07-11T09:05:41.6761313+03:30")
        );
        assert!(extract_server_create_datetime(&json!({"isSuccessful": true, "id": "x"})).is_none());
    }

    #[test]
    fn sit_shot_from_w1_walk_keeps_ttfb() {
        let walk = BurstWalkResult {
            attempts: vec![crate::burst::BurstWalkAttempt {
                window_index: 1,
                offset_ms: 0.0,
                started_at_ms: 1_789_881_300_000.0,
                finished_at_ms: 1_789_881_300_040.0,
                ok: true,
                order_id: Some("OID-W1".into()),
                message: String::new(),
                qty: 100,
                inflight_at_start: 1,
                ttfb_ms: Some(22.2),
                total_ms: Some(40.1),
            }],
            max_inflight: 1,
            sat: true,
            hard_fail: false,
            sitting_qty: 100,
            sitting_order_ids: vec!["OID-W1".into()],
        };
        let shot = sit_shot_from_walk(&walk).unwrap();
        assert_eq!(shot.order_id.as_deref(), Some("OID-W1"));
        assert_eq!(shot.ttfb_ms, Some(22.2));
        assert_eq!(shot.total_ms, Some(40.1));
        assert_eq!(shot.window, "W1");
        assert_eq!(FIRE_EARLY_MS, 0.0);
        assert_eq!(crate::clock::WINDOW_OFFSETS_MS, [0, 350, 700]);
    }

    #[test]
    fn w1_report_json_writes_without_get() {
        let dir = tempfile::tempdir().unwrap();
        let mut tx = Transport::new().unwrap();
        let session = SessionCache {
            access_token: "tok".into(),
            expires_at: u64::MAX,
            ..SessionCache::default()
        };
        let shot = SitShot {
            order_id: None,
            ttfb_ms: Some(22.0),
            total_ms: Some(40.0),
            client_send_server_ms: 1_000,
            window: "W1",
        };
        let params = FireParams::policy_only();
        let meta = W1ReportMeta {
            session_id: "20260920-084500".into(),
            symbol: "غزنجان".into(),
            isin: "IRO1ZNJN0001".into(),
            gate: "08:45:00".into(),
            price: 7340,
            qty: 300_000,
        };
        let path = report_w1_sit(
            &mut tx,
            &session,
            "http://127.0.0.1:9",
            &shot,
            &params,
            &meta,
            Duration::ZERO,
            dir.path(),
        )
        .unwrap();
        let v: Value = serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
        assert_eq!(v["session_id"], "20260920-084500");
        assert_eq!(v["w1_ttfb_ms"], 22.0);
        assert_eq!(v["FIRE_EARLY_MS"], 0.0);
        assert_eq!(v["order_id"], Value::Null);
    }

    #[test]
    fn keepalive_slice_stops_inside_t0_spin() {
        assert_eq!(keepalive_slice_ms(CONN_KEEPALIVE_STOP_MS), None);
        assert_eq!(keepalive_slice_ms(200), None);
        assert_eq!(keepalive_slice_ms(301), Some(1));
        assert_eq!(keepalive_slice_ms(5_000), Some(4_700));
        assert_eq!(keepalive_slice_ms(45_000), Some(CONN_KEEPALIVE_EVERY_MS));
        assert_eq!(CONN_WARM_AHEAD_MS, 60_000);
        assert_eq!(CONN_KEEPALIVE_EVERY_MS, 10_000);
        assert_eq!(FIRE_EARLY_MS, 0.0);
        assert_eq!(crate::clock::WINDOW_OFFSETS_MS, [0, 350, 700]);
    }
}

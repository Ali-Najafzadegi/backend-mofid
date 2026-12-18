//! Leg-path barrage. Entered only from `run_barrage_legs`.
//!
//! `schedule_shots`, `read_plan`, `Live`, and the single-symbol submit closure
//! are not used here. Deadlines, the late check, the pool, and the handoff
//! are the same functions the single-symbol path uses.

use super::{
    attach_timing, broker_status_line, buy_from_plan, capture_late_ranks, capture_sit_ranks,
    decide_fire_offset, drive_shots, emit_drive_log, market_row, order_parts, parse_order,
    pool_json, stamp_offset, stamp_resilience, symbols_row, wait_until, write_oms_create,
    PumpHandle, SizeTiming, DRAIN, PUMP_IDLE,
};
use crate::account::{BuyingPower, MONEY_PATH};
use crate::adapt::AdaptiveMode;
use crate::buy::{print_order_plan, OrderPlan, PreparedShots, DEFAULT_COMMISSION};
use crate::clock::{log_offset_decision, server_now_ms};
use crate::conn::{fault_retires_conn, ConnPool, OrderLane, OrderNotice, PoolConfig, TransportFault};
use crate::legs::{
    all_dropped, allocate_legs, apply_leg_class, batch_legs, dropped_summary, leg_outcome,
    notice_id, reconcile_leg_reason, relabel_class, top_outcome, AllocatedLeg,
    LegFire, LegLedger, LegQuote,
};
use crate::oms::{MARKETDATA_PATH, SYMBOLS_SOME_PATH};
use crate::warm_probe::percentile;
use bytes::Bytes;
use crossbeam_channel::{unbounded, Receiver, Sender};
use serde_json::{json, Map, Value};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// `oms::json_u64` is private. Use the barrage helper, which is the same shape.
fn num_u64(value: &Value) -> Option<u64> {
    super::json_u64(value)
}

pub async fn run_barrage_legs(
    cfg: super::BarrageConfig,
    fire: LegFire,
) -> Result<Value, String> {
    if cfg.spacing_ms <= 0 {
        return Err("spacing_ms must be >= 1".into());
    }
    if cfg.burst_end_ms <= cfg.burst_start_ms {
        return Err("burst_end must be after burst_start".into());
    }
    if !cfg.split.measure {
        return Err("leg fire sizes from buying power".into());
    }
    if fire.specs.is_empty() {
        return Err("--leg requires at least one ISIN:symbol:qty".into());
    }
    let pre = crate::clock::apply_sanitize_offset(cfg.fixed_offset_ms, None, cfg.forced_offset, None);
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
    let mut size_mode: Option<SizeReadMode> = None;
    let warm = read_legs(&pool, &cfg, &fire, "warm", &mut size_mode, None).await?;
    timing.warm_buying_ms = Some(warm.buying_ms);
    timing.warm_symbol_ms = Some(warm.symbol_ms);
    emit_book("warm", &warm, fire.min_order_rials, cfg.split.reserve)?;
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
    let fired = match ready_legs(&pool, &cfg, &fire, offset, &mut size_mode, &warm).await? {
        Some(fetch) => {
            timing.ready_buying_ms = Some(fetch.buying_ms);
            timing.ready_symbol_ms = Some(fetch.symbol_ms);
            emit_book("ready", &fetch, fire.min_order_rials, cfg.split.reserve)?;
            fetch
        }
        None => {
            timing.ready_fallback = true;
            eprintln!(
                "WARN ready-anchor size read did not finish by burst_start-500ms; using warm sizing"
            );
            warm.clone()
        }
    };
    let mut report = fire_legs(&pool, &cfg, &fire, &fired, &warm, offset, clock.warning_json()).await?;
    stamp_offset(&mut report, &clock);
    report["clock_gate_warning"] = json!(gate_warning);
    attach_timing(&mut report, &timing, &pool.alpn());
    crate::adapt::stamp_rich_record(&mut report, None);
    capture_late_ranks(&pool, &cfg, &mut report).await;
    Ok(report)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum SizeReadMode {
    Combined,
    PerIsin,
}

impl SizeReadMode {
    fn as_str(self) -> &'static str {
        match self {
            SizeReadMode::Combined => "combined",
            SizeReadMode::PerIsin => "per_isin",
        }
    }
}

#[derive(Clone)]
struct Book {
    buying_power: u64,
    legs: Vec<AllocatedLeg>,
    buying_ms: u64,
    symbol_ms: u64,
    size_read_mode: SizeReadMode,
}

async fn read_legs(
    pool: &ConnPool,
    cfg: &super::BarrageConfig,
    fire: &LegFire,
    anchor: &str,
    remembered: &mut Option<SizeReadMode>,
    warm: Option<&Book>,
) -> Result<Book, String> {
    read_legs_inner(pool, cfg, fire, remembered, warm)
        .await
        .map_err(|err| format!("{anchor} size: {err}"))
}

fn single_market_body(isin: &str) -> Result<Bytes, String> {
    let query = format!(
        "query {{marketData(request: {{ isins: [\"{}\"] }}) {{ symbolIsin symbolName highAllowedPrice lowAllowedPrice bestBuyPrice lastTradedPrice }}}}",
        isin
    );
    Ok(Bytes::from(
        serde_json::to_vec(&json!({ "query": query })).map_err(|e| e.to_string())?,
    ))
}

fn single_symbols_body(isin: &str) -> Result<Bytes, String> {
    Ok(Bytes::from(
        serde_json::to_vec(&json!({ "isins": [isin] })).map_err(|e| e.to_string())?,
    ))
}

fn warn_combined(why: &str) {
    eprintln!("WARN combined size read was not usable ({why}); reading one ISIN at a time");
}

fn combined_gaps(md: &Value, some: &Value, fire: &LegFire) -> Option<String> {
    let mut gaps = Vec::new();
    for spec in &fire.specs {
        if let Err(err) = market_row(md, &spec.isin) {
            gaps.push(err);
            continue;
        }
        if let Err(err) = symbols_row(some, &spec.isin) {
            gaps.push(err);
        }
    }
    if gaps.is_empty() {
        None
    } else {
        Some(gaps.join("; "))
    }
}

fn quote_from_docs(
    spec: &crate::legs::LegSpec,
    md: &Value,
    some: &Value,
    warm: Option<&Book>,
) -> Result<LegQuote, String> {
    let row = market_row(md, &spec.isin)?;
    let high = num_u64(&row["highAllowedPrice"]).unwrap_or(0);
    if high == 0 {
        return Err(format!("highAllowedPrice missing for {}", spec.isin));
    }
    let price = i64::try_from(high)
        .map_err(|_| format!("highAllowedPrice {high} for {} does not fit", spec.isin))?;
    let sym = symbols_row(some, &spec.isin)?;
    let mut max_volume = num_u64(&sym["maxValidBuyVolume"]).unwrap_or(0);
    if max_volume == 0 {
        let kept = warm.and_then(|book| {
            book.legs
                .iter()
                .find(|leg| leg.isin == spec.isin)
                .map(|leg| leg.max_volume)
        });
        match kept {
            Some(kept) if kept > 0 => {
                eprintln!(
                    "WARN ready maxValidBuyVolume missing for {}; keeping warm max_volume {kept}",
                    spec.isin
                );
                max_volume = kept;
            }
            _ => return Err(format!("maxValidBuyVolume missing for {}", spec.isin)),
        }
    }
    Ok(LegQuote {
        isin: spec.isin.clone(),
        symbol: spec.symbol.clone(),
        requested: spec.qty.clone(),
        price,
        max_volume,
    })
}

async fn try_combined(
    pool: &ConnPool,
    cfg: &super::BarrageConfig,
    fire: &LegFire,
) -> Result<(Value, Value), String> {
    let isins: Vec<&str> = fire.specs.iter().map(|spec| spec.isin.as_str()).collect();
    let listed = isins
        .iter()
        .map(|isin| format!("\"{isin}\""))
        .collect::<Vec<_>>()
        .join(", ");
    let query = format!(
        "query {{marketData(request: {{ isins: [{listed}] }}) {{ symbolIsin symbolName highAllowedPrice lowAllowedPrice bestBuyPrice lastTradedPrice }}}}"
    );
    let md_body = Bytes::from(serde_json::to_vec(&json!({ "query": query })).map_err(|e| e.to_string())?);
    let md = pool_json(
        pool,
        &cfg.base_url,
        "POST",
        MARKETDATA_PATH,
        md_body,
        cfg.bearer.as_deref(),
        &cfg.extra_headers,
    )
    .await?;
    let some_body = Bytes::from(
        serde_json::to_vec(&json!({ "isins": isins })).map_err(|e| e.to_string())?,
    );
    let some = pool_json(
        pool,
        &cfg.base_url,
        "POST",
        SYMBOLS_SOME_PATH,
        some_body,
        cfg.bearer.as_deref(),
        &cfg.extra_headers,
    )
    .await?;
    Ok((md, some))
}

async fn read_one_pair(
    pool: &ConnPool,
    cfg: &super::BarrageConfig,
    spec: &crate::legs::LegSpec,
    warm: Option<&Book>,
) -> Result<LegQuote, String> {
    let md_body = single_market_body(&spec.isin)?;
    let md = pool_json(
        pool,
        &cfg.base_url,
        "POST",
        MARKETDATA_PATH,
        md_body,
        cfg.bearer.as_deref(),
        &cfg.extra_headers,
    )
    .await?;
    let some_body = single_symbols_body(&spec.isin)?;
    let some = pool_json(
        pool,
        &cfg.base_url,
        "POST",
        SYMBOLS_SOME_PATH,
        some_body,
        cfg.bearer.as_deref(),
        &cfg.extra_headers,
    )
    .await?;
    quote_from_docs(spec, &md, &some, warm)
}

async fn quotes_per_isin(
    pool: &ConnPool,
    cfg: &super::BarrageConfig,
    fire: &LegFire,
    warm: Option<&Book>,
) -> Result<Vec<LegQuote>, String> {
    let specs = &fire.specs;
    match specs.len() {
        1 => Ok(vec![read_one_pair(pool, cfg, &specs[0], warm).await?]),
        2 => {
            let (a, b) = tokio::join!(
                read_one_pair(pool, cfg, &specs[0], warm),
                read_one_pair(pool, cfg, &specs[1], warm),
            );
            Ok(vec![a?, b?])
        }
        3 => {
            let (a, b, c) = tokio::join!(
                read_one_pair(pool, cfg, &specs[0], warm),
                read_one_pair(pool, cfg, &specs[1], warm),
                read_one_pair(pool, cfg, &specs[2], warm),
            );
            Ok(vec![a?, b?, c?])
        }
        n => Err(format!("--leg accepts at most 3 symbols, got {n}")),
    }
}

async fn read_legs_inner(
    pool: &ConnPool,
    cfg: &super::BarrageConfig,
    fire: &LegFire,
    remembered: &mut Option<SizeReadMode>,
    warm: Option<&Book>,
) -> Result<Book, String> {
    let buying_started = Instant::now();
    let money = pool_json(
        pool,
        &cfg.base_url,
        "GET",
        MONEY_PATH,
        Bytes::new(),
        cfg.bearer.as_deref(),
        &cfg.extra_headers,
    )
    .await?;
    let buying_ms = buying_started.elapsed().as_millis() as u64;
    let buying_power = BuyingPower::from_api(&money).effective_rials();
    let symbol_started = Instant::now();
    let (quotes, mode) = if *remembered == Some(SizeReadMode::PerIsin) {
        (
            quotes_per_isin(pool, cfg, fire, warm).await?,
            SizeReadMode::PerIsin,
        )
    } else {
        match try_combined(pool, cfg, fire).await {
            Ok((md, some)) => match combined_gaps(&md, &some, fire) {
                Some(why) => {
                    warn_combined(&why);
                    *remembered = Some(SizeReadMode::PerIsin);
                    (
                        quotes_per_isin(pool, cfg, fire, warm).await?,
                        SizeReadMode::PerIsin,
                    )
                }
                None => {
                    let mut quotes = Vec::with_capacity(fire.specs.len());
                    for spec in &fire.specs {
                        quotes.push(quote_from_docs(spec, &md, &some, warm)?);
                    }
                    *remembered = Some(SizeReadMode::Combined);
                    (quotes, SizeReadMode::Combined)
                }
            },
            Err(why) => {
                warn_combined(&why);
                *remembered = Some(SizeReadMode::PerIsin);
                (
                    quotes_per_isin(pool, cfg, fire, warm).await?,
                    SizeReadMode::PerIsin,
                )
            }
        }
    };
    let legs = allocate_legs(
        buying_power,
        cfg.split.reserve,
        fire.min_order_rials,
        &quotes,
    )?;
    Ok(Book {
        buying_power,
        legs,
        buying_ms,
        symbol_ms: symbol_started.elapsed().as_millis() as u64,
        size_read_mode: mode,
    })
}

fn emit_book(anchor: &str, book: &Book, min_order_rials: u64, reserve: f64) -> Result<(), String> {
    eprintln!(
        "size read {anchor} buying-power {} ms",
        book.buying_ms
    );
    eprintln!("size read {anchor} symbol {} ms", book.symbol_ms);
    eprintln!(
        "size read {anchor} mode {}",
        book.size_read_mode.as_str()
    );
    for leg in &book.legs {
        eprintln!(
            "leg {} isin={} symbol={} requested={} qty={} price={} committed={}",
            leg.leg,
            leg.isin,
            leg.symbol,
            leg.requested.as_log(),
            leg.qty,
            leg.price,
            leg.committed,
        );
        if leg.reduced {
            eprintln!(
                "WARN leg {} qty {} below requested {} affordable={} max_volume={} price={} isin={} symbol={}",
                leg.leg,
                leg.qty,
                leg.requested.as_log(),
                leg.affordable,
                leg.max_volume,
                leg.price,
                leg.isin,
                leg.symbol,
            );
        }
        if let Some(reason) = &leg.dropped_reason {
            eprintln!(
                "WARN leg {} dropped isin={} symbol={} requested={} qty={} price={} order_value={} min_order_rials={} reason={}",
                leg.leg,
                leg.isin,
                leg.symbol,
                leg.requested.as_log(),
                leg.qty,
                leg.price,
                leg.order_value,
                min_order_rials,
                reason,
            );
        }
        print_order_plan(anchor, &order_plan(book.buying_power, reserve, leg));
    }
    if all_dropped(&book.legs) {
        return Err(format!("{anchor}: {}", dropped_summary(&book.legs)));
    }
    Ok(())
}

fn order_plan(buying_power: u64, reserve: f64, leg: &AllocatedLeg) -> OrderPlan {
    OrderPlan {
        mode: "leg".into(),
        buying_power,
        reserve_pct: reserve,
        reserve_rials: ((buying_power as f64) * reserve / 100.0).round() as i64,
        price: leg.price,
        unit_cost: (leg.price as f64) * (1.0 + DEFAULT_COMMISSION),
        n_orders: 1,
        qty_each: leg.qty,
        total_value: if leg.dropped { 0 } else { leg.total_value },
        committed: leg.committed,
        unused: (buying_power as i64).saturating_sub(leg.committed),
        capped: leg.capped,
        max_volume: leg.max_volume,
        symbol_name: leg.symbol.clone(),
        isin: leg.isin.clone(),
    }
}

async fn ready_legs(
    pool: &ConnPool,
    cfg: &super::BarrageConfig,
    fire: &LegFire,
    offset: f64,
    remembered: &mut Option<SizeReadMode>,
    warm: &Book,
) -> Result<Option<Book>, String> {
    let deadline = cfg.burst_start_ms - 500;
    let now = server_now_ms(offset);
    if now >= deadline {
        return Ok(None);
    }
    let budget = Duration::from_millis((deadline - now) as u64);
    match tokio::time::timeout(
        budget,
        read_legs(pool, cfg, fire, "ready", remembered, Some(warm)),
    )
    .await
    {
        Ok(Ok(book)) => Ok(Some(book)),
        Ok(Err(err)) => Err(err),
        Err(_) => Ok(None),
    }
}

struct LegRt {
    alloc: AllocatedLeg,
    plan: OrderPlan,
    ledger: LegLedger,
    shots: Option<PreparedShots>,
    parts: Option<Arc<http::request::Parts>>,
}

struct LegShot {
    notice_id: u64,
    index: u64,
    leg: usize,
    isin: String,
    symbol: String,
    scheduled_ms: i64,
    sent_ms: Option<i64>,
    conn_id: Option<usize>,
    conn_gen: Option<u64>,
    class: String,
    order_id: Option<String>,
    response_ms: Option<i64>,
    http_status: Option<u16>,
    fault: Option<TransportFault>,
    broker_message: String,
    oms_create_datetime: Option<String>,
    late_us: Option<u64>,
    miss_branch: Option<String>,
}

struct State {
    legs: Vec<LegRt>,
    rows: Vec<LegShot>,
    cursor: usize,
    process_reason: String,
}

struct LiveLegs {
    stop: AtomicBool,
    inflight: AtomicUsize,
    closes: AtomicUsize,
    sent_posts: AtomicUsize,
    saturated_posts: AtomicUsize,
    send_us: Mutex<Vec<f64>>,
    state: Mutex<State>,
    pool: ConnPool,
    min_live: Option<usize>,
    orders: u64,
    mode: crate::legs::LegMode,
    hold_max_ms: u64,
}

fn write_process_stop(st: &mut State, stop: &AtomicBool, reason: &str) {
    if st.process_reason.is_empty() {
        st.process_reason = reason.to_string();
    }
    stop.store(true, Ordering::Release);
}

fn floor_label(pool: &ConnPool, min_live: Option<usize>) -> String {
    if let Some(code) = pool.goaway_code() {
        return format!("goaway {code}");
    }
    if min_live.is_some() {
        "min_live".into()
    } else {
        "majority_dead".into()
    }
}

fn finish_if_idle(st: &mut State, stop: &AtomicBool, orders: u64) {
    if st
        .legs
        .iter()
        .any(|leg| !leg.alloc.dropped && !leg.ledger.finished)
    {
        return;
    }
    if st.process_reason.is_empty() {
        let live: Vec<&LegRt> = st.legs.iter().filter(|leg| !leg.alloc.dropped).collect();
        let all_sat = !live.is_empty()
            && live.iter().all(|leg| orders > 0 && leg.ledger.ok_count >= orders);
        st.process_reason = if all_sat {
            "sits".to_string()
        } else {
            "legs finished".to_string()
        };
    }
    stop.store(true, Ordering::Release);
}

fn active_flags(legs: &[LegRt]) -> Vec<bool> {
    legs.iter()
        .map(|leg| !leg.alloc.dropped && !leg.ledger.finished)
        .collect()
}

impl LiveLegs {
    fn on_miss(&self, index: u64, scheduled: i64) {
        let mut st = self.state.lock().expect("legs");
        let active = active_flags(&st.legs);
        let chosen = batch_legs(self.mode, &active, &mut st.cursor);
        let meta: Vec<(usize, String, String)> = chosen
            .iter()
            .map(|&i| (i, st.legs[i].alloc.isin.clone(), st.legs[i].alloc.symbol.clone()))
            .collect();
        for (leg_i, isin, symbol) in meta {
            st.rows.push(blank_shot(
                notice_id(index, leg_i as u16),
                index,
                leg_i,
                isin,
                symbol,
                scheduled,
                "missed",
            ));
        }
    }

    /// An unanswered order for this leg that was sent at most `hold_max_ms` ago.
    /// A handoff that has not flushed yet counts as recent.
    fn leg_is_held(&self, leg_i: usize, scheduled: i64) -> bool {
        let st = self.state.lock().expect("legs");
        let max = self.hold_max_ms as i64;
        st.rows.iter().any(|row| {
            if row.leg != leg_i || row.class != "inflight" {
                return false;
            }
            match row.sent_ms {
                None => true,
                Some(sent) => scheduled.saturating_sub(sent) <= max,
            }
        })
    }

    fn on_submit<const HOLD: bool>(
        &self,
        index: u64,
        scheduled: i64,
        lanes: &[OrderLane],
        cursor: &AtomicUsize,
        tx: &Sender<OrderNotice>,
        detach: bool,
        offset: f64,
    ) -> super::ShotSend {
        if self.pool.too_few_live(self.min_live) {
            let label = floor_label(&self.pool, self.min_live);
            let mut st = self.state.lock().expect("legs");
            write_process_stop(&mut st, &self.stop, &label);
            return super::ShotSend::Stop;
        }
        let chosen = {
            let mut st = self.state.lock().expect("legs");
            let active = active_flags(&st.legs);
            let chosen = batch_legs(self.mode, &active, &mut st.cursor);
            if chosen.is_empty() {
                finish_if_idle(&mut st, &self.stop, self.orders);
                return super::ShotSend::Stop;
            }
            chosen
        };
        let mut any_sent = false;
        let mut any_saturated = false;
        for leg_i in chosen {
            if HOLD && self.leg_is_held(leg_i, scheduled) {
                let mut st = self.state.lock().expect("legs");
                if let Some(leg) = st.legs.get(leg_i) {
                    if !leg.alloc.dropped && !leg.ledger.finished {
                        let isin = leg.alloc.isin.clone();
                        let symbol = leg.alloc.symbol.clone();
                        st.rows.push(blank_shot(
                            notice_id(index, leg_i as u16),
                            index,
                            leg_i,
                            isin,
                            symbol,
                            scheduled,
                            "held",
                        ));
                    }
                }
                continue;
            }
            let armed = {
                let st = self.state.lock().expect("legs");
                match st.legs.get(leg_i) {
                    Some(leg) if !leg.alloc.dropped && !leg.ledger.finished => leg
                        .shots
                        .as_ref()
                        .zip(leg.parts.as_ref())
                        .map(|(shots, parts)| {
                            (
                                shots.body_for_unix_ms(scheduled),
                                Arc::clone(parts),
                                leg.alloc.isin.clone(),
                                leg.alloc.symbol.clone(),
                            )
                        }),
                    _ => None,
                }
            };
            let Some((body, parts, isin, symbol)) = armed else {
                continue;
            };
            let id = notice_id(index, leg_i as u16);
            {
                let mut st = self.state.lock().expect("legs");
                st.rows.push(blank_shot(
                    id, index, leg_i, isin, symbol, scheduled, "inflight",
                ));
            }
            self.inflight.fetch_add(1, Ordering::AcqRel);
            let t0 = Instant::now();
            let submitted = if detach {
                self.pool
                    .handoff_order(lanes, cursor, id, parts, body, offset, tx)
            } else {
                self.pool
                    .try_submit_order(id, (*parts).clone(), body, offset, tx)
            };
            let handoff_us = t0.elapsed().as_micros() as f64;
            match submitted {
                Ok((conn, gen)) => {
                    self.sent_posts.fetch_add(1, Ordering::AcqRel);
                    self.send_us.lock().expect("send_us").push(handoff_us);
                    if let Some(row) = self
                        .state
                        .lock()
                        .expect("legs")
                        .rows
                        .iter_mut()
                        .rev()
                        .find(|row| row.notice_id == id)
                    {
                        row.conn_id = Some(conn);
                        row.conn_gen = Some(gen);
                    }
                    any_sent = true;
                }
                Err(err) if err.is_saturated() => {
                    self.inflight.fetch_sub(1, Ordering::AcqRel);
                    self.saturated_posts.fetch_add(1, Ordering::AcqRel);
                    self.send_us.lock().expect("send_us").push(handoff_us);
                    if let Some(row) = self
                        .state
                        .lock()
                        .expect("legs")
                        .rows
                        .iter_mut()
                        .rev()
                        .find(|row| row.notice_id == id)
                    {
                        row.class = "saturated".into();
                    }
                    any_saturated = true;
                }
                Err(err) => {
                    self.inflight.fetch_sub(1, Ordering::AcqRel);
                    let mut st = self.state.lock().expect("legs");
                    st.rows.retain(|row| row.notice_id != id);
                    if self.pool.too_few_live(self.min_live) || err.to_string().contains("no live")
                    {
                        let label = floor_label(&self.pool, self.min_live);
                        write_process_stop(&mut st, &self.stop, &label);
                    } else {
                        write_process_stop(&mut st, &self.stop, "submit");
                    }
                    return super::ShotSend::Stop;
                }
            }
        }
        if any_sent {
            super::ShotSend::Sent
        } else if any_saturated {
            super::ShotSend::Saturated
        } else {
            let mut st = self.state.lock().expect("legs");
            finish_if_idle(&mut st, &self.stop, self.orders);
            if self.stop.load(Ordering::Acquire) {
                super::ShotSend::Stop
            } else {
                super::ShotSend::Sent
            }
        }
    }

    fn on_notice(&self, notice: OrderNotice) {
        let mut lines = Vec::new();
        {
            let mut st = self.state.lock().expect("legs");
            match notice {
                OrderNotice::Flushed { shot, sent_ms, .. } => {
                    if let Some(row) = st.rows.iter_mut().find(|row| row.notice_id == shot) {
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
                    self.inflight.fetch_sub(1, Ordering::AcqRel);
                    let parsed = parse_order(status, &body);
                    let leg_at = st
                        .rows
                        .iter()
                        .find(|row| row.notice_id == shot)
                        .map(|row| row.leg);
                    let qty = leg_at
                        .and_then(|leg_i| st.legs.get(leg_i).map(|leg| leg.alloc.qty))
                        .unwrap_or(0);
                    if let Some(row) = st.rows.iter_mut().find(|row| row.notice_id == shot) {
                        row.class = parsed.class.into();
                        row.order_id = parsed.order_id.clone();
                        row.response_ms = Some(response_ms);
                        row.http_status = Some(status);
                        row.conn_id = Some(conn_id);
                        if !parsed.message.is_empty() {
                            row.broker_message = parsed.message.clone();
                        }
                        row.oms_create_datetime = parsed.oms_create_datetime.clone();
                        if let Some(line) = broker_status_line(
                            status,
                            row.index,
                            parsed.class,
                            body.len(),
                            parsed.http_stop,
                        ) {
                            lines.push(format!(
                                "{line} leg={} isin={} symbol={}",
                                row.leg, row.isin, row.symbol
                            ));
                        }
                        if parsed.class == "unknown" && !parsed.message.is_empty() {
                            lines.push(format!(
                                "WARN broker shot={} class=unknown message={} leg={} isin={} symbol={}",
                                row.index, parsed.message, row.leg, row.isin, row.symbol
                            ));
                        }
                        if parsed.class == "ok" {
                            lines.push(format!(
                                "sit order_id={} shot={} scheduled_ms={} sent_ms={} response_ms={} qty={} leg={} isin={} symbol={}",
                                row.order_id.as_deref().unwrap_or(""),
                                row.index,
                                row.scheduled_ms,
                                row.sent_ms.unwrap_or(0),
                                response_ms,
                                qty,
                                row.leg,
                                row.isin,
                                row.symbol,
                            ));
                        }
                    }
                    if parsed.http_stop {
                        write_process_stop(&mut st, &self.stop, parsed.class);
                    } else if let Some(leg_i) = leg_at {
                        if let Some(leg) = st.legs.get_mut(leg_i) {
                            apply_leg_class(&mut leg.ledger, parsed.class);
                        }
                        finish_if_idle(&mut st, &self.stop, self.orders);
                    }
                }
                OrderNotice::Failed {
                    shot,
                    conn_id,
                    message: _,
                    goaway,
                    fault,
                } => {
                    self.inflight.fetch_sub(1, Ordering::AcqRel);
                    let gen = self.pool.conn_generation(conn_id);
                    if let Some(row) = st.rows.iter_mut().find(|row| row.notice_id == shot) {
                        row.class = "transport".into();
                        row.conn_id = Some(conn_id);
                        if row.conn_gen.is_none() {
                            row.conn_gen = Some(gen);
                        }
                        row.fault = Some(fault.clone());
                    }
                    if fault_retires_conn(&fault.kind) {
                        self.pool.retire_slot(conn_id);
                        self.pool.promote_spare(conn_id);
                        self.closes.fetch_add(1, Ordering::AcqRel);
                        let code = goaway.or(fault.remembered_goaway).or_else(|| {
                            if fault.kind == "goaway" {
                                fault.h2_code
                            } else {
                                None
                            }
                        });
                        if let Some(code) = code {
                            write_process_stop(&mut st, &self.stop, &format!("goaway {code}"));
                        }
                        if self.pool.too_few_live(self.min_live) {
                            let label = floor_label(&self.pool, self.min_live);
                            write_process_stop(&mut st, &self.stop, &label);
                        }
                    }
                }
            }
        }
        for line in lines {
            eprintln!("{line}");
        }
    }
}

fn blank_shot(
    notice_id: u64,
    index: u64,
    leg: usize,
    isin: String,
    symbol: String,
    scheduled_ms: i64,
    class: &str,
) -> LegShot {
    LegShot {
        notice_id,
        index,
        leg,
        isin,
        symbol,
        scheduled_ms,
        sent_ms: None,
        conn_id: None,
        conn_gen: None,
        class: class.into(),
        order_id: None,
        response_ms: None,
        http_status: None,
        fault: None,
        broker_message: String::new(),
        oms_create_datetime: None,
        late_us: None,
        miss_branch: None,
    }
}

fn arm_legs(cfg: &super::BarrageConfig, book: &Book, orders: u64, max_unknown: u64) -> Result<Vec<LegRt>, String> {
    let mut legs = Vec::with_capacity(book.legs.len());
    for alloc in &book.legs {
        let plan = order_plan(book.buying_power, cfg.split.reserve, alloc);
        let (shots, parts) = if alloc.dropped {
            (None, None)
        } else {
            let mut prepared = buy_from_plan(&cfg.base_url, cfg.bearer.as_deref(), &cfg.split, &plan)?;
            for (key, value) in &cfg.extra_headers {
                if !prepared
                    .headers
                    .iter()
                    .any(|(have, _)| have.eq_ignore_ascii_case(key))
                {
                    prepared.headers.push((key.clone(), value.clone()));
                }
            }
            let shots = PreparedShots::build(&prepared, cfg.burst_start_ms, cfg.burst_end_ms)?;
            let parts = Arc::new(order_parts(&cfg.base_url, &prepared)?);
            (Some(shots), Some(parts))
        };
        let mut ledger = LegLedger::fresh(orders, max_unknown);
        if alloc.dropped {
            ledger.finished = true;
        }
        legs.push(LegRt {
            alloc: alloc.clone(),
            plan,
            ledger,
            shots,
            parts,
        });
    }
    Ok(legs)
}

fn deadline_count(cfg: &super::BarrageConfig) -> u64 {
    let mut n = 0u64;
    let mut index = 0u64;
    while index < cfg.max_shots {
        let scheduled = cfg
            .burst_start_ms
            .saturating_add(index as i64 * cfg.spacing_ms);
        if scheduled >= cfg.burst_end_ms {
            break;
        }
        n += 1;
        index += 1;
    }
    n
}

async fn fire_legs(
    pool: &ConnPool,
    cfg: &super::BarrageConfig,
    fire: &LegFire,
    fired: &Book,
    warm: &Book,
    offset: f64,
    clock_warning: Option<Value>,
) -> Result<Value, String> {
    if fire.mode == crate::legs::LegMode::Rotate {
        let deadlines = deadline_count(cfg);
        let active = fired.legs.iter().filter(|leg| !leg.dropped).count() as u64;
        if deadlines < active {
            eprintln!(
                "WARN rotate: {deadlines} deadlines for {active} legs; legs beyond {deadlines} get no order"
            );
        }
    }
    let armed = arm_legs(cfg, fired, fire.orders, cfg.max_consecutive_unknown)?;
    pool.freeze_reconnects();
    pool.arm_burst_reconnect(cfg.burst_end_ms, offset);
    let (tx, rx) = unbounded();
    let live = Arc::new(LiveLegs {
        stop: AtomicBool::new(false),
        inflight: AtomicUsize::new(0),
        closes: AtomicUsize::new(0),
        sent_posts: AtomicUsize::new(0),
        saturated_posts: AtomicUsize::new(0),
        send_us: Mutex::new(Vec::new()),
        state: Mutex::new(State {
            legs: armed,
            rows: Vec::new(),
            cursor: 0,
            process_reason: String::new(),
        }),
        pool: pool.clone(),
        min_live: cfg.min_live_conns,
        orders: fire.orders,
        mode: fire.mode,
        hold_max_ms: fire.hold_max_ms,
    });
    let map_mono = Instant::now();
    let map_server = server_now_ms(offset);
    let pumping = Arc::new(AtomicBool::new(true));
    let live_pump = Arc::clone(&live);
    let rx_pump = rx.clone();
    let pump_handle = if cfg.pump == super::PumpMode::Block {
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
                drain_notices(&rx_pump, &live_pump);
                tokio::task::yield_now().await;
            }
            drain_notices(&rx_pump, &live_pump);
        }))
    };
    let live_miss = Arc::clone(&live);
    let live_submit = Arc::clone(&live);
    let lanes: Vec<OrderLane> = if cfg.detach_writes {
        pool.order_lanes()
    } else {
        Vec::new()
    };
    let lane_cursor = AtomicUsize::new(0);
    let tx_submit = tx.clone();
    let detach = cfg.detach_writes;
    let stats = if fire.hold_inflight {
        drive_shots(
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
            None,
            || {},
            move |index, scheduled| live_miss.on_miss(index, scheduled),
            move |index, scheduled| {
                live_submit.on_submit::<true>(
                    index,
                    scheduled,
                    &lanes,
                    &lane_cursor,
                    &tx_submit,
                    detach,
                    offset,
                )
            },
        )
        .await?
    } else {
        drive_shots(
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
            None,
            || {},
            move |index, scheduled| live_miss.on_miss(index, scheduled),
            move |index, scheduled| {
                live_submit.on_submit::<false>(
                    index,
                    scheduled,
                    &lanes,
                    &lane_cursor,
                    &tx_submit,
                    detach,
                    offset,
                )
            },
        )
        .await?
    };
    emit_drive_log(&stats, cfg.pump.as_str());
    pumping.store(false, Ordering::Release);
    match pump_handle {
        PumpHandle::Spin(task) => {
            let _ = task.await;
        }
        PumpHandle::Block(handle) => {
            let _ = tokio::task::spawn_blocking(move || handle.join()).await;
        }
    }
    let drain_until = Instant::now() + DRAIN;
    while live.inflight.load(Ordering::Acquire) > 0 && Instant::now() < drain_until {
        drain_notices(&rx, &live);
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
    drain_notices(&rx, &live);
    let (mut rows, legs, process_reason) = {
        let mut st = live.state.lock().expect("legs");
        (
            std::mem::take(&mut st.rows),
            legs_snapshot(&st.legs),
            st.process_reason.clone(),
        )
    };
    for note in &stats.notes {
        for row in rows.iter_mut().filter(|row| row.index == note.index) {
            row.late_us = Some(note.late_us);
            row.miss_branch = note.miss_branch.map(str::to_string);
        }
    }
    let send_us = live.send_us.lock().expect("send_us").clone();
    let mut report = build_report(
        &mut rows,
        &legs,
        &process_reason,
        clock_warning,
        fire,
        cfg.split.max_sits,
        warm,
        fired.buying_power,
        cfg.split.reserve,
        fired.size_read_mode.as_str(),
    );
    report["drive"] = json!({
        "submitted": live.sent_posts.load(Ordering::Acquire),
        "missed": stats.missed,
        "saturated": live.saturated_posts.load(Ordering::Acquire),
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
    let flush_lag_ms: Vec<f64> = rows
        .iter()
        .filter_map(|row| row.sent_ms.map(|sent| (sent - row.scheduled_ms) as f64))
        .collect();
    report["flush_lag_ms"] = json!({
        "p50": percentile(&flush_lag_ms, 0.50),
        "p99": percentile(&flush_lag_ms, 0.99),
        "n": flush_lag_ms.len(),
    });
    report["closes"] = json!(live.closes.load(Ordering::Acquire));
    report["offset_ms"] = json!(offset);
    report["adaptive_mode"] = json!(AdaptiveMode::Off.as_str());
    let _ = tx;
    capture_sit_ranks(pool, cfg, &mut report).await;
    stamp_resilience(&mut report, pool, cfg.min_live_conns);
    Ok(report)
}

struct LegSnap {
    alloc: AllocatedLeg,
    plan: OrderPlan,
    reason: String,
}

fn legs_snapshot(legs: &[LegRt]) -> Vec<LegSnap> {
    legs.iter()
        .map(|leg| LegSnap {
            alloc: leg.alloc.clone(),
            plan: leg.plan.clone(),
            reason: leg.ledger.reason.clone(),
        })
        .collect()
}

fn build_report(
    rows: &mut [LegShot],
    legs: &[LegSnap],
    process_reason: &str,
    clock_warning: Option<Value>,
    fire: &LegFire,
    max_sits: Option<u64>,
    warm: &Book,
    buying_power: u64,
    reserve: f64,
    size_read_mode: &str,
) -> Value {
    rows.sort_by(|a, b| (a.index, a.leg).cmp(&(b.index, b.leg)));
    let mut reasons = Vec::with_capacity(legs.len());
    for (i, leg) in legs.iter().enumerate() {
        let saw_block = rows
            .iter()
            .any(|row| row.leg == i && (row.class == "7002" || row.class == "7005"));
        let saw_hard = rows.iter().any(|row| row.leg == i && row.class == "hard");
        let ok_count = rows.iter().filter(|row| row.leg == i && row.class == "ok").count() as u64;
        reasons.push(reconcile_leg_reason(
            &leg.reason,
            ok_count,
            fire.orders,
            saw_block,
            saw_hard,
        ));
    }
    let ok_legs: Vec<bool> = (0..legs.len())
        .map(|i| rows.iter().any(|row| row.leg == i && row.class == "ok"))
        .collect();
    for row in rows.iter_mut() {
        row.class = relabel_class(ok_legs.get(row.leg).copied().unwrap_or(false), &row.class).into();
    }
    let mut counts = Map::new();
    for row in rows.iter() {
        let n = counts.get(&row.class).and_then(|v| v.as_u64()).unwrap_or(0);
        counts.insert(row.class.clone(), json!(n + 1));
    }
    let interval: Vec<&LegShot> = rows.iter().filter(|row| row.class == "13021").collect();
    let oks: Vec<&LegShot> = rows.iter().filter(|row| row.class == "ok").collect();
    let any_ok = !oks.is_empty();
    let mut leg_objects = Vec::with_capacity(legs.len());
    let mut any_leg_hard = false;
    let mut legs_sat = 0u64;
    let mut double_sit_legs = Vec::new();
    for (i, leg) in legs.iter().enumerate() {
        let ok_count = rows.iter().filter(|row| row.leg == i && row.class == "ok").count() as u64;
        let (outcome, stop_reason) = if leg.alloc.dropped {
            ("dropped", None)
        } else {
            leg_outcome(false, ok_count, reasons.get(i).map(String::as_str).unwrap_or(""), process_reason)
        };
        if outcome == "hard" {
            any_leg_hard = true;
        }
        if outcome == "sit" {
            legs_sat += 1;
        }
        let first_ok = rows
            .iter()
            .filter(|row| row.leg == i && row.class == "ok")
            .map(|row| row.index)
            .min();
        let shots_sent = rows
            .iter()
            .filter(|row| {
                row.leg == i
                    && row.class != "missed"
                    && row.class != "saturated"
                    && row.class != "held"
            })
            .count();
        let extra_sits = if ok_count > 1 { ok_count - 1 } else { 0 };
        if ok_count > 1 {
            double_sit_legs.push(i);
            eprintln!(
                "WARN leg {i} isin={} sat {ok_count} times",
                leg.alloc.isin
            );
        }
        leg_objects.push(json!({
            "leg": i,
            "isin": leg.alloc.isin,
            "symbol": leg.alloc.symbol,
            "requested_qty": leg.alloc.requested.as_json(),
            "qty": leg.alloc.qty,
            "price": leg.alloc.price,
            "max_valid_buy_volume": leg.alloc.max_volume,
            "order_value": leg.alloc.order_value,
            "committed": leg.alloc.committed,
            "ok_count": ok_count,
            "extra_sits": extra_sits,
            "outcome": outcome,
            "stop_reason": stop_reason,
            "dropped_reason": leg.alloc.dropped_reason,
            "first_ok_index": first_ok,
            "shots_sent": shots_sent,
        }));
    }
    let outcome = top_outcome(any_ok, process_reason, any_leg_hard);
    let ok_count = oks.len() as u64;
    let fired_legs = legs.iter().filter(|leg| !leg.alloc.dropped).count() as u64;
    let n_orders = fired_legs.saturating_mul(fire.orders);
    if ok_count > n_orders {
        eprintln!("WARN ok_count {ok_count} exceeds n_orders {n_orders}");
    }
    let shots: Vec<Value> = rows.iter().map(shot_json).collect();
    let sits: Vec<Value> = oks
        .iter()
        .map(|row| {
            let qty = legs.get(row.leg).map(|leg| leg.alloc.qty).unwrap_or(0);
            let mut sit = json!({
                "order_id": row.order_id,
                "index": row.index,
                "scheduled_ms": row.scheduled_ms,
                "sent_ms": row.sent_ms,
                "response_ms": row.response_ms,
                "qty": qty,
                "leg": row.leg,
                "isin": row.isin,
                "symbol": row.symbol,
            });
            write_oms_create(&mut sit, row.oms_create_datetime.as_deref());
            sit
        })
        .collect();
    let sit_qty_total: u64 = sits
        .iter()
        .filter_map(|sit| sit.get("qty").and_then(|v| v.as_u64()))
        .sum();
    let sit_rials_committed: i64 = oks.iter().map(|row| {
        legs.get(row.leg).map(|leg| leg.alloc.total_value).unwrap_or(0)
    }).sum();
    let t_open = rows.iter().find(|row| row.class == "ok" && row.sent_ms.is_some());
    let size = legs
        .first()
        .map(|leg| leg.plan.to_json())
        .unwrap_or(Value::Null);
    let size_warm = warm
        .legs
        .first()
        .map(|leg| order_plan(warm.buying_power, reserve, leg).to_json())
        .unwrap_or(Value::Null);
    let _ = buying_power;
    json!({
        "shots": shots,
        "counts": counts,
        "saturated_count": rows.iter().filter(|row| row.class == "saturated").count(),
        "count_13021": interval.len(),
        "first_13021_ms": interval.first().and_then(|row| row.response_ms),
        "last_13021_ms": interval.last().and_then(|row| row.response_ms),
        "first_ok": oks.first().map(|row| json!({
            "index": row.index,
            "scheduled_ms": row.scheduled_ms,
            "sent_ms": row.sent_ms,
            "response_ms": row.response_ms,
            "conn_id": row.conn_id,
            "order_id": row.order_id,
        })),
        "ok_count": ok_count,
        "n_orders": n_orders,
        "max_sits": max_sits,
        "sits": sits,
        "sit_qty_total": sit_qty_total,
        "sit_rials_committed": sit_rials_committed,
        "warn_ok_over_plan": ok_count > n_orders,
        "size": size,
        "size_warm": size_warm,
        "size_legs": size_legs_json(legs),
        "t_open": t_open.map(|row| json!({
            "shot": row.index,
            "sent_ms": row.sent_ms,
            "scheduled_ms": row.scheduled_ms,
            "class": row.class,
            "note": "flush time of the first shot whose class is ok; accurate to about half the RTT (~25 ms)",
        })),
        "outcome": outcome,
        "stop_reason": process_reason,
        "clock_warning": clock_warning,
        "engine_build": crate::clock::engine_build(),
        "leg_mode": fire.mode.as_str(),
        "size_read_mode": size_read_mode,
        "double_sit_legs": double_sit_legs,
        "legs_total": legs.len(),
        "legs_sat": legs_sat,
        "legs": leg_objects,
    })
}

fn size_legs_json(legs: &[LegSnap]) -> Value {
    Value::Array(
        legs.iter()
            .map(|leg| {
                json!({
                    "leg": leg.alloc.leg,
                    "isin": leg.alloc.isin,
                    "symbol": leg.alloc.symbol,
                    "requested_qty": leg.alloc.requested.as_json(),
                    "qty": leg.alloc.qty,
                    "price": leg.alloc.price,
                    "max_valid_buy_volume": leg.alloc.max_volume,
                    "order_value": leg.alloc.order_value,
                    "committed": leg.alloc.committed,
                    "dropped": leg.alloc.dropped,
                    "dropped_reason": leg.alloc.dropped_reason,
                    "plan": leg.plan.to_json(),
                })
            })
            .collect(),
    )
}

fn shot_json(row: &LegShot) -> Value {
    let mut shot = json!({
        "index": row.index,
        "scheduled_ms": row.scheduled_ms,
        "sent_ms": row.sent_ms,
        "conn_id": row.conn_id,
        "conn_gen": row.conn_gen,
        "class": row.class,
        "order_id": row.order_id,
        "response_ms": row.response_ms,
        "http_status": row.http_status,
        "leg": row.leg,
        "isin": row.isin,
        "symbol": row.symbol,
    });
    if let Some(fault) = &row.fault {
        shot["transport"] = fault.to_json();
    }
    if !row.broker_message.is_empty() {
        shot["broker_message"] = json!(row.broker_message);
    }
    if let Some(created) = &row.oms_create_datetime {
        shot["oms_create_datetime"] = json!(created);
    }
    if let Some(late_us) = row.late_us {
        shot["late_us"] = json!(late_us);
    }
    if row.class == "missed" {
        if let Some(branch) = &row.miss_branch {
            shot["miss_branch"] = json!(branch);
        }
    }
    shot
}

fn drain_notices(rx: &Receiver<OrderNotice>, live: &LiveLegs) {
    while let Ok(notice) = rx.try_recv() {
        live.on_notice(notice);
    }
}

fn block_pump(rx: Receiver<OrderNotice>, live: Arc<LiveLegs>, flag: Arc<AtomicBool>, io_cpus: &str) {
    let name = c"fire-pump";
    unsafe {
        libc::pthread_setname_np(libc::pthread_self(), name.as_ptr());
    }
    if io_cpus != "off" && !io_cpus.is_empty() {
        match super::parse_cpu_list(io_cpus, super::scheduler_core_count()) {
            Ok(cpus) => {
                if let Err(err) = super::pin_current_thread_cpus(&cpus) {
                    eprintln!("WARN fire-pump pin: {err}");
                }
            }
            Err(err) => eprintln!("WARN fire-pump pin: {err}"),
        }
    }
    while flag.load(Ordering::Acquire) {
        match rx.recv_timeout(PUMP_IDLE) {
            Ok(notice) => {
                live.on_notice(notice);
                drain_notices(&rx, &live);
            }
            Err(crossbeam_channel::RecvTimeoutError::Timeout) => {}
            Err(crossbeam_channel::RecvTimeoutError::Disconnected) => break,
        }
    }
    drain_notices(&rx, &live);
}

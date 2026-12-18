//! Multi-leg sizing and stop bookkeeping for `fire --leg`.
//!
//! The single-symbol barrage does not call this module. `--orders` other than 1
//! is refused by the CLI on this path: each deadline sends one order per active
//! leg (or one order in `rotate`), and a leg stops on its first `ok`.

use crate::buy::{calc_total_value, DEFAULT_COMMISSION};
use serde_json::{json, Value};

/// At most three legs. Notice ids are `deadline * NOTICE_STRIDE + leg`.
pub const MAX_LEGS: usize = 3;
pub const NOTICE_STRIDE: u64 = 4;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LegMode {
    All,
    Rotate,
}

impl LegMode {
    pub fn parse(text: &str) -> Result<Self, String> {
        match text {
            "all" => Ok(LegMode::All),
            "rotate" => Ok(LegMode::Rotate),
            other => Err(format!("--leg-mode must be all or rotate, got {other}")),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            LegMode::All => "all",
            LegMode::Rotate => "rotate",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum LegQty {
    Shares(u64),
    Max,
}

impl LegQty {
    pub fn as_json(&self) -> Value {
        match self {
            LegQty::Shares(n) => json!(n),
            LegQty::Max => json!("max"),
        }
    }

    pub fn as_log(&self) -> String {
        match self {
            LegQty::Shares(n) => n.to_string(),
            LegQty::Max => "max".into(),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LegSpec {
    pub isin: String,
    pub symbol: String,
    pub qty: LegQty,
}

/// One configured leg plus the ceiling and volume cap from OMS.
#[derive(Clone, Debug)]
pub struct LegQuote {
    pub isin: String,
    pub symbol: String,
    pub requested: LegQty,
    pub price: i64,
    pub max_volume: u64,
}

#[derive(Clone, Debug)]
pub struct AllocatedLeg {
    pub leg: usize,
    pub isin: String,
    pub symbol: String,
    pub requested: LegQty,
    pub qty: u64,
    pub price: i64,
    pub max_volume: u64,
    /// `qty * price`, the value compared with `--min-order-rials`.
    pub order_value: i64,
    /// `calc_total_value` when the leg is fired, otherwise 0.
    pub committed: i64,
    /// `calc_total_value` of `qty`, even when the leg is dropped.
    pub total_value: i64,
    pub affordable: u64,
    /// Explicit share request reduced by cash or `maxValidBuyVolume`.
    pub reduced: bool,
    /// Quantity landed on `maxValidBuyVolume`.
    pub capped: bool,
    pub dropped: bool,
    pub dropped_reason: Option<String>,
}

#[derive(Clone, Debug)]
pub struct LegFire {
    pub specs: Vec<LegSpec>,
    pub mode: LegMode,
    pub min_order_rials: u64,
    /// Per-leg sit cap. The CLI only allows 1.
    pub orders: u64,
    /// Skip a leg at the next deadline while one of its orders is still unanswered.
    pub hold_inflight: bool,
    /// Unanswered orders older than this are not held. Ignored when `hold_inflight` is off.
    pub hold_max_ms: u64,
}

/// The launcher accepts `IR` plus exactly 10 uppercase letters or digits.
fn isin_matches_launcher(isin: &str) -> bool {
    let bytes = isin.as_bytes();
    bytes.len() == 12
        && bytes[0] == b'I'
        && bytes[1] == b'R'
        && bytes[2..]
            .iter()
            .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit())
}

/// Split on the first and the last colon. Symbol text may contain anything
/// except a colon-free empty middle; Persian names have no colons.
pub fn parse_leg(raw: &str) -> Result<LegSpec, String> {
    let raw = raw.trim();
    let Some((isin, rest)) = raw.split_once(':') else {
        return Err(format!(
            "--leg {raw:?} must be ISIN:symbol:qty (qty is a positive share count or max)"
        ));
    };
    let Some((symbol, qty_raw)) = rest.rsplit_once(':') else {
        return Err(format!(
            "--leg {raw:?} must be ISIN:symbol:qty (qty is a positive share count or max)"
        ));
    };
    let isin = isin.trim();
    let symbol = symbol.trim();
    let qty_raw = qty_raw.trim();
    if isin.is_empty() || symbol.is_empty() || qty_raw.is_empty() {
        return Err(format!(
            "--leg {raw:?} must be ISIN:symbol:qty (qty is a positive share count or max)"
        ));
    }
    if !isin_matches_launcher(isin) {
        return Err(format!(
            "--leg ISIN {isin:?} must be IR plus 10 uppercase letters or digits"
        ));
    }
    if symbol.chars().any(|c| c == '\n' || c == '\r') {
        return Err(format!("--leg symbol for {isin} contains a newline"));
    }
    let qty = if qty_raw == "max" {
        LegQty::Max
    } else {
        let n: u64 = qty_raw.parse().map_err(|_| {
            format!("--leg {raw:?} quantity must be a positive integer or max, got {qty_raw:?}")
        })?;
        if n == 0 {
            return Err(format!("--leg {raw:?} quantity must be >= 1 or max"));
        }
        LegQty::Shares(n)
    };
    Ok(LegSpec {
        isin: isin.to_string(),
        symbol: symbol.to_string(),
        qty,
    })
}

pub fn parse_legs(raw: &[String]) -> Result<Vec<LegSpec>, String> {
    if raw.is_empty() {
        return Err("--leg requires at least one ISIN:symbol:qty".into());
    }
    if raw.len() > MAX_LEGS {
        return Err(format!(
            "--leg accepts at most {MAX_LEGS} symbols, got {}",
            raw.len()
        ));
    }
    let mut specs = Vec::with_capacity(raw.len());
    for item in raw {
        specs.push(parse_leg(item)?);
    }
    for i in 0..specs.len() {
        for j in (i + 1)..specs.len() {
            if specs[i].isin == specs[j].isin {
                return Err(format!(
                    "--leg ISIN {} is repeated (legs {i} and {j})",
                    specs[i].isin
                ));
            }
        }
    }
    Ok(specs)
}

/// Priority-order cash allocation.
///
/// `bp_eff = buying_power * (1 - reserve_pct/100)`. For each leg,
/// `affordable = floor(remaining / (price * (1 + commission)))`,
/// `qty = min(requested or max, maxValidBuyVolume, affordable)`.
/// Only a leg that is actually fired subtracts `calc_total_value` from the
/// remainder. A dropped leg does not consume cash.
pub fn allocate_legs(
    buying_power: u64,
    reserve_pct: f64,
    min_order_rials: u64,
    quotes: &[LegQuote],
) -> Result<Vec<AllocatedLeg>, String> {
    if quotes.is_empty() {
        return Err("no legs to size".into());
    }
    if quotes.len() > MAX_LEGS {
        return Err(format!("at most {MAX_LEGS} legs, got {}", quotes.len()));
    }
    if !(0.0..=5.0).contains(&reserve_pct) {
        return Err(format!("reserve {reserve_pct}% is outside 0..=5"));
    }
    let mut remaining = (buying_power as f64) * (1.0 - reserve_pct / 100.0);
    if !remaining.is_finite() || remaining < 0.0 {
        return Err("buying power after reserve is not usable".into());
    }
    let mut out = Vec::with_capacity(quotes.len());
    for (leg, quote) in quotes.iter().enumerate() {
        if quote.price <= 0 {
            return Err(format!("highAllowedPrice missing for {}", quote.isin));
        }
        let unit = (quote.price as f64) * (1.0 + DEFAULT_COMMISSION);
        if !(unit.is_finite() && unit > 0.0) {
            return Err(format!("unit cost is not positive for {}", quote.isin));
        }
        let affordable = if remaining <= 0.0 {
            0
        } else {
            let raw = remaining / unit;
            if !raw.is_finite() || raw < 0.0 {
                return Err(format!("affordable quantity is not a number for {}", quote.isin));
            }
            raw.floor() as u64
        };
        let requested_cap = match quote.requested {
            LegQty::Shares(n) => n,
            LegQty::Max => u64::MAX,
        };
        let qty = requested_cap.min(quote.max_volume).min(affordable);
        let order_value = (qty as i64).saturating_mul(quote.price);
        let total_value = calc_total_value(quote.price, qty as i64, DEFAULT_COMMISSION);
        let dropped_reason = if qty == 0 {
            Some("zero quantity".to_string())
        } else if (order_value as u64) < min_order_rials {
            Some(format!(
                "order value {order_value} rials below min {min_order_rials}"
            ))
        } else {
            None
        };
        let dropped = dropped_reason.is_some();
        let committed = if dropped { 0 } else { total_value };
        if !dropped {
            remaining -= committed as f64;
        }
        let reduced = matches!(quote.requested, LegQty::Shares(n) if qty < n);
        let capped = qty > 0 && qty == quote.max_volume && affordable > quote.max_volume;
        out.push(AllocatedLeg {
            leg,
            isin: quote.isin.clone(),
            symbol: quote.symbol.clone(),
            requested: quote.requested.clone(),
            qty,
            price: quote.price,
            max_volume: quote.max_volume,
            order_value,
            committed,
            total_value,
            affordable,
            reduced,
            capped,
            dropped,
            dropped_reason,
        });
    }
    Ok(out)
}

pub fn all_dropped(legs: &[AllocatedLeg]) -> bool {
    legs.iter().all(|leg| leg.dropped)
}

pub fn dropped_summary(legs: &[AllocatedLeg]) -> String {
    let parts: Vec<String> = legs
        .iter()
        .map(|leg| {
            format!(
                "leg {} {}: {}",
                leg.leg,
                leg.isin,
                leg.dropped_reason.as_deref().unwrap_or("dropped")
            )
        })
        .collect();
    format!(
        "every leg was dropped; nothing to send ({})",
        parts.join("; ")
    )
}

/// Legs that still take an order at this deadline.
///
/// `active[i]` is false when that leg is dropped or already finished.
/// `rotate` advances `cursor` past the leg it chose, including when the
/// caller then records the deadline as missed.
pub fn batch_legs(mode: LegMode, active: &[bool], cursor: &mut usize) -> Vec<usize> {
    match mode {
        LegMode::All => active
            .iter()
            .enumerate()
            .filter_map(|(i, on)| on.then_some(i))
            .collect(),
        LegMode::Rotate => {
            let n = active.len();
            if n == 0 || active.iter().all(|on| !on) {
                return Vec::new();
            }
            let start = *cursor % n;
            for step in 0..n {
                let i = (start + step) % n;
                if active[i] {
                    *cursor = (i + 1) % n;
                    return vec![i];
                }
            }
            Vec::new()
        }
    }
}

pub fn notice_id(deadline: u64, leg: u16) -> u64 {
    deadline
        .saturating_mul(NOTICE_STRIDE)
        .saturating_add(u64::from(leg))
}

#[derive(Clone, Debug)]
pub struct LegLedger {
    pub ok_count: u64,
    pub unknown_streak: u64,
    pub finished: bool,
    pub reason: String,
    pub orders: u64,
    pub max_unknown: u64,
}

impl LegLedger {
    pub fn fresh(orders: u64, max_unknown: u64) -> Self {
        Self {
            ok_count: 0,
            unknown_streak: 0,
            finished: false,
            reason: String::new(),
            orders,
            max_unknown,
        }
    }
}

/// Per-leg answer. HTTP 401/403/429 are process-wide and are not passed here.
/// The first reason written on a leg is kept.
pub fn apply_leg_class(leg: &mut LegLedger, class: &str) {
    match class {
        "ok" => {
            leg.unknown_streak = 0;
            leg.ok_count = leg.ok_count.saturating_add(1);
            if !leg.finished && leg.orders > 0 && leg.ok_count >= leg.orders {
                leg.finished = true;
                if leg.reason.is_empty() {
                    leg.reason = "sits".into();
                }
            }
        }
        "7002" | "7005" => {
            leg.unknown_streak = 0;
            if !leg.finished {
                leg.finished = true;
                if leg.reason.is_empty() {
                    leg.reason = if leg.ok_count > 0 {
                        "post-sit".into()
                    } else {
                        "hard".into()
                    };
                }
            }
        }
        "hard" => {
            leg.unknown_streak = 0;
            if leg.ok_count == 0 && !leg.finished {
                leg.finished = true;
                if leg.reason.is_empty() {
                    leg.reason = "hard".into();
                }
            }
        }
        "unknown" => {
            leg.unknown_streak = leg.unknown_streak.saturating_add(1);
            if leg.max_unknown > 0 && leg.unknown_streak >= leg.max_unknown && !leg.finished {
                leg.finished = true;
                if leg.reason.is_empty() {
                    leg.reason = "unknown".into();
                }
            }
        }
        _ => {
            // 11000, 13021, and anything else that does not stop a leg.
            leg.unknown_streak = 0;
        }
    }
}

/// `7002`/`7005` become `post-sit` only when THIS leg already has an ok.
pub fn relabel_class<'a>(leg_has_ok: bool, class: &'a str) -> &'a str {
    if leg_has_ok && (class == "7002" || class == "7005") {
        "post-sit"
    } else {
        class
    }
}

/// Same race repair as the single-symbol report, scoped to one leg.
pub fn reconcile_leg_reason(
    reason: &str,
    ok_count: u64,
    orders: u64,
    saw_block: bool,
    saw_true_hard: bool,
) -> String {
    if reason == "hard" && ok_count > 0 && saw_block && !saw_true_hard {
        if orders > 0 && ok_count >= orders {
            return "sits".into();
        }
        return "post-sit".into();
    }
    reason.to_string()
}

pub fn leg_outcome<'a>(
    dropped: bool,
    ok_count: u64,
    leg_reason: &'a str,
    process_reason: &str,
) -> (&'static str, Option<String>) {
    if dropped {
        return ("dropped", None);
    }
    if ok_count > 0 {
        let reason = if leg_reason.is_empty() {
            "sits".to_string()
        } else {
            leg_reason.to_string()
        };
        return ("sit", Some(reason));
    }
    if !leg_reason.is_empty() {
        let outcome = if is_process_stop(leg_reason) {
            "stopped"
        } else {
            "hard"
        };
        return (outcome, Some(leg_reason.to_string()));
    }
    if is_process_stop(process_reason) {
        return ("stopped", Some(process_reason.to_string()));
    }
    ("window_end", None)
}

pub fn is_process_stop(reason: &str) -> bool {
    reason.starts_with("http_")
        || reason.starts_with("goaway")
        || reason == "majority_dead"
        || reason == "min_live"
        || reason == "submit"
}

pub fn top_outcome(any_ok: bool, process_reason: &str, any_leg_hard: bool) -> &'static str {
    if any_ok {
        "sit"
    } else if process_reason == "hard"
        || process_reason == "unknown"
        || process_reason == "legs finished"
        || any_leg_hard
    {
        "hard"
    } else if is_process_stop(process_reason) {
        "stopped"
    } else {
        "window_end"
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::buy::plan_equal_orders;
    use std::collections::HashSet;

    fn quote(isin: &str, requested: LegQty, price: i64, max_volume: u64) -> LegQuote {
        LegQuote {
            isin: isin.into(),
            symbol: isin.into(),
            requested,
            price,
            max_volume,
        }
    }

    #[test]
    fn parses_good_legs_including_persian_symbol_and_max() {
        let one = parse_leg("IRO1FKHZ0001:فخوز:10").unwrap();
        assert_eq!(one.isin, "IRO1FKHZ0001");
        assert_eq!(one.symbol, "فخوز");
        assert_eq!(one.qty, LegQty::Shares(10));
        let maxed = parse_leg("  IRO1KVAN0001:کگل:max  ").unwrap();
        assert_eq!(maxed.qty, LegQty::Max);
        assert_eq!(maxed.symbol, "کگل");
        let middle = parse_leg("IRO1AAAA0001:foo:bar:12").unwrap();
        assert_eq!(middle.symbol, "foo:bar");
        assert_eq!(middle.qty, LegQty::Shares(12));
        let specs = parse_legs(&[
            "IRO1AAA00001:یک:1".into(),
            "IRO1BBB00001:دو:max".into(),
            "IRO1CCC00001:سه:3".into(),
        ])
        .unwrap();
        assert_eq!(specs.len(), 1 + 2);
        assert_eq!(specs[0].qty, LegQty::Shares(1));
        assert_eq!(specs[1].qty, LegQty::Max);
    }

    #[test]
    fn rejects_bad_legs() {
        assert!(parse_leg("nocolon").is_err());
        assert!(parse_leg("ONLY:TWO").is_err());
        assert!(parse_leg("ISIN:sym:0").is_err());
        assert!(parse_leg("ISIN:sym:-1").is_err());
        assert!(parse_leg("ISIN:sym:maxx").is_err());
        assert!(parse_leg("ISIN:sym:MAX").is_err());
        assert!(parse_leg(":sym:1").is_err());
        assert!(parse_leg("ISIN::1").is_err());
        assert!(parse_leg("BAD ISIN:sym:1").is_err());
        assert!(parse_leg("ISIN:sym:1.5").is_err());
        let err = parse_legs(&[
            "IRO1AAA00001:a:1".into(),
            "IRO1BBB00001:b:1".into(),
            "IRO1CCC00001:c:1".into(),
            "IRO1DDD00001:d:1".into(),
        ])
        .unwrap_err();
        assert!(err.contains("at most 3"), "{err}");
        let err = parse_legs(&["IRO1AAAA0001:a:1".into(), "IRO1AAAA0001:b:2".into()]).unwrap_err();
        assert!(err.contains("repeated"), "{err}");
        let err = parse_leg("AAAA:a:1").unwrap_err();
        assert!(err.contains("IR plus 10"), "{err}");
        let err = parse_leg("iro1fkhx0001:x:1").unwrap_err();
        assert!(err.contains("IR plus 10"), "{err}");
        let err = parse_leg("IRO1FKHZ000:x:1").unwrap_err();
        assert!(err.contains("IR plus 10"), "{err}");
        let err = parse_leg("IRO1FKHZ00011:x:1").unwrap_err();
        assert!(err.contains("IR plus 10"), "{err}");
    }

    #[test]
    fn allocates_in_priority_order_and_drops_the_tail() {
        let quotes = vec![
            quote("L0", LegQty::Shares(1000), 10_000, 1_000_000),
            quote("L1", LegQty::Shares(1000), 10_000, 1_000_000),
            quote("L2", LegQty::Shares(1000), 10_000, 1_000_000),
        ];
        let legs = allocate_legs(16_000_000, 0.0, 5_000_000, &quotes).unwrap();
        assert_eq!(legs[0].qty, 1000);
        assert!(!legs[0].dropped);
        assert!(!legs[0].reduced);
        assert_eq!(legs[0].committed, 10_036_320);
        assert_eq!(legs[0].order_value, 10_000_000);
        assert_eq!(legs[1].qty, 594);
        assert!(legs[1].reduced);
        assert!(!legs[1].dropped);
        assert_eq!(legs[1].order_value, 5_940_000);
        assert_eq!(legs[1].committed, 5_961_574);
        assert_eq!(legs[1].affordable, 594);
        assert_eq!(legs[2].qty, 0);
        assert!(legs[2].dropped);
        assert_eq!(legs[2].committed, 0);
        assert_eq!(legs[2].dropped_reason.as_deref(), Some("zero quantity"));
        assert!(!all_dropped(&legs));
    }

    #[test]
    fn clamps_to_max_volume_and_drops_under_min_without_spending() {
        let quotes = vec![
            quote("CAP", LegQty::Max, 10_000, 1_000),
            quote("TINY", LegQty::Shares(100), 1_000, 1_000_000),
            quote("AFTER", LegQty::Shares(1_000), 10_000, 1_000_000),
        ];
        // Cap spends 1000 shares (10_036_320 rials). The tiny order is under the
        // minimum and must not consume cash, so AFTER still fits 1000 shares.
        let legs = allocate_legs(30_000_000, 0.0, 5_000_000, &quotes).unwrap();
        assert_eq!(legs[0].qty, 1_000);
        assert!(legs[0].capped);
        assert!(!legs[0].reduced);
        assert!(!legs[0].dropped);
        assert_eq!(legs[0].committed, 10_036_320);
        assert!(legs[1].dropped);
        assert!(
            legs[1]
                .dropped_reason
                .as_deref()
                .unwrap()
                .contains("below min"),
            "{:?}",
            legs[1].dropped_reason
        );
        assert!(!legs[1].reduced, "qty met the request; the drop is the minimum");
        assert_eq!(legs[1].committed, 0);
        assert_eq!(legs[2].qty, 1_000);
        assert!(!legs[2].dropped, "leg 2 should keep the cash leg 1 did not spend");
        let spent = legs.iter().map(|l| l.committed).sum::<i64>();
        assert!(spent <= 30_000_000);
    }

    #[test]
    fn all_dropped_is_reported() {
        let quotes = vec![
            quote("A", LegQty::Shares(1), 1000, 100),
            quote("B", LegQty::Max, 1000, 100),
        ];
        let legs = allocate_legs(1_000, 0.0, 5_000_000, &quotes).unwrap();
        assert!(all_dropped(&legs));
        let msg = dropped_summary(&legs);
        assert!(msg.contains("every leg was dropped"), "{msg}");
        assert!(msg.contains("nothing to send"), "{msg}");
    }

    #[test]
    fn one_max_leg_matches_plan_equal_orders() {
        let bp = 100_000_000u64;
        let price = 10_000i64;
        let max_volume = 100_000u64;
        let reserve = 0.5f64;
        let plan = plan_equal_orders(
            bp,
            price,
            max_volume,
            reserve,
            Some(1),
            None,
            DEFAULT_COMMISSION,
        )
        .unwrap();
        let legs = allocate_legs(
            bp,
            reserve,
            0,
            &[quote("ONE", LegQty::Max, price, max_volume)],
        )
        .unwrap();
        assert_eq!(legs[0].qty, plan.qty_each);
        assert_eq!(legs[0].committed, plan.committed);
        assert_eq!(legs[0].total_value, plan.total_value);
        assert!(!legs[0].dropped);
    }

    #[test]
    fn zero_ceiling_aborts_allocation() {
        let err = allocate_legs(
            1_000_000,
            0.0,
            0,
            &[quote("Z", LegQty::Max, 0, 100)],
        )
        .unwrap_err();
        assert!(err.contains("highAllowedPrice"), "{err}");
    }

    #[test]
    fn ok_on_one_leg_does_not_finish_another_and_7002_stays_7002() {
        let mut a = LegLedger::fresh(1, 5);
        let mut b = LegLedger::fresh(1, 5);
        apply_leg_class(&mut a, "ok");
        assert!(a.finished);
        assert_eq!(a.reason, "sits");
        assert!(!b.finished);
        apply_leg_class(&mut b, "7002");
        assert!(b.finished);
        assert_eq!(b.reason, "hard");
        assert_eq!(b.ok_count, 0);
        assert_eq!(relabel_class(a.ok_count > 0, "7002"), "post-sit");
        assert_eq!(relabel_class(b.ok_count > 0, "7002"), "7002");
        assert_eq!(a.reason, "sits");
    }

    #[test]
    fn post_sit_is_inside_one_leg_only() {
        let mut leg = LegLedger::fresh(1, 5);
        apply_leg_class(&mut leg, "ok");
        apply_leg_class(&mut leg, "7002");
        assert_eq!(leg.reason, "sits");
        assert_eq!(leg.ok_count, 1);
        assert_eq!(relabel_class(true, "7002"), "post-sit");
        assert_eq!(relabel_class(true, "7005"), "post-sit");
        assert_eq!(relabel_class(true, "hard"), "hard");

        let mut raced = LegLedger::fresh(1, 5);
        apply_leg_class(&mut raced, "7002");
        assert_eq!(raced.reason, "hard");
        apply_leg_class(&mut raced, "ok");
        assert_eq!(raced.ok_count, 1);
        assert_eq!(raced.reason, "hard");
        let fixed = reconcile_leg_reason(&raced.reason, raced.ok_count, raced.orders, true, false);
        assert_eq!(fixed, "sits");
        let other = LegLedger::fresh(1, 5);
        apply_leg_class(&mut LegLedger::fresh(1, 5), "ok");
        let untouched = reconcile_leg_reason(&other.reason, 0, 1, false, false);
        assert_eq!(untouched, "");
    }

    #[test]
    fn unknown_streak_is_per_leg_and_11000_13021_do_not_stop() {
        let mut leg = LegLedger::fresh(1, 2);
        apply_leg_class(&mut leg, "unknown");
        assert!(!leg.finished);
        apply_leg_class(&mut leg, "11000");
        assert_eq!(leg.unknown_streak, 0);
        apply_leg_class(&mut leg, "unknown");
        apply_leg_class(&mut leg, "13021");
        assert!(!leg.finished);
        apply_leg_class(&mut leg, "unknown");
        apply_leg_class(&mut leg, "unknown");
        assert!(leg.finished);
        assert_eq!(leg.reason, "unknown");
        let mut sibling = LegLedger::fresh(1, 2);
        apply_leg_class(&mut sibling, "13021");
        assert!(!sibling.finished);
        assert_eq!(sibling.reason, "");
    }

    #[test]
    fn rotate_skips_finished_legs_and_all_fans_out() {
        let mut cursor = 0usize;
        let active = [true, true, true];
        assert_eq!(batch_legs(LegMode::All, &active, &mut cursor), vec![0, 1, 2]);
        assert_eq!(cursor, 0, "all mode does not consume the rotate cursor");
        assert_eq!(batch_legs(LegMode::Rotate, &active, &mut cursor), vec![0]);
        assert_eq!(batch_legs(LegMode::Rotate, &active, &mut cursor), vec![1]);
        assert_eq!(batch_legs(LegMode::Rotate, &active, &mut cursor), vec![2]);
        assert_eq!(batch_legs(LegMode::Rotate, &active, &mut cursor), vec![0]);
        let finished_first = [false, true, true];
        assert_eq!(
            batch_legs(LegMode::Rotate, &finished_first, &mut cursor),
            vec![1]
        );
        assert_eq!(
            batch_legs(LegMode::Rotate, &finished_first, &mut cursor),
            vec![2]
        );
        assert_eq!(
            batch_legs(LegMode::Rotate, &finished_first, &mut cursor),
            vec![1]
        );
        assert!(batch_legs(LegMode::Rotate, &[false, false, false], &mut cursor).is_empty());
        assert_eq!(
            batch_legs(LegMode::All, &[true, false, true], &mut cursor),
            vec![0, 2]
        );
    }

    #[test]
    fn notice_ids_are_unique_for_deadline_and_leg() {
        let mut seen = HashSet::new();
        for deadline in 0..64u64 {
            for leg in 0..3u16 {
                let id = notice_id(deadline, leg);
                assert!(seen.insert(id), "collision {id}");
                assert_eq!(id / NOTICE_STRIDE, deadline);
                assert_eq!(id % NOTICE_STRIDE, u64::from(leg));
            }
        }
        assert_ne!(notice_id(1, 0), notice_id(0, 1));
    }

    #[test]
    fn top_outcome_is_sit_when_any_leg_sat() {
        assert_eq!(top_outcome(true, "legs finished", true), "sit");
        assert_eq!(top_outcome(true, "http_429", false), "sit");
        assert_eq!(top_outcome(false, "legs finished", true), "hard");
        assert_eq!(top_outcome(false, "http_429", false), "stopped");
        assert_eq!(top_outcome(false, "", false), "window_end");
        assert_eq!(top_outcome(false, "sits", false), "window_end");
    }
}

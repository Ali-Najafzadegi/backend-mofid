//! Buy POST body + createDateTime byte splice.
//!
//! Live JSON matches verified `payloads/order/10-submit-order.json`.
//! `lab/mock_oms` only reads `order.quantity` / `order.price`.

use bytes::Bytes;
use chrono::{DateTime, Datelike, Duration, Timelike};
use chrono_tz::{Asia::Tehran, Tz};
use serde_json::{json, Value};

pub const CDT_SENTINEL: &str = "@@CDT@@";
pub const ORDER_PATH: &str = "/core/api/v2/order";
/// Python `collector.order.DEFAULT_COMMISSION`.
pub const DEFAULT_COMMISSION: f64 = 0.003632;
pub const ORDER_FROM: i64 = 34;
const CDT_SENTINEL_BYTES: &[u8] = CDT_SENTINEL.as_bytes();

/// Python `calc_total_value`: `int(round(price * qty * (1 + commission)))`.
pub fn calc_total_value(price: i64, quantity: i64, commission: f64) -> i64 {
    ((price as f64) * (quantity as f64) * (1.0 + commission)).round() as i64
}

/// Barrage size. Every shot uses one `qty_each`.
///
/// `reserve_pct` is a percent in `0..=5` (0.5 means 0.5%, not 50%).
/// `bp_eff = buying_power * (1 - reserve_pct / 100)`.
/// Auto, `--orders`, `--qty-each`, or both. Both together never shrinks.
#[derive(Clone, Debug)]
pub struct OrderPlan {
    pub mode: String,
    pub buying_power: u64,
    pub reserve_pct: f64,
    pub reserve_rials: i64,
    pub price: i64,
    pub unit_cost: f64,
    pub n_orders: u64,
    pub qty_each: u64,
    pub total_value: i64,
    pub committed: i64,
    pub unused: i64,
    pub capped: bool,
    pub max_volume: u64,
    pub symbol_name: String,
    pub isin: String,
}

impl OrderPlan {
    pub fn to_json(&self) -> Value {
        json!({
            "mode": self.mode,
            "buying_power": self.buying_power,
            "reserve_pct": self.reserve_pct,
            "reserve_rials": self.reserve_rials,
            "price": self.price,
            "unit_cost": self.unit_cost,
            "max_qty": self.max_volume,
            "n_orders": self.n_orders,
            "qty_each": self.qty_each,
            "totalValue": self.total_value,
            "committed": self.committed,
            "unused": self.unused,
            "capped": self.capped,
        })
    }
}

pub fn print_order_plan(anchor: &str, plan: &OrderPlan) {
    println!(
        "{anchor} mode={} buying_power={} reserve_pct={}% reserve_rials={} price={} unit_cost={:.6} max_qty={} n_orders={} qty_each={} totalValue={} committed={} unused={}",
        plan.mode,
        plan.buying_power,
        plan.reserve_pct,
        plan.reserve_rials,
        plan.price,
        plan.unit_cost,
        plan.max_volume,
        plan.n_orders,
        plan.qty_each,
        plan.total_value,
        plan.committed,
        plan.unused,
    );
    if plan.capped {
        println!(
            "{anchor} qty_each capped at maxValidBuyVolume {}; unused rials {}",
            plan.max_volume, plan.unused
        );
    }
}

pub fn plan_equal_orders(
    buying_power: u64,
    price: i64,
    max_volume: u64,
    reserve_pct: f64,
    orders: Option<u64>,
    qty_flag: Option<u64>,
    commission: f64,
) -> Result<OrderPlan, String> {
    if price <= 0 {
        return Err("price must be positive".into());
    }
    if max_volume == 0 {
        return Err("maxValidBuyVolume is 0".into());
    }
    if !(0.0..=5.0).contains(&reserve_pct) {
        return Err(format!(
            "reserve {reserve_pct}% is outside 0..=5"
        ));
    }
    let unit_cost = (price as f64) * (1.0 + commission);
    if !(unit_cost.is_finite() && unit_cost > 0.0) {
        return Err("unit cost is not positive".into());
    }
    let bp_eff = (buying_power as f64) * (1.0 - reserve_pct / 100.0);
    if !bp_eff.is_finite() || bp_eff < 0.0 {
        return Err("buying power after reserve is not usable".into());
    }
    let (mode, n_orders, qty_each, capped) = match (orders, qty_flag) {
        (None, None) => {
            if bp_eff <= 0.0 {
                return Err(format!(
                    "buying power {buying_power} after reserve {reserve_pct}% is 0"
                ));
            }
            let n = (bp_eff / ((max_volume as f64) * unit_cost)).ceil() as u64;
            if n == 0 {
                return Err("equal split produced 0 orders".into());
            }
            let qty = floor_qty(bp_eff / ((n as f64) * unit_cost))?;
            if qty < 1 {
                return Err(format!(
                    "equal split qty is 0; buying power {buying_power} after reserve {reserve_pct}% does not buy one share at price {price}"
                ));
            }
            if qty > max_volume {
                return Err(format!(
                    "equal split qty {qty} exceeds maxValidBuyVolume {max_volume}"
                ));
            }
            ("auto".to_string(), n, qty, false)
        }
        (Some(n), None) => {
            if n == 0 {
                return Err("--orders must be >= 1".into());
            }
            let raw = floor_qty(bp_eff / ((n as f64) * unit_cost))?;
            if raw < 1 {
                return Err(format!(
                    "--orders {n} qty is 0; buying power {buying_power} after reserve {reserve_pct}% does not buy one share at price {price}"
                ));
            }
            if raw > max_volume {
                (format!("orders"), n, max_volume, true)
            } else {
                ("orders".to_string(), n, raw, false)
            }
        }
        (None, Some(q)) => {
            if q < 1 || q > max_volume {
                return Err(format!(
                    "--qty-each {q} is outside 1..=maxValidBuyVolume {max_volume}"
                ));
            }
            let n = floor_qty(bp_eff / ((q as f64) * unit_cost))?;
            if n == 0 {
                return Err(format!(
                    "--qty-each {q} buys 0 orders from buying power {buying_power} after reserve {reserve_pct}%"
                ));
            }
            ("qty-each".to_string(), n, q, false)
        }
        (Some(n), Some(q)) => {
            if n == 0 {
                return Err("--orders must be >= 1".into());
            }
            if q < 1 || q > max_volume {
                return Err(format!(
                    "--qty-each {q} is outside 1..=maxValidBuyVolume {max_volume}"
                ));
            }
            let need = (n as f64) * (q as f64) * unit_cost;
            if need > bp_eff {
                let fit = floor_qty(bp_eff / ((q as f64) * unit_cost)).unwrap_or(0);
                return Err(format!(
                    "--orders {n} with --qty-each {q} does not fit; {fit} orders of {q} fit"
                ));
            }
            ("orders+qty-each".to_string(), n, q, false)
        }
    };
    Ok(finish_plan(
        mode,
        buying_power,
        reserve_pct,
        price,
        unit_cost,
        n_orders,
        qty_each,
        capped,
        max_volume,
        commission,
    ))
}

fn floor_qty(raw: f64) -> Result<u64, String> {
    if !raw.is_finite() || raw < 0.0 {
        return Err("equal split quantity is not a number".into());
    }
    Ok(raw.floor() as u64)
}

fn finish_plan(
    mode: String,
    buying_power: u64,
    reserve_pct: f64,
    price: i64,
    unit_cost: f64,
    n_orders: u64,
    qty_each: u64,
    capped: bool,
    max_volume: u64,
    commission: f64,
) -> OrderPlan {
    let total_value = calc_total_value(price, qty_each as i64, commission);
    let committed = total_value.saturating_mul(n_orders as i64);
    let unused = (buying_power as i64) - committed;
    let reserve_rials = ((buying_power as f64) * reserve_pct / 100.0).round() as i64;
    OrderPlan {
        mode,
        buying_power,
        reserve_pct,
        reserve_rials,
        price,
        unit_cost,
        n_orders,
        qty_each,
        total_value,
        committed,
        unused,
        capped,
        max_volume,
        symbol_name: String::new(),
        isin: String::new(),
    }
}

#[derive(Clone, Debug)]
pub struct PreparedBuy {
    pub method: String,
    pub url: String,
    pub headers: Vec<(String, String)>,
    pub body: Value,
    pub body_bytes_template: Vec<u8>,
    pub cdt_span: (usize, usize),
    pub quantity: i64,
}

#[derive(Clone, Debug)]
pub struct BuyFields {
    pub isin: String,
    pub symbol_name: String,
    pub price: i64,
    pub quantity: i64,
}

impl Default for BuyFields {
    fn default() -> Self {
        Self {
            isin: "IRO3MNJZ0001".into(),
            symbol_name: "manjil".into(),
            price: 24_770,
            quantity: 100,
        }
    }
}

/// Burp/OMS stamp: `8/31/2026, 8:45:00 AM` (no zero-padded month/day).
pub fn order_create_datetime(dt: Option<DateTime<Tz>>, offset_ms: f64) -> String {
    let dt = match dt {
        Some(d) => d,
        None => {
            let ms = crate::clock::server_now_ms(offset_ms);
            DateTime::from_timestamp_millis(ms)
                .expect("timestamp")
                .with_timezone(&Tehran)
        }
    };
    let h12 = {
        let h = dt.hour() % 12;
        if h == 0 {
            12
        } else {
            h
        }
    };
    let ampm = if dt.hour() < 12 { "AM" } else { "PM" };
    format!(
        "{}/{}/{}, {h12}:{:02}:{:02} {ampm}",
        dt.month(),
        dt.day(),
        dt.year(),
        dt.minute(),
        dt.second()
    )
}

pub fn build_cdt_byte_template(body: &Value) -> (Vec<u8>, (usize, usize)) {
    let Some(order) = body.get("order").and_then(|o| o.as_object()) else {
        return (Vec::new(), (0, 0));
    };
    if !order.contains_key("createDateTime") {
        return (Vec::new(), (0, 0));
    }
    let mut templated = body.clone();
    templated["order"]["createDateTime"] = json!(CDT_SENTINEL);
    let raw = match serde_json::to_vec(&templated) {
        Ok(b) => b,
        Err(_) => return (Vec::new(), (0, 0)),
    };
    let hits = raw
        .windows(CDT_SENTINEL_BYTES.len())
        .filter(|w| *w == CDT_SENTINEL_BYTES)
        .count();
    if hits != 1 {
        return (Vec::new(), (0, 0));
    }
    let idx = raw
        .windows(CDT_SENTINEL_BYTES.len())
        .position(|w| w == CDT_SENTINEL_BYTES)
        .unwrap();
    (raw, (idx, idx + CDT_SENTINEL_BYTES.len()))
}

pub fn prepared_body_bytes(prepared: &PreparedBuy, create_datetime: &str) -> Option<Vec<u8>> {
    let (start, end) = prepared.cdt_span;
    if !prepared.body_bytes_template.is_empty() && end > start {
        let mut out = Vec::with_capacity(
            prepared.body_bytes_template.len() - (end - start) + create_datetime.len(),
        );
        out.extend_from_slice(&prepared.body_bytes_template[..start]);
        out.extend_from_slice(create_datetime.as_bytes());
        out.extend_from_slice(&prepared.body_bytes_template[end..]);
        return Some(out);
    }
    if !prepared.body_bytes_template.is_empty() {
        return Some(prepared.body_bytes_template.clone());
    }
    None
}

pub fn prepare_lab_buy(base_url: &str, access_token: &str, fields: &BuyFields) -> PreparedBuy {
    prepare_lab_buy_from_session(
        base_url,
        access_token,
        fields,
        None,
        crate::auth::DEFAULT_ORIGIN,
        crate::auth::DEFAULT_REFERER,
    )
}

pub fn prepare_lab_buy_from_session(
    base_url: &str,
    access_token: &str,
    fields: &BuyFields,
    cookie_header: Option<&str>,
    origin: &str,
    referer: &str,
) -> PreparedBuy {
    let base = base_url.trim_end_matches('/');
    let commission = DEFAULT_COMMISSION;
    let total_value = calc_total_value(fields.price, fields.quantity, commission);
    let body = json!({
        "order": {
            "price": fields.price,
            "quantity": fields.quantity,
            "side": 0,
            "validityType": 0,
            "createDateTime": "8/31/2026, 8:44:00 AM",
            "commission": commission,
            "symbolIsin": fields.isin,
            "symbolName": fields.symbol_name,
            "orderModelType": 1,
            "totalValue": total_value,
            "orderFrom": ORDER_FROM
        }
    });
    let (template, span) = build_cdt_byte_template(&body);
    let mut headers = vec![
        (
            "Accept".into(),
            "application/json, text/plain, */*".into(),
        ),
        (
            "Authorization".into(),
            format!("Bearer {access_token}"),
        ),
        ("Content-Type".into(), "application/json".into()),
        ("Origin".into(), origin.to_string()),
        ("Referer".into(), referer.to_string()),
    ];
    if let Some(c) = cookie_header {
        if !c.is_empty() {
            headers.push(("Cookie".into(), c.to_string()));
        }
    }
    PreparedBuy {
        method: "POST".into(),
        url: format!("{base}{ORDER_PATH}"),
        headers,
        body,
        body_bytes_template: template,
        cdt_span: span,
        quantity: fields.quantity,
    }
}

/// One pre-spliced order body per Tehran second. The hot path clones `Bytes`.
pub struct PreparedShots {
    origin_sec: i64,
    bodies: Vec<Bytes>,
}

impl PreparedShots {
    pub fn build(
        prepared: &PreparedBuy,
        start_unix_ms: i64,
        end_unix_ms: i64,
    ) -> Result<Self, String> {
        if end_unix_ms < start_unix_ms {
            return Err("burst end is before burst start".into());
        }
        let start = tehran_second(start_unix_ms)?;
        let end = tehran_second(end_unix_ms)?;
        let mut bodies = Vec::new();
        let mut cursor = start;
        loop {
            let cdt = order_create_datetime(Some(cursor), 0.0);
            let raw = prepared_body_bytes(prepared, &cdt)
                .ok_or_else(|| "createDateTime splice failed".to_string())?;
            bodies.push(Bytes::from(raw));
            if cursor >= end {
                break;
            }
            cursor = cursor + Duration::seconds(1);
        }
        Ok(Self {
            origin_sec: start.timestamp(),
            bodies,
        })
    }

    pub fn len(&self) -> usize {
        self.bodies.len()
    }

    pub fn is_empty(&self) -> bool {
        self.bodies.is_empty()
    }

    /// Body for the Tehran second containing `server_ms`. Outside the built
    /// range, the nearest edge second is used.
    pub fn body_for_unix_ms(&self, server_ms: i64) -> Bytes {
        let sec = server_ms.div_euclid(1000);
        let idx = sec.saturating_sub(self.origin_sec).max(0);
        let idx = (idx as usize).min(self.bodies.len().saturating_sub(1));
        self.bodies[idx].clone()
    }
}

fn tehran_second(unix_ms: i64) -> Result<DateTime<Tz>, String> {
    let dt = DateTime::from_timestamp_millis(unix_ms)
        .ok_or_else(|| format!("bad unix ms {unix_ms}"))?
        .with_timezone(&Tehran);
    dt.with_nanosecond(0).ok_or_else(|| "truncate second".to_string())
}

pub fn header_refs(prepared: &PreparedBuy) -> Vec<(&str, &str)> {
    prepared
        .headers
        .iter()
        .map(|(k, v)| (k.as_str(), v.as_str()))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::{tehran_civil, tehran_hms_to_server_ms};
    use chrono::{Datelike, Duration, Timelike};

    #[test]
    fn cdt_format_matches_python() {
        let day = tehran_civil(2026, 8, 31, 8, 45, 0, 0);
        assert_eq!(
            order_create_datetime(Some(day), 0.0),
            "8/31/2026, 8:45:00 AM"
        );
        let eve = tehran_civil(2026, 8, 31, 18, 18, 43, 0);
        assert_eq!(
            order_create_datetime(Some(eve), 0.0),
            "8/31/2026, 6:18:43 PM"
        );
    }

    #[test]
    fn splice_replaces_only_create_datetime() {
        let prepared = prepare_lab_buy("http://127.0.0.1:8745", "tok", &BuyFields::default());
        assert!(prepared.cdt_span.1 > prepared.cdt_span.0);
        assert!(prepared.headers.iter().any(|(k, v)| k == "Origin" && v.contains("easytrader.ir")));
        let cdt = "8/31/2026, 8:45:00 AM";
        let raw = prepared_body_bytes(&prepared, cdt).unwrap();
        let v: Value = serde_json::from_slice(&raw).unwrap();
        assert_eq!(v["order"]["createDateTime"], cdt);
        assert_eq!(v["order"]["quantity"], 100);
        assert_eq!(v["order"]["symbolIsin"], "IRO3MNJZ0001");
        assert_eq!(v["order"]["orderFrom"], ORDER_FROM);
        assert_eq!(
            v["order"]["totalValue"],
            calc_total_value(24_770, 100, DEFAULT_COMMISSION)
        );
        assert_eq!(prepared.body["order"]["createDateTime"], "8/31/2026, 8:44:00 AM");
        assert!(!String::from_utf8_lossy(&raw).contains(CDT_SENTINEL));
    }

    #[test]
    fn prepared_shots_are_one_body_per_second() {
        let prepared = prepare_lab_buy("http://127.0.0.1:9", "tok", &BuyFields::default());
        let start = tehran_civil(2026, 9, 23, 8, 44, 52, 0).timestamp_millis();
        let end = tehran_civil(2026, 9, 23, 8, 45, 5, 0).timestamp_millis();
        let shots = PreparedShots::build(&prepared, start, end).unwrap();
        assert_eq!(shots.len(), 14);
        let a = shots.body_for_unix_ms(start);
        let b = shots.body_for_unix_ms(start + 1_500);
        assert_ne!(a, b);
        let parsed: Value = serde_json::from_slice(&a).unwrap();
        assert_eq!(parsed["order"]["createDateTime"], "9/23/2026, 8:44:52 AM");
        assert!(!String::from_utf8_lossy(&b).contains(CDT_SENTINEL));
        assert_eq!(shots.body_for_unix_ms(start + 400), a);
    }

    #[test]
    fn start_at_900ms_keeps_second_59_until_the_boundary() {
        let day = tehran_civil(2026, 8, 31, 12, 0, 0, 0);
        let start = tehran_hms_to_server_ms("08:44:59.900", 0.0, Some(day)).unwrap();
        let end = tehran_hms_to_server_ms("08:45:02", 0.0, Some(day)).unwrap();
        assert_eq!(start % 1000, 900);
        let prepared = prepare_lab_buy("http://127.0.0.1:9", "tok", &BuyFields::default());
        let shots = PreparedShots::build(&prepared, start, end).unwrap();
        assert_eq!(shots.len(), 4);
        let cdt = |ms: i64| -> String {
            let raw = shots.body_for_unix_ms(ms);
            let parsed: Value = serde_json::from_slice(&raw).unwrap();
            parsed["order"]["createDateTime"]
                .as_str()
                .unwrap()
                .to_string()
        };
        assert_eq!(cdt(start), "8/31/2026, 8:44:59 AM");
        assert_eq!(cdt(start + 99), "8/31/2026, 8:44:59 AM");
        assert_eq!(cdt(start + 100), "8/31/2026, 8:45:00 AM");
        assert_eq!(cdt(end), "8/31/2026, 8:45:02 AM");
    }

    #[test]
    fn equal_split_of_four_billion_is_five_orders() {
        let plan = plan_equal_orders(
            4_000_000_000,
            3050,
            300_000,
            0.0,
            None,
            None,
            DEFAULT_COMMISSION,
        )
        .unwrap();
        assert_eq!(plan.n_orders, 5);
        assert_eq!(plan.qty_each, 261_345);
        assert!(plan.qty_each >= 1 && plan.qty_each <= 300_000);
        assert!(!plan.capped);
        assert_eq!(plan.total_value, 799_997_325);
        assert_eq!(plan.committed, 3_999_986_625);
        assert_eq!(plan.unused, 13_375);
    }

    #[test]
    fn forced_three_orders_caps_at_max_volume() {
        let plan = plan_equal_orders(
            4_000_000_000,
            3050,
            300_000,
            0.0,
            Some(3),
            None,
            DEFAULT_COMMISSION,
        )
        .unwrap();
        assert_eq!(plan.n_orders, 3);
        assert_eq!(plan.qty_each, 300_000);
        assert!(plan.capped);
        assert_eq!(plan.total_value, calc_total_value(3050, 300_000, DEFAULT_COMMISSION));
        assert_eq!(plan.unused, 4_000_000_000 - 3 * plan.total_value);
        assert_eq!(plan.unused, 1_245_030_160);
    }

    fn formula_qty(bp_eff: f64, denom: f64) -> u64 {
        (bp_eff / denom).floor() as u64
    }

    #[test]
    fn reserve_half_percent_auto_and_orders_follow_the_formula() {
        let bp = 4_000_000_000.0;
        let price = 10_000.0;
        let max_qty = 300_000.0;
        let reserve = 0.5;
        let unit = price * (1.0 + DEFAULT_COMMISSION);
        let bp_eff = bp * (1.0 - reserve / 100.0);
        let n = (bp_eff / (max_qty * unit)).ceil() as u64;
        let qty = formula_qty(bp_eff, n as f64 * unit);
        let auto = plan_equal_orders(
            4_000_000_000,
            10_000,
            300_000,
            reserve,
            None,
            None,
            DEFAULT_COMMISSION,
        )
        .unwrap();
        assert_eq!((auto.n_orders, auto.qty_each), (n, qty));
        assert_eq!(auto.n_orders, 2);
        assert_eq!(auto.qty_each, 198_279);
        assert_eq!(auto.reserve_pct, 0.5);
        assert_eq!(auto.reserve_rials, 20_000_000);
        let orders = plan_equal_orders(
            4_000_000_000,
            10_000,
            300_000,
            reserve,
            Some(5),
            None,
            DEFAULT_COMMISSION,
        )
        .unwrap();
        let qty5 = formula_qty(bp_eff, 5.0 * unit);
        assert_eq!((orders.n_orders, orders.qty_each), (5, qty5));
        assert_eq!(orders.qty_each, 79_311);
        let each = plan_equal_orders(
            4_000_000_000,
            10_000,
            300_000,
            reserve,
            None,
            Some(100_000),
            DEFAULT_COMMISSION,
        )
        .unwrap();
        let n_fit = formula_qty(bp_eff, 100_000.0 * unit);
        assert_eq!((each.n_orders, each.qty_each), (n_fit, 100_000));
        assert_eq!(each.n_orders, 3);
        assert!(each.unused > 0);
        let both = plan_equal_orders(
            4_000_000_000,
            10_000,
            300_000,
            reserve,
            Some(5),
            Some(100_000),
            DEFAULT_COMMISSION,
        )
        .unwrap_err();
        assert!(both.contains("3 orders of 100000 fit"), "{both}");
        let over = plan_equal_orders(
            4_000_000_000,
            10_000,
            300_000,
            reserve,
            None,
            Some(400_000),
            DEFAULT_COMMISSION,
        )
        .unwrap_err();
        assert!(over.contains("maxValidBuyVolume"), "{over}");
        let old = plan_equal_orders(4_000_000_000, 3050, 300_000, 0.5, None, None, DEFAULT_COMMISSION)
            .unwrap();
        let unit_old = 3050.0 * (1.0 + DEFAULT_COMMISSION);
        let bp_old = bp * (1.0 - 0.5 / 100.0);
        let n_old = (bp_old / (300_000.0 * unit_old)).ceil() as u64;
        let q_old = formula_qty(bp_old, n_old as f64 * unit_old);
        assert_eq!((old.n_orders, old.qty_each), (n_old, q_old));
        assert_eq!(old.qty_each, 260_039);
    }

    #[test]
    fn reserve_above_five_percent_is_refused() {
        let err = plan_equal_orders(1_000, 3050, 300_000, 50.0, None, None, DEFAULT_COMMISSION)
            .unwrap_err();
        assert!(err.contains("0..=5"), "{err}");
    }

    #[test]
    fn equal_split_refuses_a_zero_quantity() {
        let err = plan_equal_orders(1_000, 3050, 300_000, 0.0, None, None, DEFAULT_COMMISSION)
            .unwrap_err();
        assert!(err.contains("qty is 0"), "{err}");
    }

    #[test]
    fn prepared_order_body_length_and_second_table() {
        let prepared = prepare_lab_buy(
            "http://127.0.0.1:9",
            "tok",
            &BuyFields {
                isin: "IRO1FKHZ0001".into(),
                symbol_name: "فخوز1".into(),
                price: 3050,
                quantity: 267_052,
            },
        );
        let cdt = "9/23/2026, 8:44:52 AM";
        let raw = prepared_body_bytes(&prepared, cdt).unwrap();
        let value: Value = serde_json::from_slice(&raw).unwrap();
        assert_eq!(value["order"]["symbolIsin"], "IRO1FKHZ0001");
        assert_eq!(value["order"]["symbolName"], "فخوز1");
        assert_eq!(value["order"]["price"], 3050);
        assert_eq!(value["order"]["quantity"], 267_052);
        assert_eq!(value["order"]["createDateTime"], cdt);
        assert_eq!(
            value["order"]["totalValue"],
            calc_total_value(3050, 267_052, DEFAULT_COMMISSION)
        );
        eprintln!("ORDER_BODY_BYTES {}", raw.len());
        let start = tehran_civil(2026, 9, 23, 8, 44, 52, 0);
        let end = tehran_civil(2026, 9, 23, 8, 45, 5, 0);
        let shots = PreparedShots::build(&prepared, start.timestamp_millis(), end.timestamp_millis())
            .unwrap();
        assert_eq!(shots.len(), 14, "08:44:52 through 08:45:05 inclusive");
        let first = shots.body_for_unix_ms(start.timestamp_millis());
        let same = shots.body_for_unix_ms(start.timestamp_millis() + 400);
        assert_eq!(first.as_ptr(), same.as_ptr());
        assert_eq!(first, same);
        let next = shots.body_for_unix_ms(start.timestamp_millis() + 1000);
        assert_ne!(first, next);
        let a: Value = serde_json::from_slice(&first).unwrap();
        let b: Value = serde_json::from_slice(&next).unwrap();
        assert_ne!(a["order"]["createDateTime"], b["order"]["createDateTime"]);
        assert_eq!(a["order"]["quantity"], b["order"]["quantity"]);
        assert_eq!(a["order"]["totalValue"], b["order"]["totalValue"]);
        let last = shots.body_for_unix_ms(end.timestamp_millis());
        let last_v: Value = serde_json::from_slice(&last).unwrap();
        assert_eq!(last_v["order"]["createDateTime"], "9/23/2026, 8:45:05 AM");
    }

    #[test]
    fn sizing_never_exceeds_buying_power_or_max_qty() {
        let mut state = 0x1234_5678_9abc_u64;
        let mut next = || {
            state = state.wrapping_mul(6364136223846793005).wrapping_add(1);
            state
        };
        let start = 1_700_000_000_000_i64;
        for _ in 0..200 {
            let buying_power = 1_000_000 + (next() % 5_000_000_000);
            let price = (100 + (next() % 50_000)) as i64;
            let max_qty = 1 + (next() % 500_000);
            let reserve = (next() % 51) as f64 / 10.0;
            let mode = next() % 4;
            let orders = Some(1 + (next() % 12));
            let qty_each = Some(1 + (next() % max_qty));
            let (orders, qty_each) = match mode {
                0 => (None, None),
                1 => (orders, None),
                2 => (None, qty_each),
                _ => (orders, qty_each),
            };
            match plan_equal_orders(
                buying_power,
                price,
                max_qty,
                reserve,
                orders,
                qty_each,
                DEFAULT_COMMISSION,
            ) {
                Ok(plan) => {
                    assert!(plan.qty_each >= 1 && plan.qty_each <= max_qty);
                    assert!(plan.n_orders >= 1);
                    assert!(plan.committed <= buying_power as i64);
                    let spend = (plan.n_orders as f64) * (plan.qty_each as f64) * plan.unit_cost;
                    assert!(spend <= buying_power as f64 + 1e-6);
                    let prepared = prepare_lab_buy(
                        "http://127.0.0.1:9",
                        "tok",
                        &BuyFields {
                            isin: "IRO1FKHZ0001".into(),
                            symbol_name: "فخوز".into(),
                            price,
                            quantity: plan.qty_each as i64,
                        },
                    );
                    let shots = PreparedShots::build(&prepared, start, start + 400).unwrap();
                    let a = shots.body_for_unix_ms(start);
                    let b = shots.body_for_unix_ms(start + 200);
                    assert_eq!(a, b);
                    assert_eq!(a.as_ptr(), b.as_ptr());
                }
                Err(err) => {
                    assert!(
                        err.contains("does not fit")
                            || err.contains("qty is 0")
                            || err.contains("0 orders")
                            || err.contains("outside")
                            || err.contains("does not buy"),
                        "{err}"
                    );
                }
            }
        }
    }

    #[test]
    fn sentinel_collision_falls_back() {
        let body = json!({"order": {"createDateTime": "old", "note": "@@CDT@@ already here"}});
        let (raw, span) = build_cdt_byte_template(&body);
        assert!(raw.is_empty());
        assert_eq!(span, (0, 0));
    }

    fn lcg(state: &mut u64) -> u64 {
        *state = state.wrapping_mul(6364136223846793005).wrapping_add(1);
        *state
    }

    fn bp_eff_of(buying_power: u64, reserve_pct: f64) -> f64 {
        (buying_power as f64) * (1.0 - reserve_pct / 100.0)
    }

    fn unit_of(price: i64) -> f64 {
        (price as f64) * (1.0 + DEFAULT_COMMISSION)
    }

    fn assert_plan_inside(plan: &OrderPlan, buying_power: u64, max_qty: u64, reserve_pct: f64) {
        let bp_eff = bp_eff_of(buying_power, reserve_pct);
        assert_eq!(plan.reserve_pct, reserve_pct);
        assert_eq!(
            plan.reserve_rials,
            ((buying_power as f64) * reserve_pct / 100.0).round() as i64,
            "reserve must be a percent of buying power"
        );
        assert!(plan.reserve_rials >= 0);
        assert!(plan.reserve_rials as u64 <= buying_power);
        assert!(plan.qty_each >= 1 && plan.qty_each <= max_qty);
        assert!(plan.n_orders >= 1);
        let spend = (plan.n_orders as f64) * (plan.qty_each as f64) * plan.unit_cost;
        assert!(
            spend <= bp_eff + 1e-6,
            "mode {} n {} qty {} spend {spend} bp_eff {bp_eff} reserve {reserve_pct}",
            plan.mode,
            plan.n_orders,
            plan.qty_each
        );
        assert!(plan.committed <= buying_power as i64);
        assert_eq!(
            plan.total_value,
            calc_total_value(plan.price, plan.qty_each as i64, DEFAULT_COMMISSION)
        );
        assert_eq!(plan.committed, plan.total_value.saturating_mul(plan.n_orders as i64));
        assert!((plan.unit_cost - unit_of(plan.price)).abs() < 1e-6);
    }

    #[test]
    fn sizing_modes_stay_inside_buying_power_and_max_qty() {
        let mut state = 0x0b17_5eed_u64;
        let reserves = [0.0_f64, 0.5, 5.0];
        for i in 0..800 {
            let buying_power = 5_000_000 + (lcg(&mut state) % 20_000_000_000);
            let price = (1_000 + (lcg(&mut state) % 500_000)) as i64;
            let max_qty = 100 + (lcg(&mut state) % 1_000_000);
            let reserve = if i % 5 == 0 {
                reserves[(i / 5) % reserves.len()]
            } else {
                (lcg(&mut state) % 51) as f64 / 10.0
            };
            let orders_n = 1 + (lcg(&mut state) % 8);
            let qty = 1 + (lcg(&mut state) % max_qty);
            let specs: [(Option<u64>, Option<u64>, &str); 4] = [
                (None, None, "auto"),
                (Some(orders_n), None, "orders"),
                (None, Some(qty), "qty-each"),
                (Some(orders_n), Some(qty), "orders+qty-each"),
            ];
            for (orders, qty_each, mode) in specs {
                match plan_equal_orders(
                    buying_power,
                    price,
                    max_qty,
                    reserve,
                    orders,
                    qty_each,
                    DEFAULT_COMMISSION,
                ) {
                    Ok(plan) => {
                        assert_eq!(plan.mode, mode);
                        assert_plan_inside(&plan, buying_power, max_qty, reserve);
                        if reserve == 0.0 {
                            assert_eq!(plan.reserve_rials, 0);
                        }
                        if reserve == 5.0 {
                            assert_eq!(
                                plan.reserve_rials,
                                ((buying_power as f64) * 0.05).round() as i64
                            );
                        }
                    }
                    Err(err) => {
                        assert!(
                            err.contains("does not fit")
                                || err.contains("qty is 0")
                                || err.contains("0 orders")
                                || err.contains("outside")
                                || err.contains("does not buy")
                                || err.contains("is 0"),
                            "{err}"
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn sizing_edges_refuse_over_max_zero_orders_and_the_price_ceiling() {
        let rows = [
            (4_000_000_000_u64, 10_000_i64, 300_000_u64, 0.0_f64),
            (4_000_000_000, 10_000, 300_000, 5.0),
            (50_000_000, 24_770, 1_000, 0.0),
            (1_000_000_000, 3_050, 500_000, 0.5),
        ];
        for (bp, price, max_qty, reserve) in rows {
            let over = plan_equal_orders(
                bp,
                price,
                max_qty,
                reserve,
                None,
                Some(max_qty + 1),
                DEFAULT_COMMISSION,
            )
            .unwrap_err();
            assert!(over.contains("outside"), "{over}");
            assert!(over.contains("maxValidBuyVolume"), "{over}");

            let bp_eff = bp_eff_of(bp, reserve);
            let unit = unit_of(price);
            let q = max_qty.min((bp_eff / unit).floor().max(1.0) as u64);
            let fit = (bp_eff / ((q as f64) * unit)).floor() as u64;
            if fit == 0 {
                let err = plan_equal_orders(
                    bp,
                    price,
                    max_qty,
                    reserve,
                    None,
                    Some(q),
                    DEFAULT_COMMISSION,
                )
                .unwrap_err();
                assert!(err.contains("0 orders"), "{err}");
            } else {
                let asked = fit + 3;
                let err = plan_equal_orders(
                    bp,
                    price,
                    max_qty,
                    reserve,
                    Some(asked),
                    Some(q),
                    DEFAULT_COMMISSION,
                )
                .unwrap_err();
                assert!(
                    err.contains(&format!("{fit} orders of {q} fit")),
                    "{err}"
                );
                let kept = plan_equal_orders(
                    bp,
                    price,
                    max_qty,
                    reserve,
                    Some(fit),
                    Some(q),
                    DEFAULT_COMMISSION,
                )
                .unwrap();
                assert_eq!((kept.n_orders, kept.qty_each), (fit, q));
                assert_plan_inside(&kept, bp, max_qty, reserve);
            }
        }

        let bp = 100_363_200_u64;
        for reserve in [0.0_f64, 5.0] {
            let bp_eff = bp_eff_of(bp, reserve);
            let mut ceiling = 1_i64;
            let mut step = 1_000_000_i64;
            while step >= 1 {
                let next = ceiling + step;
                if next > 0 && unit_of(next) <= bp_eff {
                    ceiling = next;
                } else {
                    step /= 10;
                }
            }
            let at = plan_equal_orders(
                bp,
                ceiling,
                10_000,
                reserve,
                None,
                Some(1),
                DEFAULT_COMMISSION,
            )
            .unwrap();
            assert_eq!(at.qty_each, 1);
            assert!(at.n_orders >= 1);
            assert_plan_inside(&at, bp, 10_000, reserve);
            let above = plan_equal_orders(
                bp,
                ceiling + 1,
                10_000,
                reserve,
                None,
                Some(1),
                DEFAULT_COMMISSION,
            )
            .unwrap_err();
            assert!(above.contains("0 orders"), "{above}");
        }

        let zero = plan_equal_orders(
            10_000,
            50_000,
            100_000,
            0.0,
            None,
            Some(1),
            DEFAULT_COMMISSION,
        )
        .unwrap_err();
        assert!(zero.contains("0 orders"), "{zero}");
        let zero_reserve = plan_equal_orders(
            4_000_000_000,
            10_000,
            300_000,
            0.0,
            None,
            None,
            DEFAULT_COMMISSION,
        )
        .unwrap();
        assert_eq!(zero_reserve.reserve_rials, 0);
        assert_plan_inside(&zero_reserve, 4_000_000_000, 300_000, 0.0);
        let five = plan_equal_orders(
            4_000_000_000,
            10_000,
            300_000,
            5.0,
            None,
            None,
            DEFAULT_COMMISSION,
        )
        .unwrap();
        assert_eq!(five.reserve_rials, 200_000_000);
        assert_plan_inside(&five, 4_000_000_000, 300_000, 5.0);
        assert!(five.n_orders as f64 * five.qty_each as f64 * five.unit_cost <= bp_eff_of(4_000_000_000, 5.0));
    }

    #[test]
    fn prepared_shots_match_the_live_splice_on_every_second() {
        let prepared = prepare_lab_buy(
            "http://127.0.0.1:9",
            "tok",
            &BuyFields {
                isin: "IRO1FKHZ0001".into(),
                symbol_name: "فخوز".into(),
                price: 3_050,
                quantity: 261_345,
            },
        );
        let start = tehran_civil(2026, 9, 23, 8, 44, 52, 0);
        let end = tehran_civil(2026, 9, 23, 8, 45, 5, 0);
        let shots = PreparedShots::build(&prepared, start.timestamp_millis(), end.timestamp_millis())
            .unwrap();
        assert_eq!(shots.len(), 14);
        let mut cursor = start;
        let mut seen = 0_u32;
        while cursor <= end {
            let cdt = order_create_datetime(Some(cursor), 0.0);
            let broker = format!(
                "{}/{}/{}, {}:{:02}:{:02} AM",
                cursor.month(),
                cursor.day(),
                cursor.year(),
                cursor.hour(),
                cursor.minute(),
                cursor.second()
            );
            assert_eq!(cdt, broker);
            let live = prepared_body_bytes(&prepared, &cdt).unwrap();
            let ms = cursor.timestamp_millis();
            let at_open = shots.body_for_unix_ms(ms);
            let at_wake = shots.body_for_unix_ms(ms + 999);
            assert_eq!(at_open.as_ref(), live.as_slice());
            assert_eq!(at_wake.as_ptr(), at_open.as_ptr());
            assert_eq!(at_wake.as_ref(), live.as_slice());
            let parsed: Value = serde_json::from_slice(&at_wake).unwrap();
            assert_eq!(parsed["order"]["createDateTime"], cdt);
            assert_eq!(parsed["order"]["quantity"], 261_345);
            assert_eq!(parsed["order"]["price"], 3_050);
            let next = order_create_datetime(Some(cursor + Duration::seconds(1)), 0.0);
            assert_ne!(parsed["order"]["createDateTime"], next);
            cursor += Duration::seconds(1);
            seen += 1;
        }
        assert_eq!(seen, 14);
        let before = shots.body_for_unix_ms(start.timestamp_millis() - 1_500);
        let first = shots.body_for_unix_ms(start.timestamp_millis());
        assert_eq!(before.as_ptr(), first.as_ptr());
        let after = shots.body_for_unix_ms(end.timestamp_millis() + 2_500);
        let last = shots.body_for_unix_ms(end.timestamp_millis());
        assert_eq!(after.as_ptr(), last.as_ptr());
        let midnight = tehran_civil(2026, 9, 23, 0, 0, 0, 0);
        assert_eq!(
            order_create_datetime(Some(midnight), 0.0),
            "9/23/2026, 12:00:00 AM"
        );
        let noon = tehran_civil(2026, 9, 23, 12, 0, 0, 0);
        assert_eq!(
            order_create_datetime(Some(noon), 0.0),
            "9/23/2026, 12:00:00 PM"
        );
    }
}

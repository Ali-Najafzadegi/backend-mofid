//! Experimental send-lead motor: wait T0 − measured one-way so the POST is
//! aimed at OMS 08:45:00. Isolated from the live engine.
//!
//! Live `FIRE_EARLY_MS` in `policy.rs` stays 0. This module never writes that
//! constant; only the `sarkhati-offset-t0` binary passes a non-zero
//! `WaitConfig.fire_early_ms`.
//!
//! Token is never taken from chat. Body is غزنجان 2000@7130 matching the
//! Postman field set, wrapped as OMS `{order:{...}}` unless `flat` is set.

use crate::auth::{SessionCache, DEFAULT_ORIGIN, DEFAULT_REFERER};
use crate::buy::{
    calc_total_value, order_create_datetime, prepared_body_bytes, CDT_SENTINEL, ORDER_PATH,
    ORDER_FROM, PreparedBuy,
};
use crate::clock::{fire_deadline_ns, sample_median, FIRE_EARLY_MS};
use crate::probe::min_filter;
use serde_json::{json, Value};
use std::io;
use std::net::{SocketAddr, TcpStream, ToSocketAddrs};
use std::time::Duration;

/// Kali tcpdump 2026-09-20 `wlan0` → `45.156.200.129:443`.
pub const DUMP_HOST: &str = "45.156.200.129";
pub const DUMP_PORT: u16 = 443;
/// SYN 04:20:13.105103 → SYN-ACK 04:20:13.319833.
pub const DUMP_SYN_FRAC_S: f64 = 13.105_103;
pub const DUMP_SYNACK_FRAC_S: f64 = 13.319_833;
pub const DUMP_SYNACK_RTT_MS: f64 = 214.730;
pub const POSTMAN_COMMISSION: f64 = 0.003_712;
pub const POSTMAN_PRICE: i64 = 7130;
pub const POSTMAN_QTY: i64 = 2000;
pub const POSTMAN_ISIN: &str = "IRO1ZNJN0001";
pub const POSTMAN_SYMBOL: &str = "غزنجان";
pub const POSTMAN_ORDER_MODEL_TYPE: i64 = 2;
pub const POSTMAN_EASY_STATE: i64 = 8;
pub const DEFAULT_GATE: &str = "08:45";
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);

const CDT_SENTINEL_BYTES: &[u8] = CDT_SENTINEL.as_bytes();

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LeadSource {
    /// TcpStream connect ≈ SYN→SYN-ACK (the dump method).
    Synack,
    /// HTTP TTFB/2 on an already-warmed TLS session (primed POST path).
    Warm,
    Manual,
}

impl LeadSource {
    pub fn parse(s: &str) -> Result<Self, String> {
        match s.trim().to_ascii_lowercase().as_str() {
            "synack" | "syn-ack" | "dump" => Ok(Self::Synack),
            "warm" | "http" => Ok(Self::Warm),
            "manual" | "lead" => Ok(Self::Manual),
            other => Err(format!(
                "unknown --lead {other:?} (synack|warm|manual)"
            )),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct SynAckMeasure {
    pub n: usize,
    pub rtt_ms: f64,
    pub one_way_ms: f64,
    pub used_dump_golden: bool,
}

pub fn dump_synack_rtt_ms() -> f64 {
    ((DUMP_SYNACK_FRAC_S - DUMP_SYN_FRAC_S) * 1000.0 * 1000.0).round() / 1000.0
}

pub fn one_way_ms(rtt_ms: f64) -> f64 {
    rtt_ms / 2.0
}

/// Local send instant (ns) so a packet with `one_way_ms` transit hits `gate_ms`.
pub fn oms_arrival_deadline_ns(gate_ms: i64, one_way_ms: f64) -> i64 {
    fire_deadline_ns(gate_ms, one_way_ms)
}

pub fn choose_lead_ms(
    source: LeadSource,
    synack_one_way: f64,
    warm_one_way: Option<f64>,
    manual: Option<f64>,
) -> Result<f64, String> {
    match source {
        LeadSource::Synack => Ok(synack_one_way),
        LeadSource::Warm => warm_one_way
            .filter(|v| *v > 0.0 && v.is_finite())
            .ok_or_else(|| "warm lead needs a positive HTTP TTFB sample".into()),
        LeadSource::Manual => manual
            .filter(|v| *v >= 0.0 && v.is_finite())
            .ok_or_else(|| "--lead manual needs --lead-ms >= 0".into()),
    }
}

pub fn measure_synack_rtt_ms(addr: SocketAddr, timeout: Duration) -> io::Result<f64> {
    let t0 = std::time::Instant::now();
    let stream = TcpStream::connect_timeout(&addr, timeout)?;
    let ms = t0.elapsed().as_secs_f64() * 1000.0;
    drop(stream);
    Ok(ms)
}

pub fn resolve_dump_addr(host: &str, port: u16) -> io::Result<SocketAddr> {
    (host, port)
        .to_socket_addrs()?
        .find(|a| a.is_ipv4())
        .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "no IPv4 address"))
}

pub fn measure_synack_batch(
    host: &str,
    port: u16,
    n: usize,
    pause: Duration,
) -> SynAckMeasure {
    let n = n.max(1);
    let addr = match resolve_dump_addr(host, port) {
        Ok(a) => a,
        Err(_) => {
            return SynAckMeasure {
                n: 0,
                rtt_ms: DUMP_SYNACK_RTT_MS,
                one_way_ms: one_way_ms(DUMP_SYNACK_RTT_MS),
                used_dump_golden: true,
            };
        }
    };
    let mut rtts = Vec::new();
    for i in 0..n {
        if let Ok(ms) = measure_synack_rtt_ms(addr, CONNECT_TIMEOUT) {
            if ms.is_finite() && ms > 0.0 {
                rtts.push(ms);
            }
        }
        if i + 1 < n {
            std::thread::sleep(pause);
        }
    }
    if rtts.is_empty() {
        return SynAckMeasure {
            n: 0,
            rtt_ms: DUMP_SYNACK_RTT_MS,
            one_way_ms: one_way_ms(DUMP_SYNACK_RTT_MS),
            used_dump_golden: true,
        };
    }
    let kept = min_filter(&rtts, 0.5);
    let rtt_ms = sample_median(&kept);
    SynAckMeasure {
        n: rtts.len(),
        rtt_ms,
        one_way_ms: one_way_ms(rtt_ms),
        used_dump_golden: false,
    }
}

pub fn http_one_way_ms(duration_ms: f64, starttransfer_ms: Option<f64>, pretransfer_ms: Option<f64>) -> f64 {
    let rtt = match (starttransfer_ms, pretransfer_ms) {
        (Some(start), Some(pre)) if start >= pre => start - pre,
        _ => duration_ms,
    };
    one_way_ms(rtt.max(0.0))
}

fn build_cdt_template(body: &Value) -> (Vec<u8>, (usize, usize)) {
    let mut templated = body.clone();
    if templated
        .get("order")
        .and_then(|o| o.get("createDateTime"))
        .is_some()
    {
        templated["order"]["createDateTime"] = json!(CDT_SENTINEL);
    } else if templated.get("createDateTime").is_some() {
        templated["createDateTime"] = json!(CDT_SENTINEL);
    } else {
        return (Vec::new(), (0, 0));
    }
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

#[derive(Clone, Debug)]
pub struct OffsetBuySpec {
    pub isin: String,
    pub symbol_name: String,
    pub price: i64,
    pub quantity: i64,
    pub commission: f64,
    pub order_model_type: i64,
    pub easy_state: i64,
    pub flat: bool,
    pub draft_id: Option<String>,
}

impl Default for OffsetBuySpec {
    fn default() -> Self {
        Self {
            isin: POSTMAN_ISIN.into(),
            symbol_name: POSTMAN_SYMBOL.into(),
            price: POSTMAN_PRICE,
            quantity: POSTMAN_QTY,
            commission: POSTMAN_COMMISSION,
            order_model_type: POSTMAN_ORDER_MODEL_TYPE,
            easy_state: POSTMAN_EASY_STATE,
            flat: false,
            draft_id: None,
        }
    }
}

pub fn postman_order_fields(spec: &OffsetBuySpec) -> Value {
    let mut order = json!({
        "validityType": 0,
        "symbolIsin": spec.isin,
        "symbolName": spec.symbol_name,
        "price": spec.price,
        "quantity": spec.quantity,
        "side": 0,
        "iceberg": 0,
        "minimumQuantity": 0,
        "cautionAgreementSelected": false,
        "customerIsin": Value::Null,
        "createDateTime": "8/31/2026, 8:44:00 AM",
        "easyState": spec.easy_state,
        "orderModelType": spec.order_model_type,
        "isEditMode": false,
        "commission": spec.commission,
        "totalValue": calc_total_value(spec.price, spec.quantity, spec.commission),
        "orderFrom": ORDER_FROM,
    });
    if let Some(id) = spec.draft_id.as_deref().filter(|s| !s.is_empty()) {
        order["id"] = json!(id);
    }
    order
}

pub fn prepare_offset_t0_buy(
    base_url: &str,
    session: &SessionCache,
    spec: &OffsetBuySpec,
) -> PreparedBuy {
    let inner = postman_order_fields(spec);
    let body = if spec.flat {
        inner
    } else {
        json!({ "order": inner })
    };
    let (template, span) = build_cdt_template(&body);
    let mut headers = vec![
        (
            "Accept".into(),
            "application/json, text/plain, */*".into(),
        ),
        (
            "Authorization".into(),
            format!("Bearer {}", session.access_token),
        ),
        ("Content-Type".into(), "application/json".into()),
        ("Origin".into(), session.origin.clone()),
        ("Referer".into(), session.referer.clone()),
    ];
    if session.origin.is_empty() {
        headers[3].1 = DEFAULT_ORIGIN.to_string();
        headers[4].1 = DEFAULT_REFERER.to_string();
    }
    let cookie = session.cookie_header();
    if !cookie.is_empty() {
        headers.push(("Cookie".into(), cookie));
    }
    let base = base_url.trim_end_matches('/');
    PreparedBuy {
        method: "POST".into(),
        url: format!("{base}{ORDER_PATH}"),
        headers,
        body,
        body_bytes_template: template,
        cdt_span: span,
        quantity: spec.quantity,
    }
}

pub fn body_preview_without_secrets(prepared: &PreparedBuy, cdt: &str) -> String {
    let raw = prepared_body_bytes(prepared, cdt).unwrap_or_default();
    let mut v: Value = serde_json::from_slice(&raw).unwrap_or(prepared.body.clone());
    strip_secrets(&mut v);
    serde_json::to_string(&v).unwrap_or_default()
}

fn strip_secrets(v: &mut Value) {
    match v {
        Value::Object(map) => {
            map.remove("authorization");
            map.remove("Authorization");
            map.remove("access_token");
            for child in map.values_mut() {
                strip_secrets(child);
            }
        }
        Value::Array(items) => {
            for child in items {
                strip_secrets(child);
            }
        }
        _ => {}
    }
}

pub fn policy_fire_early_still_zero() -> bool {
    FIRE_EARLY_MS == 0.0
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::buy::prepared_body_bytes;
    use std::net::TcpListener;

    #[test]
    fn dump_synack_matches_tcpdump() {
        assert!((dump_synack_rtt_ms() - DUMP_SYNACK_RTT_MS).abs() < 0.001);
        assert!((one_way_ms(DUMP_SYNACK_RTT_MS) - 107.365).abs() < 0.001);
        assert_eq!(FIRE_EARLY_MS, 0.0);
        assert!(policy_fire_early_still_zero());
    }

    #[test]
    fn oms_deadline_pulls_by_one_way() {
        let gate_ms = 1_000_000_i64;
        let lead = 107.365;
        let ns = oms_arrival_deadline_ns(gate_ms, lead);
        assert_eq!(ns, fire_deadline_ns(gate_ms, lead));
        assert_eq!(ns, 1_000_000 * 1_000_000 - (lead * 1_000_000.0).trunc() as i64);
    }

    #[test]
    fn postman_total_value() {
        let spec = OffsetBuySpec::default();
        let fields = postman_order_fields(&spec);
        assert_eq!(
            fields["totalValue"],
            calc_total_value(7130, 2000, POSTMAN_COMMISSION)
        );
        assert_eq!(fields["orderModelType"], 2);
        assert_eq!(fields["symbolIsin"], POSTMAN_ISIN);
        assert!(fields.get("id").is_none());
    }

    #[test]
    fn wrapped_body_splices_cdt_and_keeps_token_out_of_json() {
        let mut session = SessionCache::default();
        session.access_token = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.fake".into();
        let prepared = prepare_offset_t0_buy("https://api-mts.orbis.easytrader.ir", &session, &OffsetBuySpec::default());
        let cdt = order_create_datetime(None, 0.0);
        let raw = prepared_body_bytes(&prepared, &cdt).expect("template");
        let text = String::from_utf8_lossy(&raw);
        assert!(!text.contains("eyJ"));
        let v: Value = serde_json::from_slice(&raw).unwrap();
        assert_eq!(v["order"]["quantity"], 2000);
        assert_eq!(v["order"]["price"], 7130);
        assert_eq!(v["order"]["createDateTime"], cdt);
        assert_eq!(v["order"]["commission"], POSTMAN_COMMISSION);
        assert!(prepared.headers.iter().any(|(k, _)| k == "Authorization"));
    }

    #[test]
    fn flat_body_has_top_level_fields() {
        let session = SessionCache::default();
        let mut spec = OffsetBuySpec::default();
        spec.flat = true;
        spec.draft_id = Some("TESTID".into());
        let prepared = prepare_offset_t0_buy("https://example.test", &session, &spec);
        let raw = prepared_body_bytes(&prepared, "8/20/2026, 8:45:00 AM").unwrap();
        let v: Value = serde_json::from_slice(&raw).unwrap();
        assert_eq!(v["id"], "TESTID");
        assert_eq!(v["quantity"], 2000);
        assert!(v.get("order").is_none());
    }

    #[test]
    fn choose_lead_sources() {
        assert_eq!(choose_lead_ms(LeadSource::Synack, 107.0, Some(15.0), None).unwrap(), 107.0);
        assert_eq!(choose_lead_ms(LeadSource::Warm, 107.0, Some(15.0), None).unwrap(), 15.0);
        assert!(choose_lead_ms(LeadSource::Warm, 107.0, None, None).is_err());
        assert_eq!(choose_lead_ms(LeadSource::Manual, 1.0, None, Some(42.0)).unwrap(), 42.0);
    }

    #[test]
    fn localhost_connect_rtt_is_finite() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        std::thread::spawn(move || {
            let _ = listener.accept();
        });
        let ms = measure_synack_rtt_ms(addr, Duration::from_secs(2)).unwrap();
        assert!(ms >= 0.0 && ms < 500.0, "{ms}");
    }
}

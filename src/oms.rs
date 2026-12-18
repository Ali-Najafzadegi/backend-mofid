//! OMS reply classification — same codes the live engine branches on.

use crate::auth::SessionCache;
use crate::buy::{header_refs, order_create_datetime, prepare_lab_buy_from_session, BuyFields};
use crate::clock::CurlTiming;
use crate::transport::{Response, Transport, TransportError};
use serde_json::{json, Value};
use std::time::Instant;

pub const GROUP_STATE_CODES: &[&str] = &["11000", "GroupStateNotAllowError", "8702"];
pub const TRANSIENT_CODES: &[&str] = &["13021", "OrderIntervalError"];
pub const MARKETDATA_PATH: &str = "/symbols/api/marketdata";
pub const SYMBOLS_SOME_PATH: &str = "/symbols/api/symbols/some";

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum OmsClass {
    Ok,
    GroupClosed, // 11000 — later windows may retry
    Transient,   // 13021
    Hard,        // 7002 / 7005 / MoneyBalance
    Unknown,
}

impl OmsClass {
    pub fn as_str(&self) -> &'static str {
        match self {
            OmsClass::Ok => "ok",
            OmsClass::GroupClosed => "11000",
            OmsClass::Transient => "13021",
            OmsClass::Hard => "hard_error",
            OmsClass::Unknown => "unknown",
        }
    }
}

pub fn is_group_state_error(message: &str) -> bool {
    GROUP_STATE_CODES.iter().any(|c| message.contains(c))
}

pub fn is_transient_oms_error(message: &str) -> bool {
    TRANSIENT_CODES.iter().any(|c| message.contains(c))
}

pub fn is_hard_oms_error(message: &str) -> bool {
    if is_transient_oms_error(message) || is_group_state_error(message) {
        return false;
    }
    message.contains("7002") || message.contains("7005") || message.contains("MoneyBalance")
}

pub fn classify_message(ok: bool, message: &str) -> OmsClass {
    if ok {
        return OmsClass::Ok;
    }
    if is_group_state_error(message) {
        return OmsClass::GroupClosed;
    }
    if is_hard_oms_error(message) {
        return OmsClass::Hard;
    }
    if is_transient_oms_error(message) {
        return OmsClass::Transient;
    }
    OmsClass::Unknown
}

#[derive(Clone, Debug)]
pub struct SubmitResult {
    pub ok: bool,
    pub order_id: Option<String>,
    pub message: String,
    pub class: OmsClass,
    pub status_code: u32,
    pub rank: Option<i64>,
    pub quantity: Option<i64>,
    pub curl_timing: CurlTiming,
    pub raw: Option<Value>,
}

impl SubmitResult {
    pub fn from_http(resp: &Response) -> Self {
        if let Some(err) = &resp.error {
            return Self {
                ok: false,
                order_id: None,
                message: err.clone(),
                class: OmsClass::Unknown,
                status_code: resp.status_code,
                rank: None,
                quantity: None,
                curl_timing: resp.curl_timing.clone(),
                raw: None,
            };
        }
        let raw: Option<Value> = serde_json::from_slice(&resp.body).ok();
        let (ok_flag, order_id, message, rank, quantity) = if let Some(v) = raw.as_ref() {
            let ok_flag = resp.ok() && v.get("isSuccessful").and_then(|x| x.as_bool()) == Some(true);
            let order_id = json_order_id(v);
            let message = v
                .get("omsError")
                .and_then(|x| x.as_str())
                .or_else(|| v.get("message").and_then(|x| x.as_str()))
                .or_else(|| v.get("code").and_then(|x| x.as_str()))
                .unwrap_or("")
                .to_string();
            let rank = v.get("rank").and_then(|x| x.as_i64());
            let quantity = v.get("quantity").and_then(|x| x.as_i64());
            (ok_flag, order_id, message, rank, quantity)
        } else {
            (false, None, resp.text(), None, None)
        };
        let class = classify_message(ok_flag, &message);
        Self {
            ok: ok_flag,
            order_id,
            message,
            class,
            status_code: resp.status_code,
            rank,
            quantity,
            curl_timing: resp.curl_timing.clone(),
            raw,
        }
    }
}

#[derive(Clone, Debug)]
pub struct SymbolInfo {
    pub high_allowed_price: u64,
    pub max_valid_buy_volume: u64,
    pub symbol_name: String,
}

#[derive(Clone, Debug)]
pub struct OmsRejectProbe {
    pub ttfb_ms: f64,
    pub class: String,
    pub ok: bool,
}

fn json_order_id(v: &Value) -> Option<String> {
    v.get("id")
        .or_else(|| v.get("orderId"))
        .and_then(|x| {
            x.as_str()
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .or_else(|| x.as_i64().map(|n| n.to_string()))
                .or_else(|| x.as_u64().map(|n| n.to_string()))
        })
}

fn json_u64(v: &Value) -> Option<u64> {
    v.as_u64()
        .or_else(|| v.as_i64().map(|n| n.max(0) as u64))
        .or_else(|| v.as_f64().map(|n| n.max(0.0) as u64))
}

fn json_str(v: &Value) -> Option<String> {
    v.as_str().filter(|s| !s.is_empty()).map(|s| s.to_string())
}

pub fn oms_code_tag(message: &str, class: &OmsClass) -> String {
    for code in ["8006", "11000", "8702", "13021", "7002", "7005"] {
        if message.contains(code) {
            return code.to_string();
        }
    }
    class.as_str().to_string()
}

fn session_post_headers(session: &SessionCache) -> Vec<(String, String)> {
    let mut h = session.request_headers();
    h.push(("Accept".into(), "application/json, text/plain, */*".into()));
    h.push(("Accept-Language".into(), "fa".into()));
    h.push(("Content-Type".into(), "application/json".into()));
    h
}

fn post_json(
    tx: &mut Transport,
    url: &str,
    session: &SessionCache,
    body: &Value,
) -> Result<Value, TransportError> {
    let headers = session_post_headers(session);
    let refs: Vec<(&str, &str)> = headers.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
    let raw = serde_json::to_vec(body).map_err(|e| TransportError {
        code: -1,
        message: format!("json body: {e}"),
    })?;
    let resp = tx.request("POST", url, &refs, Some(&raw))?;
    if !resp.ok() {
        return Err(TransportError {
            code: resp.status_code as i32,
            message: format!("POST {url} status={}", resp.status_code),
        });
    }
    serde_json::from_slice(&resp.body).map_err(|e| TransportError {
        code: -1,
        message: format!("POST {url} not JSON: {e}"),
    })
}

/// Ceiling + 7005 cap from live OMS (marketdata + symbols/some).
pub fn fetch_symbol_info(
    tx: &mut Transport,
    session: &SessionCache,
    isin: &str,
    base_url: &str,
) -> Result<SymbolInfo, TransportError> {
    let base = base_url.trim_end_matches('/');
    let query = format!(
        "query {{marketData(request: {{ isins: [\"{isin}\"] }}) {{ symbolIsin symbolName highAllowedPrice lowAllowedPrice bestBuyPrice lastTradedPrice }}}}"
    );
    let md = post_json(
        tx,
        &format!("{base}{MARKETDATA_PATH}"),
        session,
        &json!({ "query": query }),
    )?;
    let row = md
        .pointer("/data/marketData/0")
        .or_else(|| md.get("marketData").and_then(|v| v.get(0)))
        .cloned()
        .ok_or_else(|| TransportError {
            code: -1,
            message: format!("no marketdata for {isin}"),
        })?;
    let high = json_u64(&row["highAllowedPrice"]).unwrap_or(0);
    let mut name = json_str(&row["symbolName"]).unwrap_or_default();

    let some = post_json(
        tx,
        &format!("{base}{SYMBOLS_SOME_PATH}"),
        session,
        &json!({ "isins": [isin] }),
    )?;
    let sym = some
        .get("symbols")
        .and_then(|v| v.as_array())
        .and_then(|a| a.first())
        .cloned();
    let max_buy = sym
        .as_ref()
        .and_then(|s| json_u64(&s["maxValidBuyVolume"]))
        .unwrap_or(0);
    if name.is_empty() {
        name = sym
            .as_ref()
            .and_then(|s| json_str(&s["symbolName"]))
            .unwrap_or_default();
    }
    if high == 0 {
        return Err(TransportError {
            code: -1,
            message: format!("highAllowedPrice missing for {isin}"),
        });
    }
    Ok(SymbolInfo {
        high_allowed_price: high,
        max_valid_buy_volume: max_buy,
        symbol_name: name,
    })
}

/// qty=1 POST — expected 8006 (or 11000 pre-gate). Measurement only.
pub fn probe_oms_reject(
    tx: &mut Transport,
    session: &SessionCache,
    isin: &str,
    symbol_name: &str,
    price: u64,
    base_url: &str,
    offset_ms: f64,
) -> Result<OmsRejectProbe, TransportError> {
    let cookie = session.cookie_header();
    let prepared = prepare_lab_buy_from_session(
        base_url,
        &session.access_token,
        &BuyFields {
            isin: isin.to_string(),
            symbol_name: symbol_name.to_string(),
            price: price as i64,
            quantity: 1,
        },
        if cookie.is_empty() {
            None
        } else {
            Some(cookie.as_str())
        },
        &session.origin,
        &session.referer,
    );
    let cdt = order_create_datetime(None, offset_ms);
    let raw = crate::buy::prepared_body_bytes(&prepared, &cdt).ok_or(TransportError {
        code: -1,
        message: "oms reject probe: buy template missing".into(),
    })?;
    let headers = header_refs(&prepared);
    let t0 = Instant::now();
    let resp = tx.request("POST", &prepared.url, &headers, Some(&raw))?;
    let wall_ms = t0.elapsed().as_secs_f64() * 1000.0;
    let ttfb_ms = resp
        .curl_timing
        .starttransfer_ms
        .filter(|v| *v > 0.0)
        .unwrap_or(wall_ms);
    let sub = SubmitResult::from_http(&resp);
    Ok(OmsRejectProbe {
        ttfb_ms,
        class: oms_code_tag(&sub.message, &sub.class),
        ok: sub.ok,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn group_closed_is_not_hard() {
        assert!(is_group_state_error("11000 GroupStateNotAllowError"));
        assert!(!is_hard_oms_error("11000 GroupStateNotAllowError"));
        assert_eq!(
            classify_message(false, "8702 market not open"),
            OmsClass::GroupClosed
        );
        assert!(!is_hard_oms_error("8702"));
    }

    #[test]
    fn interval_is_transient() {
        assert_eq!(
            classify_message(false, "13021 OrderIntervalError"),
            OmsClass::Transient
        );
        assert!(!is_hard_oms_error("13021 OrderIntervalError"));
    }

    #[test]
    fn money_and_volume_are_hard() {
        assert!(is_hard_oms_error("7002 MoneyBalance"));
        assert!(is_hard_oms_error("7005 invalid volume"));
        assert_eq!(classify_message(false, "7002 MoneyBalance"), OmsClass::Hard);
    }

    #[test]
    fn oms_code_tag_prefers_numeric() {
        assert_eq!(oms_code_tag("8006 min order", &OmsClass::Unknown), "8006");
        assert_eq!(
            oms_code_tag("11000 GroupStateNotAllowError", &OmsClass::GroupClosed),
            "11000"
        );
        assert_eq!(
            oms_code_tag("8702 market not open", &OmsClass::GroupClosed),
            "8702"
        );
    }

    #[test]
    fn classify_every_real_code_and_only_money_or_volume_is_hard() {
        let rows = [
            (true, "", OmsClass::Ok, false),
            (true, "7002 MoneyBalance", OmsClass::Ok, true),
            (false, "11000", OmsClass::GroupClosed, false),
            (false, "GroupStateNotAllowError", OmsClass::GroupClosed, false),
            (false, "8702 market not open", OmsClass::GroupClosed, false),
            (false, "13021", OmsClass::Transient, false),
            (false, "OrderIntervalError", OmsClass::Transient, false),
            (false, "7002", OmsClass::Hard, true),
            (false, "7002 MoneyBalance", OmsClass::Hard, true),
            (false, "MoneyBalance", OmsClass::Hard, true),
            (false, "7005 invalid volume", OmsClass::Hard, true),
            (
                false,
                "محدوده زمانی سفارش معتبر نمی‌باشد",
                OmsClass::Unknown,
                false,
            ),
            (
                false,
                "محدوده زمانی سفارش معتبر نمی‌باشد!",
                OmsClass::Unknown,
                false,
            ),
            (false, "8006 min order", OmsClass::Unknown, false),
            (false, "", OmsClass::Unknown, false),
        ];
        let mut hard = Vec::new();
        let mut keep = Vec::new();
        for (ok, message, class, message_is_hard) in rows {
            assert_eq!(classify_message(ok, message), class, "{message}");
            assert_eq!(is_hard_oms_error(message), message_is_hard, "{message}");
            if class == OmsClass::Hard {
                hard.push(message);
            } else {
                keep.push((message, class));
            }
        }
        assert_eq!(
            hard,
            ["7002", "7002 MoneyBalance", "MoneyBalance", "7005 invalid volume"]
        );
        assert!(keep.iter().all(|(_, class)| *class != OmsClass::Hard));
        assert_eq!(
            GROUP_STATE_CODES,
            ["11000", "GroupStateNotAllowError", "8702"]
        );
        assert_eq!(TRANSIENT_CODES, ["13021", "OrderIntervalError"]);
        assert_eq!(OmsClass::Ok.as_str(), "ok");
        assert_eq!(OmsClass::GroupClosed.as_str(), "11000");
        assert_eq!(OmsClass::Transient.as_str(), "13021");
        assert_eq!(OmsClass::Hard.as_str(), "hard_error");
        assert_eq!(OmsClass::Unknown.as_str(), "unknown");
    }

    #[test]
    fn group_and_interval_win_over_a_hard_code_in_the_same_text() {
        let rows = [
            (
                "11000 GroupStateNotAllowError 7002 MoneyBalance",
                OmsClass::GroupClosed,
            ),
            ("8702 then 7005 invalid volume", OmsClass::GroupClosed),
            (
                "GroupStateNotAllowError and 7002",
                OmsClass::GroupClosed,
            ),
            (
                "13021 OrderIntervalError plus 7002 MoneyBalance",
                OmsClass::Transient,
            ),
            ("7005 invalid volume but 13021", OmsClass::Transient),
            (
                "11000 and 13021 and 7002 MoneyBalance",
                OmsClass::GroupClosed,
            ),
        ];
        for (message, class) in rows {
            assert!(
                !is_hard_oms_error(message),
                "hard must not win: {message}"
            );
            assert_eq!(classify_message(false, message), class, "{message}");
        }
        assert_eq!(
            classify_message(true, "11000 7002 MoneyBalance"),
            OmsClass::Ok
        );
    }

    fn http_body(status: u32, body: &str) -> crate::transport::Response {
        crate::transport::Response {
            status_code: status,
            url: "http://127.0.0.1/core/api/v2/order".into(),
            method: "POST".into(),
            headers: Vec::new(),
            body: body.as_bytes().to_vec(),
            duration_ms: 1.0,
            curl_timing: crate::clock::CurlTiming {
                namelookup_ms: None,
                connect_ms: None,
                appconnect_ms: None,
                pretransfer_ms: None,
                starttransfer_ms: None,
                total_ms: None,
            },
            error: None,
            num_connects: 0,
        }
    }

    #[test]
    fn from_http_object_is_a_sit_array_and_empty_batch_are_not() {
        let sit = SubmitResult::from_http(&http_body(
            200,
            r#"{"isSuccessful":true,"id":"1121abc","message":"","omsError":null}"#,
        ));
        assert!(sit.ok);
        assert_eq!(sit.class, OmsClass::Ok);
        assert_eq!(sit.order_id.as_deref(), Some("1121abc"));

        let outside = SubmitResult::from_http(&http_body(
            200,
            r#"{"isSuccessful":false,"id":"","message":"محدوده زمانی سفارش معتبر نمی‌باشد!","omsError":null}"#,
        ));
        assert!(!outside.ok);
        assert_eq!(outside.class, OmsClass::Unknown);
        assert_ne!(outside.class, OmsClass::Ok);
        assert_eq!(outside.order_id, None);
        assert!(outside.message.contains("محدوده زمانی سفارش معتبر نمی‌باشد"));

        let batch = SubmitResult::from_http(&http_body(
            200,
            r#"[{"isSuccessful":true,"id":"should-not-sit"}]"#,
        ));
        assert!(!batch.ok);
        assert_eq!(batch.class, OmsClass::Unknown);
        assert_ne!(batch.class, OmsClass::Ok);
        assert_eq!(batch.order_id, None);

        let empty = SubmitResult::from_http(&http_body(200, "[]"));
        assert!(!empty.ok);
        assert_eq!(empty.class, OmsClass::Unknown);
        assert_ne!(empty.class, OmsClass::Ok);
        assert_eq!(empty.message, "");
        assert_eq!(empty.order_id, None);

        let money = SubmitResult::from_http(&http_body(
            200,
            r#"{"isSuccessful":false,"omsError":"7002 MoneyBalance"}"#,
        ));
        assert_eq!(money.class, OmsClass::Hard);
        assert!(is_hard_oms_error(&money.message));
    }
}

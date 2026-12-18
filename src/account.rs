//! Account snapshot — same GETs as `collector/account.py` / `tools/fetch_account.py`.
//! Never logs tokens or cookies.

use crate::login::MOBILE_ORIGIN;
use crate::probe::MTS_BASE;
use crate::transport::{Transport, TransportError};
use serde_json::Value;

pub const MONEY_PATH: &str = "/easy/api/money";
pub const PERFORMANCE_PATH: &str = "/assetmodule/api/performance";
pub const DRAFT_LIST_PATH: &str = "/easy/api/draft";
pub const ORDER_LIST_PATH: &str = "/core/api/order";
pub const MARKET_WATCH_PATH: &str = "/easy/api/MarketWatch";

#[derive(Debug)]
pub struct AccountError {
    pub message: String,
}

impl std::fmt::Display for AccountError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}", self.message)
    }
}

impl std::error::Error for AccountError {}

impl From<TransportError> for AccountError {
    fn from(e: TransportError) -> Self {
        AccountError {
            message: format!("account transport: {e}"),
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct BuyingPower {
    pub buy_power_t0: f64,
    pub buy_power_t1: f64,
    pub buy_power_t2: f64,
    pub settlement_t0: f64,
    pub settlement_t1: f64,
    pub settlement_t2: f64,
    pub block: f64,
    pub margin_block: f64,
    pub credit: f64,
    pub wallet_withdraw_t0: f64,
    pub hami_balance: f64,
}

impl BuyingPower {
    pub fn from_api(j: &Value) -> Self {
        Self {
            buy_power_t0: num(j.get("buyPowerT0")),
            buy_power_t1: num(j.get("buyPowerT1")),
            buy_power_t2: num(j.get("buyPowerT2")),
            settlement_t0: num(j.get("t0")),
            settlement_t1: num(j.get("t1")),
            settlement_t2: num(j.get("t2")),
            block: num(j.get("block")),
            margin_block: num(j.get("marginBlock")),
            credit: num(j.get("credit")),
            wallet_withdraw_t0: num(j.get("walletWithdrawBalanceT0")),
            hami_balance: num(j.get("hamiBalance")),
        }
    }

    /// Conservative usable power: max(T0, T1, T2).
    pub fn effective_rials(&self) -> u64 {
        self.buy_power_t0
            .max(self.buy_power_t1)
            .max(self.buy_power_t2)
            .max(0.0) as u64
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Holding {
    pub isin: String,
    pub name: String,
    pub quantity: i64,
    pub bonus_shares: i64,
    pub stock_right: i64,
    pub portfolio_value: Option<f64>,
    pub last_price_value: Option<f64>,
    pub buy_avg_price: Option<f64>,
    pub buy_amount: Option<f64>,
}

impl Holding {
    pub fn from_api(item: &Value) -> Self {
        Self {
            isin: str_field(item, &["symbolIsin", "isin"]),
            name: str_field(item, &["symbolName", "name"]),
            quantity: int_field(item, &["asset", "quantity"]),
            bonus_shares: int_field(item, &["bonusShareVolume"]),
            stock_right: int_field(item, &["stockRightVolume"]),
            portfolio_value: opt_num(item.get("totalDPSAmount")),
            last_price_value: opt_num(item.get("lastDPSAmount")),
            buy_avg_price: opt_num(item.get("totalBuyAveragePrice")),
            buy_amount: opt_num(item.get("totalBuyAmount")),
        }
    }

    pub fn total_shares(&self) -> i64 {
        self.quantity + self.bonus_shares + self.stock_right
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct OrderLine {
    pub isin: String,
    pub side: String,
    pub quantity: i64,
    pub price: Option<f64>,
    pub status: String,
}

impl OrderLine {
    pub fn from_api(item: &Value) -> Self {
        Self {
            isin: str_field(item, &["symbolIsin", "isin", "symbol"]),
            side: str_field(item, &["orderSide", "side", "type"]),
            quantity: int_field(item, &["quantity", "volume", "count"]),
            price: opt_num(item.get("price"))
                .or_else(|| opt_num(item.get("orderPrice")))
                .or_else(|| opt_num(item.get("limitPrice"))),
            status: {
                let s = str_field(item, &["orderStatus", "status"]);
                if s.is_empty() {
                    "draft".into()
                } else {
                    s
                }
            },
        }
    }
}

#[derive(Clone, Debug)]
pub struct AccountSnapshot {
    pub buying_power: BuyingPower,
    pub holdings: Vec<Holding>,
    pub open_orders: Vec<OrderLine>,
    pub drafts: Vec<OrderLine>,
    pub watchlist_isins: Vec<String>,
    pub watchlist_name: Option<String>,
    pub money_status: u32,
    pub performance_status: u32,
}

impl AccountSnapshot {
    pub fn holdings_count(&self) -> usize {
        self.holdings.len()
    }

    pub fn total_portfolio_value(&self) -> f64 {
        self.holdings
            .iter()
            .map(|h| h.portfolio_value.unwrap_or(0.0))
            .sum()
    }
}

fn num(v: Option<&Value>) -> f64 {
    opt_num(v).unwrap_or(0.0)
}

fn opt_num(v: Option<&Value>) -> Option<f64> {
    let v = v?;
    v.as_f64()
        .or_else(|| v.as_i64().map(|n| n as f64))
        .or_else(|| v.as_u64().map(|n| n as f64))
        .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
}

fn str_field(item: &Value, keys: &[&str]) -> String {
    for k in keys {
        if let Some(s) = item.get(*k).and_then(|v| v.as_str()) {
            if !s.is_empty() {
                return s.to_string();
            }
        }
    }
    String::new()
}

fn int_field(item: &Value, keys: &[&str]) -> i64 {
    for k in keys {
        if let Some(n) = opt_num(item.get(*k)) {
            return n as i64;
        }
    }
    0
}

fn has_asset(item: &Value) -> bool {
    match item.get("asset") {
        Some(Value::Null) | None => false,
        Some(v) => opt_num(Some(v)).unwrap_or(0.0) != 0.0 || v.as_bool() == Some(true),
    }
}

pub fn holdings_from_performance(perf: &Value) -> Vec<Holding> {
    let items = match perf.get("items").and_then(|v| v.as_array()) {
        Some(a) => a,
        None => return Vec::new(),
    };
    let mut holdings: Vec<Holding> = items
        .iter()
        .filter(|i| has_asset(i))
        .map(Holding::from_api)
        .collect();
    holdings.sort_by(|a, b| a.name.cmp(&b.name));
    holdings
}

pub fn orders_from_list(raw: &Value) -> Vec<OrderLine> {
    if let Some(arr) = raw.as_array() {
        return arr.iter().map(OrderLine::from_api).collect();
    }
    if let Some(arr) = raw.get("orders").and_then(|v| v.as_array()) {
        return arr.iter().map(OrderLine::from_api).collect();
    }
    Vec::new()
}

pub fn watchlist_from_api(raw: &Value) -> (Option<String>, Vec<String>) {
    let Some(arr) = raw.as_array() else {
        return (None, Vec::new());
    };
    let Some(cat) = arr.first() else {
        return (None, Vec::new());
    };
    let name = cat.get("name").and_then(|v| v.as_str()).map(|s| s.to_string());
    let mut isins = Vec::new();
    if let Some(syms) = cat.get("watchCategorySymbols").and_then(|v| v.as_array()) {
        for sym in syms {
            let isin = str_field(sym, &["symbolIsin", "isin"]);
            if !isin.is_empty() {
                isins.push(isin);
            }
        }
    }
    (name, isins)
}

fn account_headers<'a>(
    token: &'a str,
    cookie: Option<&'a str>,
    extra: &'a [(&'a str, &'a str)],
) -> Vec<(&'a str, &'a str)> {
    let mut h = vec![
        ("Accept", "application/json, text/plain, */*"),
        ("Authorization", token),
        ("Origin", MOBILE_ORIGIN),
        ("Referer", "https://m.easytrader.ir/"),
    ];
    h.extend_from_slice(extra);
    if let Some(c) = cookie {
        if !c.is_empty() {
            h.push(("Cookie", c));
        }
    }
    h
}

fn get_json(
    tx: &mut Transport,
    url: &str,
    headers: &[(&str, &str)],
    required: bool,
    step: &str,
) -> Result<(u32, Option<Value>), AccountError> {
    let resp = tx.request("GET", url, headers, None)?;
    if !resp.ok() {
        if required {
            return Err(AccountError {
                message: format!(
                    "{step} failed [{}] len={}",
                    resp.status_code,
                    resp.body.len()
                ),
            });
        }
        return Ok((resp.status_code, None));
    }
    Ok((resp.status_code, resp.json()))
}

pub const ORDER_HISTORY_PATH: &str = "/easy/api/orderHistory/orderReport";

/// The query the web app's "orders history" page sends. Read-only: it lists orders,
/// rejected ones included, and places nothing.
pub fn order_history_query(page: u32, page_size: u32, sort_dir: Option<i32>) -> Value {
    let mut sieve = serde_json::json!({"page": page, "pageSize": page_size, "filters": []});
    if let Some(dir) = sort_dir {
        sieve["sort"] = serde_json::json!({"column": "createDateTime", "dir": dir});
    }
    serde_json::json!({"sieveModel": sieve, "searchTadbir": true})
}

/// One page of the order history, as the broker sent it.
pub fn fetch_order_history(
    tx: &mut Transport,
    access_token: &str,
    cookie_header: Option<&str>,
    base_url: &str,
    page: u32,
    page_size: u32,
    sort_dir: Option<i32>,
) -> Result<(u32, String), AccountError> {
    let base = base_url.trim_end_matches('/');
    let bearer = format!("Bearer {access_token}");
    let headers = account_headers(&bearer, cookie_header, &[("Content-Type", "application/json")]);
    let body = order_history_query(page, page_size, sort_dir).to_string();
    let resp = tx.request(
        "POST",
        &format!("{base}{ORDER_HISTORY_PATH}"),
        &headers,
        Some(body.as_bytes()),
    )?;
    Ok((resp.status_code, resp.text()))
}

/// Pull money + performance (required) and orders/drafts/watchlist (best-effort).
pub fn fetch_account_snapshot(
    tx: &mut Transport,
    access_token: &str,
    cookie_header: Option<&str>,
    base_url: &str,
) -> Result<AccountSnapshot, AccountError> {
    let base = base_url.trim_end_matches('/');
    let bearer = format!("Bearer {access_token}");
    let extra_fa = [("Accept-Language", "fa")];

    let money_h = account_headers(&bearer, cookie_header, &[]);
    let (money_status, money) = get_json(
        tx,
        &format!("{base}{MONEY_PATH}"),
        &money_h,
        true,
        "money",
    )?;
    let money = money.ok_or_else(|| AccountError {
        message: "money response not JSON".into(),
    })?;

    let perf_h = account_headers(&bearer, cookie_header, &extra_fa);
    let (performance_status, perf) = get_json(
        tx,
        &format!("{base}{PERFORMANCE_PATH}"),
        &perf_h,
        true,
        "performance",
    )?;
    let perf = perf.ok_or_else(|| AccountError {
        message: "performance response not JSON".into(),
    })?;

    let opt_h = account_headers(&bearer, cookie_header, &[]);
    let drafts_raw = get_json(
        tx,
        &format!("{base}{DRAFT_LIST_PATH}"),
        &opt_h,
        false,
        "draft-list",
    )?
    .1;
    let orders_raw = get_json(
        tx,
        &format!("{base}{ORDER_LIST_PATH}"),
        &opt_h,
        false,
        "order-list",
    )?
    .1;
    let watch_raw = get_json(
        tx,
        &format!("{base}{MARKET_WATCH_PATH}"),
        &opt_h,
        false,
        "market-watch",
    )?
    .1;

    let drafts = drafts_raw
        .as_ref()
        .map(orders_from_list)
        .unwrap_or_default();
    let open_orders = orders_raw
        .as_ref()
        .map(orders_from_list)
        .unwrap_or_default();
    let (watchlist_name, watchlist_isins) = watch_raw
        .as_ref()
        .map(watchlist_from_api)
        .unwrap_or((None, Vec::new()));

    Ok(AccountSnapshot {
        buying_power: BuyingPower::from_api(&money),
        holdings: holdings_from_performance(&perf),
        open_orders,
        drafts,
        watchlist_isins,
        watchlist_name,
        money_status,
        performance_status,
    })
}

/// Money GET only — used at arm time for FireParams.qty.
pub fn fetch_buying_power_rials(
    tx: &mut Transport,
    access_token: &str,
    cookie_header: Option<&str>,
    base_url: &str,
) -> Result<u64, AccountError> {
    let base = base_url.trim_end_matches('/');
    let bearer = format!("Bearer {access_token}");
    let headers = account_headers(&bearer, cookie_header, &[]);
    let (_status, money) = get_json(
        tx,
        &format!("{base}{MONEY_PATH}"),
        &headers,
        true,
        "money",
    )?;
    let money = money.ok_or_else(|| AccountError {
        message: "money response not JSON".into(),
    })?;
    Ok(BuyingPower::from_api(&money).effective_rials())
}

pub fn fmt_rial(n: Option<f64>) -> String {
    let Some(n) = n else {
        return "—".into();
    };
    fmt_int(n.round() as i64)
}

pub fn fmt_int(v: i64) -> String {
    let neg = v < 0;
    let s = v.unsigned_abs().to_string();
    let mut out = String::new();
    for (i, c) in s.chars().rev().enumerate() {
        if i > 0 && i % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    let mut r: String = out.chars().rev().collect();
    if neg {
        r.insert(0, '-');
    }
    r
}

pub fn print_snapshot(snap: &AccountSnapshot) {
    let bp = &snap.buying_power;
    println!("account fetch OK  money={} performance={}", snap.money_status, snap.performance_status);
    println!();
    println!("── buying power (rial) ──");
    println!("  T0          {}", fmt_rial(Some(bp.buy_power_t0)));
    println!("  T1          {}", fmt_rial(Some(bp.buy_power_t1)));
    println!("  T2          {}", fmt_rial(Some(bp.buy_power_t2)));
    println!("  settlement T0/T1/T2  {} / {} / {}",
        fmt_rial(Some(bp.settlement_t0)),
        fmt_rial(Some(bp.settlement_t1)),
        fmt_rial(Some(bp.settlement_t2))
    );
    println!(
        "  block {}  margin {}  credit {}  walletT0 {}  hami {}",
        fmt_rial(Some(bp.block)),
        fmt_rial(Some(bp.margin_block)),
        fmt_rial(Some(bp.credit)),
        fmt_rial(Some(bp.wallet_withdraw_t0)),
        fmt_rial(Some(bp.hami_balance))
    );
    println!();
    println!(
        "── portfolio  {} symbols  value ~{} ──",
        snap.holdings_count(),
        fmt_rial(Some(snap.total_portfolio_value()))
    );
    println!(
        "{:<16} {:<14} {:>8} {:>8} {:>8} {:>14} {:>12} {:>14}",
        "name", "isin", "qty", "bonus", "rights", "value", "avg", "last"
    );
    println!("{}", "-".repeat(100));
    for h in &snap.holdings {
        println!(
            "{:<16} {:<14} {:>8} {:>8} {:>8} {:>14} {:>12} {:>14}",
            truncate(&h.name, 16),
            h.isin,
            fmt_int(h.quantity),
            fmt_int(h.bonus_shares),
            fmt_int(h.stock_right),
            fmt_rial(h.portfolio_value),
            fmt_rial(h.buy_avg_price),
            fmt_rial(h.last_price_value)
        );
    }
    if snap.holdings.is_empty() {
        println!("  (no positions)");
    }
    println!();
    println!(
        "── open orders: {}  drafts: {} ──",
        snap.open_orders.len(),
        snap.drafts.len()
    );
    for (label, rows) in [("OPEN", &snap.open_orders), ("DRAFT", &snap.drafts)] {
        for o in rows {
            println!(
                "  [{label}] {} {} qty={} price={} status={}",
                o.isin,
                o.side,
                fmt_int(o.quantity),
                fmt_rial(o.price),
                o.status
            );
        }
    }
    if snap.open_orders.is_empty() && snap.drafts.is_empty() {
        println!("  (none)");
    }
    println!();
    let wl = snap.watchlist_name.as_deref().unwrap_or("watchlist");
    println!("── {wl} — {} symbols ──", snap.watchlist_isins.len());
    for isin in &snap.watchlist_isins {
        println!("  {isin}");
    }
}

fn truncate(s: &str, max_chars: usize) -> String {
    let n = s.chars().count();
    if n <= max_chars {
        return s.to_string();
    }
    s.chars().take(max_chars).collect()
}

pub fn default_mts_base() -> &'static str {
    MTS_BASE
}

#[cfg(test)]
mod tests {
    #[test]
    fn order_history_query_is_the_web_app_report_query() {
        let q = super::order_history_query(2, 200, None);
        assert_eq!(q["searchTadbir"], true);
        assert_eq!(q["sieveModel"]["page"], 2);
        assert_eq!(q["sieveModel"]["pageSize"], 200);
        assert!(q["sieveModel"].get("sort").is_none());
        let q = super::order_history_query(1, 50, Some(1));
        assert_eq!(q["sieveModel"]["sort"]["column"], "createDateTime");
        assert_eq!(q["sieveModel"]["sort"]["dir"], 1);
        assert!(!super::ORDER_HISTORY_PATH.contains("v2/order"));
    }

    use super::*;
    use serde_json::json;

    #[test]
    fn money_and_holdings_parse() {
        let money = json!({
            "buyPowerT0": 1_000_000,
            "buyPowerT1": 2,
            "buyPowerT2": 3,
            "t0": 10,
            "block": 50,
            "hamiBalance": 7
        });
        let bp = BuyingPower::from_api(&money);
        assert_eq!(bp.buy_power_t0, 1_000_000.0);
        assert_eq!(bp.block, 50.0);
        assert_eq!(bp.hami_balance, 7.0);

        let perf = json!({
            "items": [
                {
                    "symbolIsin": "IRO1AAAA0001",
                    "symbolName": "آلفا",
                    "asset": 100,
                    "bonusShareVolume": 2,
                    "stockRightVolume": 1,
                    "totalDPSAmount": 5000,
                    "totalBuyAveragePrice": 50
                },
                { "symbolIsin": "IRO1ZERO0001", "symbolName": "صفر", "asset": 0 }
            ]
        });
        let hs = holdings_from_performance(&perf);
        assert_eq!(hs.len(), 1);
        assert_eq!(hs[0].isin, "IRO1AAAA0001");
        assert_eq!(hs[0].quantity, 100);
        assert_eq!(hs[0].total_shares(), 103);
        assert_eq!(fmt_int(1_000_000), "1,000,000");
    }

    #[test]
    fn watchlist_and_orders() {
        let watch = json!([{
            "name": "دیدبان من",
            "watchCategorySymbols": [
                { "symbolIsin": "IRO1TBAN0001" },
                { "symbolIsin": "IRO1FKHZ0001" }
            ]
        }]);
        let (name, isins) = watchlist_from_api(&watch);
        assert_eq!(name.as_deref(), Some("دیدبان من"));
        assert_eq!(isins.len(), 2);

        let orders = json!({ "orders": [{
            "symbolIsin": "IRO1TBAN0001",
            "orderSide": "Buy",
            "quantity": 10,
            "price": 18710,
            "orderStatus": "OnBoard"
        }]});
        let rows = orders_from_list(&orders);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].quantity, 10);
    }
}

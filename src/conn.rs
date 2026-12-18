//! Warm TCP/TLS pool. Phase 1 does not send `/core/api/v2/order`.
//!
//! `send` / `send_on` return after the request bytes are flushed to the
//! socket. The `JoinHandle` is the response read, already running. The
//! caller must not await that handle before the next send. The phase-1
//! cap of 2 requests/second/connection is not enforced here. It lives in
//! `warm_probe` and must not be copied into the phase-2 fire path.

use bytes::Bytes;
use crossbeam_channel::Sender as LockFreeSender;
use http_body_util::{BodyExt, Full};
use rustls::pki_types::ServerName;
use rustls::ClientConfig;
use std::fmt;
use std::io;
use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadBuf};
use tokio::net::TcpStream;
use tokio::sync::{mpsc, oneshot, watch, Notify, OwnedSemaphorePermit, Semaphore};
use tokio::task::JoinHandle;

pub const ORDER_PATH: &str = "/core/api/v2/order";

/// One reconnect per dead slot, and no more than this many attempts in a burst.
pub const BURST_RECONNECT_CAP: usize = 16;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HsKind {
    Tcp,
    Tls,
}

#[derive(Clone, Debug)]
pub struct HsEvent {
    pub kind: HsKind,
    pub slot: usize,
    pub at_unix_ms: i64,
}

#[derive(Clone, Debug)]
pub struct ColdSample {
    pub slot: usize,
    pub tcp_connect_ms: f64,
    pub tls_handshake_ms: f64,
    pub first_request_ms: f64,
}

#[derive(Clone, Debug)]
pub struct Reconnect {
    pub slot: usize,
    pub cause: String,
    pub at_unix_ms: i64,
}

#[derive(Clone, Debug)]
pub struct RepairReport {
    pub repaired: Vec<usize>,
}

pub struct RawResp {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Bytes,
    pub connection_close: bool,
}

impl fmt::Debug for RawResp {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let headers: Vec<(&str, &str)> = self
            .headers
            .iter()
            .map(|(k, v)| {
                if is_secret_header(k) {
                    (k.as_str(), "[redacted]")
                } else {
                    (k.as_str(), v.as_str())
                }
            })
            .collect();
        f.debug_struct("RawResp")
            .field("status", &self.status)
            .field("headers", &headers)
            .field("body_len", &self.body.len())
            .finish()
    }
}

impl RawResp {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.as_str())
    }
}

/// What a failed shot actually was. Routing does not read this.
#[derive(Debug, Clone)]
pub struct TransportFault {
    pub kind: String,
    pub h2_code: Option<u32>,
    pub h2_name: Option<String>,
    pub last_stream_id: Option<u32>,
    pub initiator: String,
    pub conn_age_ms: Option<u64>,
    pub inflight: Option<usize>,
    pub remembered_goaway: Option<u32>,
    pub detail: String,
}

impl TransportFault {
    pub fn bare(detail: impl Into<String>) -> Self {
        classify_text(&detail.into(), None, None)
    }

    pub fn to_json(&self) -> serde_json::Value {
        serde_json::json!({
            "kind": self.kind,
            "h2_code": self.h2_code,
            "h2_name": self.h2_name,
            "last_stream_id": self.last_stream_id,
            "initiator": self.initiator,
            "conn_age_ms": self.conn_age_ms,
            "inflight": self.inflight,
            "remembered_goaway": self.remembered_goaway,
            "detail": self.detail,
        })
    }
}

#[derive(Debug, Clone)]
pub struct ConnError {
    message: String,
    saturated: bool,
    goaway: Option<u32>,
    fault: Box<TransportFault>,
}

impl ConnError {
    fn new(message: impl Into<String>) -> Self {
        let message = message.into();
        Self {
            fault: Box::new(classify_text(&message, None, None)),
            message,
            saturated: false,
            goaway: None,
        }
    }

    fn h2(prefix: &str, err: h2::Error) -> Self {
        let goaway = goaway_error_code(&err);
        let mut fault = classify_h2(&err, None, None);
        fault.detail = format!("{prefix}: {err}");
        Self {
            message: fault.detail.clone(),
            saturated: false,
            goaway,
            fault: Box::new(fault),
        }
    }

    fn with_goaway(message: impl Into<String>, code: u32) -> Self {
        let message = message.into();
        let mut fault = classify_text(&message, None, None);
        fault.kind = "goaway".into();
        fault.h2_code = Some(code);
        fault.h2_name = Some(h2_reason_name(code));
        Self {
            message,
            saturated: false,
            goaway: Some(code),
            fault: Box::new(fault),
        }
    }

    pub fn fault(&self) -> &TransportFault {
        &self.fault
    }

    pub fn saturated() -> Self {
        let message = "all connections are at stream capacity".to_string();
        Self {
            fault: Box::new(classify_text(&message, None, None)),
            message,
            saturated: true,
            goaway: None,
        }
    }

    pub fn is_saturated(&self) -> bool {
        self.saturated
    }

    pub fn goaway(&self) -> Option<u32> {
        self.goaway
    }

    fn stamped(mut self, meter: &SlotMeter) -> Self {
        let blank = TransportFault::bare("");
        let fault = std::mem::replace(&mut *self.fault, blank);
        let fault = meter.stamp(fault);
        self.message = fault.detail.clone();
        self.fault = Box::new(fault);
        self
    }
}

impl fmt::Display for ConnError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for ConnError {}

fn is_secret_header(name: &str) -> bool {
    name.eq_ignore_ascii_case("authorization")
        || name.eq_ignore_ascii_case("cookie")
        || name.eq_ignore_ascii_case("set-cookie")
}

fn require_order_path(path: &str) -> Result<(), ConnError> {
    let path = path.split('?').next().unwrap_or(path);
    if path == ORDER_PATH {
        Ok(())
    } else {
        Err(ConnError::new(
            "submit_order only sends /core/api/v2/order",
        ))
    }
}

fn classify_text(detail: &str, age_ms: Option<u64>, inflight: Option<usize>) -> TransportFault {
    let lower = detail.to_ascii_lowercase();
    let (kind, initiator) = if lower.contains("timed out") {
        ("timeout", "local")
    } else if lower.contains("connection reset") || lower.contains("connection aborted") {
        ("tcp_rst", "remote")
    } else if lower.contains("close_notify") || lower.contains("tls") {
        ("tls_close", "remote")
    } else {
        ("unknown", "unknown")
    };
    TransportFault {
        kind: kind.into(),
        h2_code: None,
        h2_name: None,
        last_stream_id: None,
        initiator: initiator.into(),
        conn_age_ms: age_ms,
        inflight,
        remembered_goaway: None,
        detail: detail.into(),
    }
}

/// Connection-level failures. `rst_stream` and `timeout` leave the socket in rotation.
pub fn fault_retires_conn(kind: &str) -> bool {
    matches!(
        kind,
        "goaway" | "tcp_rst" | "tcp_close" | "tls_close" | "peer_close" | "h2_protocol"
    )
}

fn stream_permits(server: usize, budget: usize) -> usize {
    let server = server.clamp(1, 256);
    if budget == 0 {
        server
    } else {
        server.min(budget.max(1))
    }
}

fn mono_ms() -> u64 {
    static START: std::sync::OnceLock<Instant> = std::sync::OnceLock::new();
    START
        .get_or_init(Instant::now)
        .elapsed()
        .as_millis() as u64
}

fn classify_h2(err: &h2::Error, age_ms: Option<u64>, inflight: Option<usize>) -> TransportFault {
    let code = err.reason().map(u32::from);
    let name = code.map(h2_reason_name);
    let initiator = if err.is_remote() {
        "remote"
    } else if err.is_library() {
        "library"
    } else if err.is_io() {
        "remote"
    } else {
        "local"
    };
    let kind = if err.is_reset() {
        "rst_stream"
    } else if err.is_go_away() {
        "goaway"
    } else if err.is_io() {
        io_kind(err.get_io())
    } else {
        "h2_protocol"
    };
    TransportFault {
        kind: kind.into(),
        h2_code: code,
        h2_name: name,
        last_stream_id: None,
        initiator: initiator.into(),
        conn_age_ms: age_ms,
        inflight,
        remembered_goaway: None,
        detail: err.to_string(),
    }
}

fn io_kind(io: Option<&std::io::Error>) -> &'static str {
    let Some(io) = io else {
        return "tcp_close";
    };
    let msg = io.to_string().to_ascii_lowercase();
    if msg.contains("close_notify") || msg.contains("tls") {
        return "tls_close";
    }
    match io.kind() {
        std::io::ErrorKind::ConnectionReset | std::io::ErrorKind::ConnectionAborted => "tcp_rst",
        std::io::ErrorKind::UnexpectedEof => "peer_close",
        std::io::ErrorKind::BrokenPipe => "tcp_rst",
        _ if msg.contains("reset") => "tcp_rst",
        _ => "tcp_close",
    }
}

fn h2_reason_name(code: u32) -> String {
    match code {
        0 => "NO_ERROR",
        1 => "PROTOCOL_ERROR",
        2 => "INTERNAL_ERROR",
        3 => "FLOW_CONTROL_ERROR",
        4 => "SETTINGS_TIMEOUT",
        5 => "STREAM_CLOSED",
        6 => "FRAME_SIZE_ERROR",
        7 => "REFUSED_STREAM",
        8 => "CANCEL",
        9 => "COMPRESSION_ERROR",
        10 => "CONNECT_ERROR",
        11 => "ENHANCE_YOUR_CALM",
        12 => "INADEQUATE_SECURITY",
        13 => "HTTP_1_1_REQUIRED",
        other => return format!("unknown_{other}"),
    }
    .to_string()
}

struct SlotMeter {
    opened_unix_ms: i64,
    sem: Arc<Semaphore>,
    capacity: usize,
}

impl SlotMeter {
    fn age_ms(&self) -> u64 {
        unix_ms().saturating_sub(self.opened_unix_ms) as u64
    }

    fn inflight(&self) -> usize {
        self.capacity.saturating_sub(self.sem.available_permits())
    }

    fn stamp(&self, mut fault: TransportFault) -> TransportFault {
        if fault.conn_age_ms.is_none() {
            fault.conn_age_ms = Some(self.age_ms());
        }
        if fault.inflight.is_none() {
            fault.inflight = Some(self.inflight());
        }
        fault
    }
}

/// Non-zero h2 GOAWAY / connection error. `NO_ERROR` is a graceful close.
pub fn goaway_error_code(err: &h2::Error) -> Option<u32> {
    if err.is_go_away() {
        let code = u32::from(err.reason()?);
        return if code == 0 { None } else { Some(code) };
    }
    let text = err.to_string();
    if !text.starts_with("connection error") {
        return None;
    }
    let code = u32::from(err.reason()?);
    if code == 0 {
        None
    } else {
        Some(code)
    }
}

pub fn reject_order_path(path: &str) -> Result<(), ConnError> {
    let path = path.split('?').next().unwrap_or(path);
    if path == ORDER_PATH || path.starts_with("/core/api/v2/order/") {
        return Err(ConnError::new(
            "refusing order endpoint; warm-up and keepalive must not POST /core/api/v2/order",
        ));
    }
    Ok(())
}

pub fn redact_header_value(name: &str, value: &str) -> String {
    if is_secret_header(name) {
        "[redacted]".into()
    } else {
        value.into()
    }
}

fn unix_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as i64)
        .unwrap_or(0)
}

fn install_ring() {
    let _ = rustls::crypto::ring::default_provider().install_default();
}

/// Roots for the TLS connector. Tests pass a single generated CA.
#[derive(Clone)]
pub enum Roots {
    Native,
    Custom(rustls::RootCertStore),
}

pub struct PoolConfig {
    pub base_url: String,
    pub warm_path: String,
    pub bearer: Option<String>,
    pub extra_headers: Vec<(String, String)>,
    /// `None` picks 2 on h2 and 8 on http/1.1 after ALPN.
    pub conns: Option<usize>,
    pub keepalive_ms: u64,
    pub roots: Roots,
    /// Extra connections warmed before the burst. Not in the rotation until a
    /// live slot is retired. `0` keeps the old pool size.
    pub spare_conns: usize,
    /// Per-connection stream budget. `0` uses the server's max (clamped).
    pub inflight_budget: usize,
    /// Skip a connection that has had in-flight work and no response for this
    /// many milliseconds. `0` disables the check.
    pub stall_ms: u64,
}

impl fmt::Debug for PoolConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("PoolConfig")
            .field("base_url", &self.base_url)
            .field("warm_path", &self.warm_path)
            .field("bearer", &self.bearer.as_ref().map(|_| "[redacted]"))
            .field(
                "extra_headers",
                &self
                    .extra_headers
                    .iter()
                    .map(|(k, v)| (k.as_str(), redact_header_value(k, v)))
                    .collect::<Vec<_>>(),
            )
            .field("conns", &self.conns)
            .field("keepalive_ms", &self.keepalive_ms)
            .field("spare_conns", &self.spare_conns)
            .field("inflight_budget", &self.inflight_budget)
            .field("stall_ms", &self.stall_ms)
            .finish()
    }
}

struct HeldPermit {
    _permit: OwnedSemaphorePermit,
    free: Arc<Notify>,
}

impl Drop for HeldPermit {
    fn drop(&mut self) {
        self.free.notify_waiters();
    }
}

struct H1Job {
    bytes: Bytes,
    wire: oneshot::Sender<Result<(), ConnError>>,
    done: oneshot::Sender<Result<RawResp, ConnError>>,
    _permit: HeldPermit,
}

struct OrderJob {
    shot: u64,
    parts: Arc<http::request::Parts>,
    body: Bytes,
    offset_ms: f64,
    notice: LockFreeSender<OrderNotice>,
    permit: OwnedSemaphorePermit,
    lane: Arc<LaneLink>,
    generation: u64,
}

struct LaneFace {
    tx: mpsc::Sender<OrderJob>,
    sem: Arc<Semaphore>,
    alive: watch::Receiver<bool>,
}

/// Shared with the scheduler's lane snapshot. A spare swaps the face
/// so the next handoff uses the new socket. `generation` bumps on that swap.
struct LaneLink {
    face: Mutex<LaneFace>,
    retired: AtomicBool,
    inflight: AtomicUsize,
    progress_ms: AtomicU64,
    generation: AtomicU64,
    stall_ms: u64,
}

struct InflightGuard {
    link: Arc<LaneLink>,
    generation: u64,
}

impl Drop for InflightGuard {
    fn drop(&mut self) {
        if self.link.generation.load(Ordering::Acquire) != self.generation {
            return;
        }
        let prev = self
            .link
            .inflight
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |n| n.checked_sub(1));
        if matches!(prev, Ok(n) if n > 1) {
            self.link.progress_ms.store(mono_ms(), Ordering::Release);
        }
    }
}

/// One connection's hand-off lane. The scheduler only clones the body and
/// `try_send`s. A full stream budget returns saturated and does not queue.
#[derive(Clone)]
pub struct OrderLane {
    id: usize,
    link: Arc<LaneLink>,
}

enum SlotKind {
    H1(mpsc::Sender<H1Job>),
    H2 {
        send: h2::client::SendRequest<Bytes>,
        ping: mpsc::Sender<()>,
    },
}

struct Slot {
    #[allow(dead_code)]
    id: usize,
    sem: Arc<Semaphore>,
    capacity: usize,
    alive_rx: watch::Receiver<bool>,
    kind: SlotKind,
    task: JoinHandle<()>,
    /// Reads `OrderJob`s and performs the socket write. Aborted on reconnect.
    lane_task: JoinHandle<()>,
    orders: mpsc::Sender<OrderJob>,
    link: Arc<LaneLink>,
    writes: Arc<AtomicU64>,
    write_notify: Arc<Notify>,
    /// `0` means no GOAWAY. Any other value is `reason + 1`.
    goaway: Arc<AtomicU32>,
    meter: Arc<SlotMeter>,
}

struct Inner {
    cfg: PoolConfig,
    host: String,
    port: u16,
    use_tls: bool,
    server_name: ServerName<'static>,
    tls_config: Option<Arc<ClientConfig>>,
    slots: Mutex<Vec<Slot>>,
    rr: AtomicUsize,
    events: Mutex<Vec<HsEvent>>,
    steady_mark: AtomicUsize,
    reconnects: Mutex<Vec<Reconnect>>,
    cold: Mutex<Vec<ColdSample>>,
    alpn: Mutex<String>,
    max_streams: AtomicUsize,
    ready: AtomicBool,
    keepalive_on: AtomicBool,
    free: Arc<Notify>,
    saturated: AtomicU64,
    warmup_status: Mutex<Vec<u16>>,
    reconnects_frozen: AtomicBool,
    retired: Mutex<Vec<bool>>,
    burst: Mutex<BurstGate>,
    reconnect_tasks: Mutex<Vec<JoinHandle<()>>>,
    scripted: bool,
    scripted_live: Mutex<Vec<bool>>,
    rotation: AtomicUsize,
    next_id: AtomicUsize,
    spare_ids: Mutex<Vec<usize>>,
    scripted_spares: AtomicUsize,
    scripted_gen: Mutex<Vec<u64>>,
    refill_left: AtomicUsize,
    promotions: AtomicUsize,
}

struct BurstGate {
    armed: bool,
    deadline_ms: i64,
    offset_ms: f64,
    cap: usize,
    attempts: usize,
    succeeded: usize,
    tried: Vec<bool>,
}

pub fn below_live_floor(live: usize, total: usize, min_live: Option<usize>) -> bool {
    if total == 0 {
        return false;
    }
    match min_live {
        Some(min) => live < min,
        None => total.saturating_sub(live) * 2 > total,
    }
}

fn server_now_for_gate(offset_ms: f64) -> i64 {
    crate::clock::server_now_ms(offset_ms)
}

fn idle_burst_gate() -> BurstGate {
    BurstGate {
        armed: false,
        deadline_ms: 0,
        offset_ms: 0.0,
        cap: BURST_RECONNECT_CAP,
        attempts: 0,
        succeeded: 0,
        tried: Vec::new(),
    }
}

pub struct ConnPool {
    inner: Arc<Inner>,
    bg: Mutex<Option<JoinHandle<()>>>,
}

impl Clone for ConnPool {
    fn clone(&self) -> Self {
        Self {
            inner: Arc::clone(&self.inner),
            bg: Mutex::new(None),
        }
    }
}

pub enum OrderNotice {
    Flushed {
        shot: u64,
        conn_id: usize,
        sent_ms: i64,
    },
    Finished {
        shot: u64,
        conn_id: usize,
        status: u16,
        body: Bytes,
        response_ms: i64,
    },
    Failed {
        shot: u64,
        conn_id: usize,
        message: String,
        goaway: Option<u32>,
        fault: TransportFault,
    },
}

#[derive(Clone)]
enum OrderKind {
    H1 {
        tx: mpsc::Sender<H1Job>,
        meter: Arc<SlotMeter>,
    },
    H2 {
        send: h2::client::SendRequest<Bytes>,
        writes: Arc<AtomicU64>,
        notify: Arc<Notify>,
        alive: watch::Receiver<bool>,
        goaway: Arc<AtomicU32>,
        meter: Arc<SlotMeter>,
    },
}

impl Drop for ConnPool {
    fn drop(&mut self) {
        if let Ok(mut bg) = self.bg.lock() {
            if let Some(task) = bg.take() {
                task.abort();
            }
        }
    }
}

impl ConnPool {
    pub async fn establish(cfg: PoolConfig) -> Result<Self, ConnError> {
        reject_order_path(&cfg.warm_path)?;
        if !cfg.warm_path.starts_with('/') {
            return Err(ConnError::new("warm_path must be an absolute path"));
        }
        install_ring();
        let uri: http::Uri = cfg
            .base_url
            .parse()
            .map_err(|e| ConnError::new(format!("base_url: {e}")))?;
        let scheme = uri.scheme_str().unwrap_or("https");
        let host = uri
            .host()
            .ok_or_else(|| ConnError::new("base_url missing host"))?
            .to_string();
        let use_tls = scheme == "https";
        let port = uri
            .port_u16()
            .unwrap_or(if use_tls { 443 } else { 80 });
        let server_name = ServerName::try_from(host.clone())
            .map_err(|_| ConnError::new("bad server name"))?
            .to_owned();
        let tls_config = if use_tls {
            Some(Arc::new(build_tls_config(&cfg.roots)?))
        } else {
            None
        };
        let inner = Arc::new(Inner {
            cfg,
            host,
            port,
            use_tls,
            server_name,
            tls_config,
            slots: Mutex::new(Vec::new()),
            rr: AtomicUsize::new(0),
            events: Mutex::new(Vec::new()),
            steady_mark: AtomicUsize::new(0),
            reconnects: Mutex::new(Vec::new()),
            cold: Mutex::new(Vec::new()),
            alpn: Mutex::new(String::new()),
            max_streams: AtomicUsize::new(0),
            ready: AtomicBool::new(false),
            keepalive_on: AtomicBool::new(true),
            free: Arc::new(Notify::new()),
            saturated: AtomicU64::new(0),
            warmup_status: Mutex::new(Vec::new()),
            reconnects_frozen: AtomicBool::new(false),
            retired: Mutex::new(Vec::new()),
            burst: Mutex::new(idle_burst_gate()),
            reconnect_tasks: Mutex::new(Vec::new()),
            scripted: false,
            scripted_live: Mutex::new(Vec::new()),
            rotation: AtomicUsize::new(0),
            next_id: AtomicUsize::new(0),
            spare_ids: Mutex::new(Vec::new()),
            scripted_spares: AtomicUsize::new(0),
            scripted_gen: Mutex::new(Vec::new()),
            refill_left: AtomicUsize::new(BURST_RECONNECT_CAP),
            promotions: AtomicUsize::new(0),
        });
        let first = connect_slot(&inner, 0).await?;
        let default_n = match &first.kind {
            SlotKind::H2 { .. } => 2,
            SlotKind::H1(_) => 8,
        };
        let n = inner.cfg.conns.unwrap_or(default_n).max(1);
        {
            let mut slots = inner.slots.lock().expect("slots");
            slots.push(first);
        }
        for id in 1..n {
            let slot = connect_slot(&inner, id).await?;
            inner.slots.lock().expect("slots").push(slot);
        }
        inner.rotation.store(n, Ordering::Release);
        inner.next_id.store(n, Ordering::Release);
        for _ in 0..inner.cfg.spare_conns {
            let id = inner.next_id.fetch_add(1, Ordering::AcqRel);
            let slot = connect_slot(&inner, id).await?;
            let mut slots = inner.slots.lock().expect("slots");
            let idx = slots.len();
            slots.push(slot);
            drop(slots);
            inner.spare_ids.lock().expect("spares").push(idx);
        }
        let pool = ConnPool {
            inner: inner.clone(),
            bg: Mutex::new(None),
        };
        pool.sync_retired();
        pool.warmup().await?;
        let mark = inner.events.lock().expect("events").len();
        inner.steady_mark.store(mark, Ordering::Release);
        inner.ready.store(true, Ordering::Release);
        let bg_inner = inner.clone();
        let task = tokio::spawn(async move { keepalive_loop(bg_inner).await });
        *pool.bg.lock().expect("bg") = Some(task);
        Ok(pool)
    }

    pub fn set_keepalive(&self, on: bool) {
        self.inner.keepalive_on.store(on, Ordering::Release);
    }

    pub fn slot_count(&self) -> usize {
        if self.inner.scripted {
            return self.inner.scripted_live.lock().expect("scripted").len();
        }
        let rotation = self.inner.rotation.load(Ordering::Acquire);
        if rotation == 0 {
            self.inner.slots.lock().expect("slots").len()
        } else {
            rotation
        }
    }

    pub fn conn_generation(&self, id: usize) -> u64 {
        if self.inner.scripted {
            return self
                .inner
                .scripted_gen
                .lock()
                .expect("gen")
                .get(id)
                .copied()
                .unwrap_or(0);
        }
        let slots = self.inner.slots.lock().expect("slots");
        slots
            .get(id)
            .map(|slot| slot.link.generation.load(Ordering::Acquire))
            .unwrap_or(0)
    }

    pub fn conn_generations(&self) -> Vec<u64> {
        (0..self.slot_count())
            .map(|id| self.conn_generation(id))
            .collect()
    }

    pub fn spare_ready(&self) -> usize {
        if self.inner.scripted {
            return self.inner.scripted_spares.load(Ordering::Acquire);
        }
        self.inner.spare_ids.lock().expect("spares").len()
    }

    pub fn spare_promotions(&self) -> usize {
        self.inner.promotions.load(Ordering::Acquire)
    }

    pub fn inflight_budget(&self) -> usize {
        self.inner.cfg.inflight_budget
    }

    pub fn stall_ms(&self) -> u64 {
        self.inner.cfg.stall_ms
    }

    pub fn lane_inflight(&self, id: usize) -> usize {
        if self.inner.scripted {
            return 0;
        }
        let slots = self.inner.slots.lock().expect("slots");
        slots
            .get(id)
            .map(|slot| slot.link.inflight.load(Ordering::Acquire))
            .unwrap_or(0)
    }

    pub fn alpn(&self) -> String {
        self.inner.alpn.lock().expect("alpn").clone()
    }

    pub fn max_concurrent_streams(&self) -> Option<usize> {
        let n = self.inner.max_streams.load(Ordering::Acquire);
        if self.alpn() == "h2" {
            Some(n)
        } else {
            None
        }
    }

    pub fn cold_samples(&self) -> Vec<ColdSample> {
        self.inner.cold.lock().expect("cold").clone()
    }

    pub fn reconnects(&self) -> Vec<Reconnect> {
        self.inner.reconnects.lock().expect("reconnects").clone()
    }

    /// Handshakes recorded after warm-up. Steady state should stay at zero.
    pub fn new_handshakes_after_warmup(&self) -> (u64, u64) {
        let events = self.inner.events.lock().expect("events");
        let mark = self.inner.steady_mark.load(Ordering::Acquire);
        let mut tcp = 0u64;
        let mut tls = 0u64;
        for ev in events.iter().skip(mark) {
            match ev.kind {
                HsKind::Tcp => tcp += 1,
                HsKind::Tls => tls += 1,
            }
        }
        (tcp, tls)
    }

    pub fn events(&self) -> Vec<HsEvent> {
        self.inner.events.lock().expect("events").clone()
    }

    /// Round-robin across connections that still have a free stream.
    ///
    /// Returns when this request has been flushed. The handle reads the response.
    /// If every connection is at `MAX_CONCURRENT_STREAMS` (or the http/1.1
    /// one-in-flight cap), returns [`ConnError::saturated`] immediately.
    /// It does not wait for a stream to free.
    pub async fn send(
        &self,
        req: hyper::Request<Full<Bytes>>,
    ) -> Result<JoinHandle<Result<RawResp, ConnError>>, ConnError> {
        let n = self.slot_count();
        if n == 0 {
            return Err(ConnError::new("no connections"));
        }
        let (parts, body) = req.into_parts();
        let bytes = body
            .collect()
            .await
            .map_err(|_| ConnError::new("request body"))?
            .to_bytes();
        let start = self.inner.rr.fetch_add(1, Ordering::Relaxed);
        let mut saw_live = false;
        for k in 0..n {
            let id = (start + k) % n;
            if !self.slot_in_rotation(id) {
                continue;
            }
            saw_live = true;
            if let Some(handle) = self
                .try_send_parts(id, parts.clone(), bytes.clone())
                .await?
            {
                return Ok(handle);
            }
        }
        if !saw_live {
            return Err(ConnError::new("no live connections"));
        }
        self.note_saturated();
        Err(ConnError::saturated())
    }

    pub fn saturated_count(&self) -> u64 {
        self.inner.saturated.load(Ordering::Acquire)
    }

    pub fn warmup_statuses(&self) -> Vec<u16> {
        self.inner.warmup_status.lock().expect("warmup").clone()
    }

    /// In-flight streams per connection. http/1.1 capacity is 1.
    pub fn in_flight(&self) -> Vec<usize> {
        let slots = self.inner.slots.lock().expect("slots");
        slots
            .iter()
            .map(|s| s.capacity.saturating_sub(s.sem.available_permits()))
            .collect()
    }

    fn note_saturated(&self) {
        self.inner.saturated.fetch_add(1, Ordering::Release);
    }

    /// Flush `req` on one slot. Does not wait for the response bytes.
    pub async fn send_on(
        &self,
        slot: usize,
        req: hyper::Request<Full<Bytes>>,
    ) -> Result<JoinHandle<Result<RawResp, ConnError>>, ConnError> {
        let (sem, free) = {
            let slots = self.inner.slots.lock().expect("slots");
            let slot = slots
                .get(slot)
                .ok_or_else(|| ConnError::new("slot out of range"))?;
            (slot.sem.clone(), self.inner.free.clone())
        };
        let Ok(permit) = sem.try_acquire_owned() else {
            self.note_saturated();
            return Err(ConnError::saturated());
        };
        match self
            .dispatch(slot, HeldPermit { _permit: permit, free }, req)
            .await
        {
            Err(e) if e.is_saturated() => {
                self.note_saturated();
                Err(e)
            }
            other => other,
        }
    }

    async fn try_send_parts(
        &self,
        slot: usize,
        parts: http::request::Parts,
        body: Bytes,
    ) -> Result<Option<JoinHandle<Result<RawResp, ConnError>>>, ConnError> {
        let mut builder = hyper::Request::builder()
            .method(parts.method)
            .uri(parts.uri)
            .version(parts.version);
        for (k, v) in parts.headers.iter() {
            builder = builder.header(k, v);
        }
        let req = builder
            .body(Full::new(body))
            .map_err(|e| ConnError::new(format!("rebuild request: {e}")))?;
        self.try_send_on(slot, req).await
    }

    async fn try_send_on(
        &self,
        slot: usize,
        req: hyper::Request<Full<Bytes>>,
    ) -> Result<Option<JoinHandle<Result<RawResp, ConnError>>>, ConnError> {
        let (sem, free) = {
            let slots = self.inner.slots.lock().expect("slots");
            let Some(slot) = slots.get(slot) else {
                return Ok(None);
            };
            (slot.sem.clone(), self.inner.free.clone())
        };
        let Ok(permit) = sem.try_acquire_owned() else {
            return Ok(None);
        };
        match self
            .dispatch(slot, HeldPermit { _permit: permit, free }, req)
            .await
        {
            Ok(handle) => Ok(Some(handle)),
            Err(e) if e.is_saturated() => Ok(None),
            Err(e) => Err(e),
        }
    }

    async fn dispatch(
        &self,
        slot_id: usize,
        permit: HeldPermit,
        req: hyper::Request<Full<Bytes>>,
    ) -> Result<JoinHandle<Result<RawResp, ConnError>>, ConnError> {
        let path = req.uri().path().to_string();
        reject_order_path(&path)?;
        let (parts, body) = req.into_parts();
        let bytes = body
            .collect()
            .await
            .map_err(|_| ConnError::new("request body"))?
            .to_bytes();
        let kind = {
            let slots = self.inner.slots.lock().expect("slots");
            let slot = slots
                .get(slot_id)
                .ok_or_else(|| ConnError::new("slot disappeared"))?;
            match &slot.kind {
                SlotKind::H1(tx) => DispatchKind::H1 { tx: tx.clone() },
                SlotKind::H2 { send, ping: _ } => DispatchKind::H2 {
                    send: send.clone(),
                    writes: slot.writes.clone(),
                    notify: slot.write_notify.clone(),
                    alive: slot.alive_rx.clone(),
                    goaway: slot.goaway.clone(),
                    meter: Arc::clone(&slot.meter),
                },
            }
        };
        match kind {
            DispatchKind::H1 { tx } => {
                dispatch_h1(&self.inner, tx, permit, parts, bytes).await
            }
            DispatchKind::H2 {
                send,
                writes,
                notify,
                alive,
                goaway,
                meter,
            } => {
                dispatch_h2(
                    send, writes, notify, alive, goaway, meter, permit, parts, bytes,
                )
                .await
            }
        }
    }

    pub fn freeze_reconnects(&self) {
        self.inner.reconnects_frozen.store(true, Ordering::Release);
    }

    pub fn retire_slot(&self, id: usize) {
        if self.inner.scripted {
            let mut live = self.inner.scripted_live.lock().expect("scripted");
            if let Some(flag) = live.get_mut(id) {
                *flag = false;
            }
            return;
        }
        {
            let slots = self.inner.slots.lock().expect("slots");
            if let Some(slot) = slots.get(id) {
                slot.link.retired.store(true, Ordering::Release);
            }
        }
        let mut retired = self.inner.retired.lock().expect("retired");
        if let Some(flag) = retired.get_mut(id) {
            *flag = true;
        }
    }

    /// Arm mid-burst reconnects. Each slot is attempted at most once, and only
    /// while `server_now_ms(offset_ms)` is still before `deadline_unix_ms`.
    pub fn arm_burst_reconnect(&self, deadline_unix_ms: i64, offset_ms: f64) {
        let n = self.slot_count();
        let mut gate = self.inner.burst.lock().expect("burst");
        *gate = BurstGate {
            armed: true,
            deadline_ms: deadline_unix_ms,
            offset_ms,
            cap: BURST_RECONNECT_CAP,
            attempts: 0,
            succeeded: 0,
            tried: vec![false; n],
        };
    }

    pub fn reconnect_attempts(&self) -> usize {
        self.inner.burst.lock().expect("burst").attempts
    }

    pub fn reconnects_ok(&self) -> usize {
        self.inner.burst.lock().expect("burst").succeeded
    }

    pub fn live_count(&self) -> usize {
        let (dead, total) = self.connection_liveness();
        total.saturating_sub(dead)
    }

    /// `None` keeps the majority rule (`dead * 2 > total`).
    pub fn too_few_live(&self, min_live: Option<usize>) -> bool {
        let (dead, total) = self.connection_liveness();
        let live = total.saturating_sub(dead);
        below_live_floor(live, total, min_live)
    }

    /// Caller has already marked `id` dead. Spawn one reconnect if the burst
    /// window is still open and the attempt cap has room.
    pub fn kick_burst_reconnect(&self, id: usize) {
        if !self.claim_reconnect(id) {
            return;
        }
        let pool = self.clone();
        let run = async move {
            if !pool.burst_window_open() {
                return;
            }
            if pool.inner.scripted {
                pool.mark_slot_live(id);
                pool.note_reconnect_ok();
                return;
            }
            if pool.reconnect_slot(id, "transport").await.is_ok() {
                pool.note_reconnect_ok();
            }
        };
        if let Ok(handle) = tokio::runtime::Handle::try_current() {
            let task = handle.spawn(run);
            self.inner
                .reconnect_tasks
                .lock()
                .expect("reconnect tasks")
                .push(task);
        }
    }

    pub async fn wait_reconnects(&self, budget: Duration) {
        let tasks = {
            let mut guard = self.inner.reconnect_tasks.lock().expect("reconnect tasks");
            std::mem::take(&mut *guard)
        };
        if tasks.is_empty() {
            return;
        }
        let _ = tokio::time::timeout(budget, async {
            for task in tasks {
                let _ = task.await;
            }
        })
        .await;
    }

    /// One fresh socket so a post-burst rank read still has a connection.
    pub async fn revive_one_for_rank(&self) -> Result<(), ConnError> {
        if self.live_count() > 0 {
            return Ok(());
        }
        if self.slot_count() == 0 {
            return Err(ConnError::new("no connections"));
        }
        self.reconnect_slot(0, "rank").await
    }

    fn claim_reconnect(&self, id: usize) -> bool {
        let mut gate = self.inner.burst.lock().expect("burst");
        if !gate.armed || server_now_for_gate(gate.offset_ms) >= gate.deadline_ms {
            return false;
        }
        if id >= gate.tried.len() || gate.attempts >= gate.cap || gate.tried[id] {
            return false;
        }
        gate.tried[id] = true;
        gate.attempts += 1;
        true
    }

    fn burst_window_open(&self) -> bool {
        let gate = self.inner.burst.lock().expect("burst");
        gate.armed && server_now_for_gate(gate.offset_ms) < gate.deadline_ms
    }

    fn note_reconnect_ok(&self) {
        self.inner.burst.lock().expect("burst").succeeded += 1;
    }

    fn mark_slot_live(&self, id: usize) {
        if self.inner.scripted {
            let mut live = self.inner.scripted_live.lock().expect("scripted");
            if let Some(flag) = live.get_mut(id) {
                *flag = true;
            }
            return;
        }
        {
            let slots = self.inner.slots.lock().expect("slots");
            if let Some(slot) = slots.get(id) {
                slot.link.retired.store(false, Ordering::Release);
            }
        }
        let mut retired = self.inner.retired.lock().expect("retired");
        if let Some(flag) = retired.get_mut(id) {
            *flag = false;
        }
    }

    /// Snapshot of the per-connection hand-off lanes. Taken once per burst
    /// so the scheduler does not lock the pool on every shot.
    pub fn order_lanes(&self) -> Vec<OrderLane> {
        let n = self.slot_count();
        let slots = self.inner.slots.lock().expect("slots");
        slots
            .iter()
            .take(n)
            .map(|slot| OrderLane {
                id: slot.id,
                link: Arc::clone(&slot.link),
            })
            .collect()
    }

    /// Reserve one stream slot and push the shot. Returns the connection id.
    /// Does not encode and does not write. A full budget is `saturated` and
    /// the shot is not left on the lane.
    pub fn handoff_order(
        &self,
        lanes: &[OrderLane],
        cursor: &AtomicUsize,
        shot: u64,
        parts: Arc<http::request::Parts>,
        body: Bytes,
        offset_ms: f64,
        tx: &LockFreeSender<OrderNotice>,
    ) -> Result<(usize, u64), ConnError> {
        let n = lanes.len();
        if n == 0 {
            return Err(ConnError::new("no connections"));
        }
        let start = cursor.fetch_add(1, Ordering::Relaxed);
        let mut saw_live = false;
        for k in 0..n {
            let lane = &lanes[(start + k) % n];
            match lane.try_push(shot, Arc::clone(&parts), body.clone(), offset_ms, tx) {
                Ok(gen) => return Ok((lane.id, gen)),
                Err(e) if e.is_saturated() => saw_live = true,
                Err(e) if e.to_string().contains("lane down") => {}
                Err(e) if e.to_string().contains("lane stalled") => saw_live = true,
                Err(e) => return Err(e),
            }
        }
        if !saw_live {
            return Err(ConnError::new("no live connections"));
        }
        self.note_saturated();
        Err(ConnError::saturated())
    }

    /// `(dead, total)`. Dead means retired or the connection task has exited.
    pub fn connection_liveness(&self) -> (usize, usize) {
        if self.inner.scripted {
            let live = self.inner.scripted_live.lock().expect("scripted");
            let total = live.len();
            let dead = live.iter().filter(|up| !**up).count();
            return (dead, total);
        }
        let slots = self.inner.slots.lock().expect("slots");
        let retired = self.inner.retired.lock().expect("retired");
        let rotation = self.inner.rotation.load(Ordering::Acquire);
        let total = if rotation == 0 { slots.len() } else { rotation };
        let mut dead = 0;
        for i in 0..total {
            let Some(slot) = slots.get(i) else {
                dead += 1;
                continue;
            };
            let is_retired = retired.get(i).copied().unwrap_or(false);
            let alive = *slot.alive_rx.borrow();
            if is_retired || !alive {
                dead += 1;
            }
        }
        (dead, total)
    }

    pub fn majority_dead(&self) -> bool {
        self.too_few_live(None)
    }

    /// First non-zero GOAWAY code remembered by a connection task.
    pub fn goaway_code(&self) -> Option<u32> {
        let slots = self.inner.slots.lock().expect("slots");
        slots.iter().find_map(|slot| remembered_goaway(&slot.goaway))
    }

    /// Reserve a stream and hand the write to the connection task.
    /// Returns the connection id. Does not wait for the flush or the response.
    /// Only `/core/api/v2/order` is accepted. Warmup and keepalive cannot call this.
    pub fn try_submit_order(
        &self,
        shot: u64,
        parts: http::request::Parts,
        body: Bytes,
        offset_ms: f64,
        tx: &LockFreeSender<OrderNotice>,
    ) -> Result<(usize, u64), ConnError> {
        self.submit_order(shot, parts, body, offset_ms, tx)
    }

    /// Push the shot onto a per-connection lane and return. The lane task
    /// encodes and writes. Same saturation rule as `try_submit_order`.
    pub fn try_submit_order_detached(
        &self,
        shot: u64,
        parts: http::request::Parts,
        body: Bytes,
        offset_ms: f64,
        tx: &LockFreeSender<OrderNotice>,
    ) -> Result<(usize, u64), ConnError> {
        let lanes = self.order_lanes();
        let cursor = AtomicUsize::new(self.inner.rr.load(Ordering::Relaxed));
        let result = self.handoff_order(&lanes, &cursor, shot, Arc::new(parts), body, offset_ms, tx);
        self.inner
            .rr
            .store(cursor.load(Ordering::Relaxed), Ordering::Relaxed);
        result
    }

    fn submit_order(
        &self,
        shot: u64,
        parts: http::request::Parts,
        body: Bytes,
        offset_ms: f64,
        tx: &LockFreeSender<OrderNotice>,
    ) -> Result<(usize, u64), ConnError> {
        let path = parts.uri.path().to_string();
        require_order_path(&path)?;
        let n = self.slot_count();
        if n == 0 {
            return Err(ConnError::new("no connections"));
        }
        self.sync_retired();
        let start = self.inner.rr.fetch_add(1, Ordering::Relaxed);
        let mut saw_live = false;
        for k in 0..n {
            let id = (start + k) % n;
            match self.try_spawn_order(id, shot, parts.clone(), body.clone(), offset_ms, tx)
            {
                Ok(Some(())) => return Ok((id, self.conn_generation(id))),
                Ok(None) => {
                    if self.slot_in_rotation(id) {
                        saw_live = true;
                    }
                }
                Err(e) if e.is_saturated() => {
                    saw_live = true;
                }
                Err(e) => return Err(e),
            }
        }
        if !saw_live {
            return Err(ConnError::new("no live connections"));
        }
        self.note_saturated();
        Err(ConnError::saturated())
    }

    fn sync_retired(&self) {
        let n = self.inner.slots.lock().expect("slots").len();
        let mut retired = self.inner.retired.lock().expect("retired");
        while retired.len() < n {
            retired.push(false);
        }
    }

    fn slot_in_rotation(&self, id: usize) -> bool {
        let slots = self.inner.slots.lock().expect("slots");
        let Some(slot) = slots.get(id) else {
            return false;
        };
        let retired = self.inner.retired.lock().expect("retired");
        let is_retired = retired.get(id).copied().unwrap_or(false);
        !is_retired && *slot.alive_rx.borrow()
    }

    fn try_spawn_order(
        &self,
        id: usize,
        shot: u64,
        parts: http::request::Parts,
        body: Bytes,
        offset_ms: f64,
        tx: &LockFreeSender<OrderNotice>,
    ) -> Result<Option<()>, ConnError> {
        if !self.slot_in_rotation(id) {
            return Ok(None);
        }
        let (sem, free, kind) = {
            let slots = self.inner.slots.lock().expect("slots");
            let Some(slot) = slots.get(id) else {
                return Ok(None);
            };
            let kind = match &slot.kind {
                SlotKind::H1(sender) => OrderKind::H1 {
                    tx: sender.clone(),
                    meter: Arc::clone(&slot.meter),
                },
                SlotKind::H2 { send, .. } => OrderKind::H2 {
                    send: send.clone(),
                    writes: slot.writes.clone(),
                    notify: slot.write_notify.clone(),
                    alive: slot.alive_rx.clone(),
                    goaway: slot.goaway.clone(),
                    meter: Arc::clone(&slot.meter),
                },
            };
            (slot.sem.clone(), self.inner.free.clone(), kind)
        };
        let Ok(permit) = sem.try_acquire_owned() else {
            return Ok(None);
        };
        let permit = HeldPermit {
            _permit: permit,
            free,
        };
        let notice = tx.clone();
        match kind {
            OrderKind::H1 { tx: sender, .. } => {
                let queued = detach_h1(id, shot, sender, permit, parts, body, offset_ms, notice);
                match queued {
                    Err(e) if e.to_string().contains("connection task is gone") => {
                        self.retire_slot(id);
                        Ok(None)
                    }
                    other => other,
                }
            }
            OrderKind::H2 {
                send,
                writes,
                notify,
                alive,
                goaway,
                meter,
            } => detach_h2(
                id, shot, send, writes, notify, alive, goaway, meter, permit, parts, body,
                offset_ms, notice,
            ),
        }
    }

    pub async fn health_check(&self) -> Result<RepairReport, ConnError> {
        if self.inner.reconnects_frozen.load(Ordering::Acquire) {
            return Ok(RepairReport { repaired: Vec::new() });
        }
        let n = self.inner.slots.lock().expect("slots").len();
        let mut repaired = Vec::new();
        for id in 0..n {
            if self.probe_slot(id).await.is_err() {
                self.reconnect_slot(id, "health probe failed").await?;
                repaired.push(id);
            }
        }
        Ok(RepairReport { repaired })
    }

    /// Reconnect dead slots until `server_now_ms(offset_ms)` passes
    /// `deadline_unix_ms`. Not used inside the fire window.
    pub async fn ensure_ready(
        &self,
        deadline_unix_ms: i64,
        offset_ms: f64,
    ) -> Result<RepairReport, ConnError> {
        let mut repaired = Vec::new();
        loop {
            let report = self.health_check().await?;
            repaired.extend(report.repaired.iter().copied());
            if report.repaired.is_empty() {
                return Ok(RepairReport { repaired });
            }
            if crate::clock::server_now_ms(offset_ms) >= deadline_unix_ms {
                return Err(ConnError::new(
                    "ensure_ready deadline hit before every connection was back",
                ));
            }
        }
    }

    async fn probe_slot(&self, id: usize) -> Result<(), ConnError> {
        let alive = {
            let slots = self.inner.slots.lock().expect("slots");
            let slot = slots.get(id).ok_or_else(|| ConnError::new("missing slot"))?;
            let alive = *slot.alive_rx.borrow();
            alive
        };
        if !alive {
            return Err(ConnError::new("slot task is dead"));
        }
        let req = self.warm_request()?;
        let handle = match self.send_on(id, req).await {
            Err(e) if e.is_saturated() => return Ok(()),
            other => other?,
        };
        let resp = handle
            .await
            .map_err(|_| ConnError::new("probe task join"))??;
        if !(200..500).contains(&resp.status) {
            return Err(ConnError::new(format!("probe status {}", resp.status)));
        }
        Ok(())
    }

    fn warm_request(&self) -> Result<hyper::Request<Full<Bytes>>, ConnError> {
        build_request(
            &self.inner.host,
            self.inner.port,
            self.inner.use_tls,
            "GET",
            &self.inner.cfg.warm_path,
            Bytes::new(),
            self.inner.cfg.bearer.as_deref(),
            &self.inner.cfg.extra_headers,
            false,
        )
    }

    async fn warmup(&self) -> Result<(), ConnError> {
        let n = self.inner.slots.lock().expect("slots").len();
        for id in 0..n {
            let t0 = Instant::now();
            let req = self.warm_request()?;
            let handle = self.send_on(id, req).await?;
            let resp = handle
                .await
                .map_err(|_| ConnError::new("warmup task join"))??;
            self.inner
                .warmup_status
                .lock()
                .expect("warmup")
                .push(resp.status);
            if !(200..500).contains(&resp.status) {
                return Err(ConnError::new(format!(
                    "warmup status {} on slot {id}",
                    resp.status
                )));
            }
            let first_request_ms = t0.elapsed().as_secs_f64() * 1000.0;
            if let Some(sample) = self.inner.cold.lock().expect("cold").iter_mut().find(|s| s.slot == id)
            {
                sample.first_request_ms = first_request_ms;
            }
        }
        self.refresh_max_streams();
        Ok(())
    }

    fn refresh_max_streams(&self) {
        let slots = self.inner.slots.lock().expect("slots");
        let Some(slot) = slots.first() else {
            return;
        };
        let SlotKind::H2 { send, .. } = &slot.kind else {
            return;
        };
        let n = send.current_max_send_streams();
        if n == 0 || n == usize::MAX {
            return;
        }
        let permits = stream_permits(n, self.inner.cfg.inflight_budget);
        self.inner.max_streams.store(n, Ordering::Release);
        drop(slots);
        let mut slots = self.inner.slots.lock().expect("slots");
        for slot in slots.iter_mut() {
            if !matches!(slot.kind, SlotKind::H2 { .. }) {
                continue;
            }
            if slot.capacity == permits {
                continue;
            }
            if slot.sem.available_permits() != slot.capacity {
                continue;
            }
            let sem = Arc::new(Semaphore::new(permits));
            slot.sem = Arc::clone(&sem);
            slot.capacity = permits;
            slot.link.face.lock().expect("lane").sem = sem;
        }
    }

    async fn reconnect_slot(&self, id: usize, cause: &str) -> Result<(), ConnError> {
        let fresh = connect_slot(&self.inner, id).await?;
        {
            let mut slots = self.inner.slots.lock().expect("slots");
            if let Some(old) = slots.get_mut(id) {
                let link = Arc::clone(&old.link);
                old.task.abort();
                old.lane_task.abort();
                {
                    let mut face = link.face.lock().expect("lane");
                    face.tx = fresh.orders.clone();
                    face.sem = Arc::clone(&fresh.sem);
                    face.alive = fresh.alive_rx.clone();
                }
                let mut installed = fresh;
                installed.link = link;
                *old = installed;
            }
            drop(slots);
        }
        {
            let mut reconnects = self.inner.reconnects.lock().expect("reconnects");
            reconnects.push(Reconnect {
                slot: id,
                cause: cause.into(),
                at_unix_ms: unix_ms(),
            });
            drop(reconnects);
        }
        let req = self.warm_request()?;
        let handle = self.send_on(id, req).await?;
        let resp = handle
            .await
            .map_err(|_| ConnError::new("reconnect warmup join"))??;
        if !(200..500).contains(&resp.status) {
            return Err(ConnError::new("reconnect warmup failed"));
        }
        self.refresh_max_streams();
        self.mark_slot_live(id);
        Ok(())
    }

    /// Swap a finished spare into `id`. The spare's handshake already completed.
    /// A refill, if the cap allows, opens a new spare and only then publishes it.
    pub fn promote_spare(&self, id: usize) -> bool {
        if self.inner.scripted {
            return self.promote_scripted(id);
        }
        let spare_idx = {
            let slots = self.inner.slots.lock().expect("slots");
            let mut spares = self.inner.spare_ids.lock().expect("spares");
            let pos = spares.iter().position(|&idx| {
                slots.get(idx).is_some_and(|slot| {
                    *slot.alive_rx.borrow() && !slot.link.retired.load(Ordering::Acquire)
                })
            });
            let Some(pos) = pos else {
                return false;
            };
            spares.remove(pos)
        };
        let rotation = self.inner.rotation.load(Ordering::Acquire);
        if id >= rotation {
            self.inner.spare_ids.lock().expect("spares").push(spare_idx);
            return false;
        }
        {
            let mut slots = self.inner.slots.lock().expect("slots");
            if spare_idx >= slots.len() || id >= slots.len() || spare_idx == id {
                return false;
            }
            install_spare(&mut slots, id, spare_idx);
        }
        {
            let mut retired = self.inner.retired.lock().expect("retired");
            if let Some(flag) = retired.get_mut(id) {
                *flag = false;
            }
            if let Some(flag) = retired.get_mut(spare_idx) {
                *flag = true;
            }
        }
        self.inner.promotions.fetch_add(1, Ordering::AcqRel);
        self.spawn_spare_refill();
        true
    }

    fn promote_scripted(&self, id: usize) -> bool {
        if self
            .inner
            .scripted_spares
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |n| n.checked_sub(1))
            .is_err()
        {
            return false;
        }
        self.mark_slot_live(id);
        if let Some(gen) = self.inner.scripted_gen.lock().expect("gen").get_mut(id) {
            *gen = gen.saturating_add(1);
        }
        self.inner.promotions.fetch_add(1, Ordering::AcqRel);
        if self
            .inner
            .refill_left
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |n| n.checked_sub(1))
            .is_ok()
        {
            self.inner
                .scripted_spares
                .fetch_add(1, Ordering::AcqRel);
        }
        true
    }

    fn spawn_spare_refill(&self) {
        if self.inner.scripted {
            return;
        }
        if self
            .inner
            .refill_left
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |n| n.checked_sub(1))
            .is_err()
        {
            return;
        }
        let inner = Arc::clone(&self.inner);
        let run = async move {
            refill_spare(inner).await;
        };
        if let Ok(handle) = tokio::runtime::Handle::try_current() {
            let task = handle.spawn(run);
            self.inner
                .reconnect_tasks
                .lock()
                .expect("reconnect tasks")
                .push(task);
        }
    }
}

fn install_spare(slots: &mut [Slot], rot: usize, spare: usize) {
    let (rotation, spare_slot) = split_two(slots, rot, spare);
    let link = Arc::clone(&rotation.link);
    {
        let spare_face = spare_slot.link.face.lock().expect("spare face");
        let mut face = link.face.lock().expect("rotation face");
        face.tx = spare_face.tx.clone();
        face.sem = Arc::clone(&spare_face.sem);
        face.alive = spare_face.alive.clone();
    }
    rotation.task.abort();
    rotation.lane_task.abort();
    swap_conn(rotation, spare_slot);
    spare_slot.task.abort();
    spare_slot.lane_task.abort();
    spare_slot.link.retired.store(true, Ordering::Release);
    link.retired.store(false, Ordering::Release);
    link.generation.fetch_add(1, Ordering::AcqRel);
    link.inflight.store(0, Ordering::Release);
    link.progress_ms.store(mono_ms(), Ordering::Release);
}

fn split_two(slots: &mut [Slot], a: usize, b: usize) -> (&mut Slot, &mut Slot) {
    if a < b {
        let (left, right) = slots.split_at_mut(b);
        (&mut left[a], &mut right[0])
    } else {
        let (left, right) = slots.split_at_mut(a);
        (&mut right[0], &mut left[b])
    }
}

fn swap_conn(a: &mut Slot, b: &mut Slot) {
    std::mem::swap(&mut a.sem, &mut b.sem);
    std::mem::swap(&mut a.capacity, &mut b.capacity);
    std::mem::swap(&mut a.alive_rx, &mut b.alive_rx);
    std::mem::swap(&mut a.kind, &mut b.kind);
    std::mem::swap(&mut a.task, &mut b.task);
    std::mem::swap(&mut a.lane_task, &mut b.lane_task);
    std::mem::swap(&mut a.orders, &mut b.orders);
    std::mem::swap(&mut a.writes, &mut b.writes);
    std::mem::swap(&mut a.write_notify, &mut b.write_notify);
    std::mem::swap(&mut a.goaway, &mut b.goaway);
    std::mem::swap(&mut a.meter, &mut b.meter);
}

async fn refill_spare(inner: Arc<Inner>) {
    let id = inner.next_id.fetch_add(1, Ordering::AcqRel);
    let slot = match connect_slot(&inner, id).await {
        Ok(slot) => slot,
        Err(_) => return,
    };
    let idx = {
        let mut slots = inner.slots.lock().expect("slots");
        let idx = slots.len();
        slots.push(slot);
        idx
    };
    inner.spare_ids.lock().expect("spares").push(idx);
    let mut retired = inner.retired.lock().expect("retired");
    while retired.len() <= idx {
        retired.push(false);
    }
}

#[cfg(test)]
impl ConnPool {
    /// Empty pool for in-process stop-logic tests. No sockets.
    pub(crate) fn inert_for_test() -> Self {
        let host = "inert.invalid".to_string();
        let server_name = ServerName::try_from(host.clone())
            .expect("server name")
            .to_owned();
        let inner = Arc::new(Inner {
            cfg: PoolConfig {
                base_url: "http://inert.invalid".into(),
                warm_path: "/health".into(),
                bearer: None,
                extra_headers: Vec::new(),
                conns: Some(0),
                keepalive_ms: 0,
                roots: Roots::Native,
                spare_conns: 0,
                inflight_budget: 0,
                stall_ms: 0,
            },
            host,
            port: 9,
            use_tls: false,
            server_name,
            tls_config: None,
            slots: Mutex::new(Vec::new()),
            rr: AtomicUsize::new(0),
            events: Mutex::new(Vec::new()),
            steady_mark: AtomicUsize::new(0),
            reconnects: Mutex::new(Vec::new()),
            cold: Mutex::new(Vec::new()),
            alpn: Mutex::new(String::new()),
            max_streams: AtomicUsize::new(0),
            ready: AtomicBool::new(false),
            keepalive_on: AtomicBool::new(false),
            free: Arc::new(Notify::new()),
            saturated: AtomicU64::new(0),
            warmup_status: Mutex::new(Vec::new()),
            reconnects_frozen: AtomicBool::new(true),
            retired: Mutex::new(Vec::new()),
            burst: Mutex::new(idle_burst_gate()),
            reconnect_tasks: Mutex::new(Vec::new()),
            scripted: false,
            scripted_live: Mutex::new(Vec::new()),
            rotation: AtomicUsize::new(0),
            next_id: AtomicUsize::new(0),
            spare_ids: Mutex::new(Vec::new()),
            scripted_spares: AtomicUsize::new(0),
            scripted_gen: Mutex::new(Vec::new()),
            refill_left: AtomicUsize::new(0),
            promotions: AtomicUsize::new(0),
        });
        Self {
            inner,
            bg: Mutex::new(None),
        }
    }

    /// Logical connections for the in-process death test. No sockets.
    pub(crate) fn scripted_for_test(n: usize) -> Self {
        let host = "inert.invalid".to_string();
        let server_name = ServerName::try_from(host.clone())
            .expect("server name")
            .to_owned();
        let inner = Arc::new(Inner {
            cfg: PoolConfig {
                base_url: "http://inert.invalid".into(),
                warm_path: "/health".into(),
                bearer: None,
                extra_headers: Vec::new(),
                conns: Some(n),
                keepalive_ms: 0,
                roots: Roots::Native,
                spare_conns: 0,
                inflight_budget: 0,
                stall_ms: 0,
            },
            host,
            port: 9,
            use_tls: false,
            server_name,
            tls_config: None,
            slots: Mutex::new(Vec::new()),
            rr: AtomicUsize::new(0),
            events: Mutex::new(Vec::new()),
            steady_mark: AtomicUsize::new(0),
            reconnects: Mutex::new(Vec::new()),
            cold: Mutex::new(Vec::new()),
            alpn: Mutex::new(String::new()),
            max_streams: AtomicUsize::new(0),
            ready: AtomicBool::new(false),
            keepalive_on: AtomicBool::new(false),
            free: Arc::new(Notify::new()),
            saturated: AtomicU64::new(0),
            warmup_status: Mutex::new(Vec::new()),
            reconnects_frozen: AtomicBool::new(true),
            retired: Mutex::new(Vec::new()),
            burst: Mutex::new(idle_burst_gate()),
            reconnect_tasks: Mutex::new(Vec::new()),
            scripted: true,
            scripted_live: Mutex::new(vec![true; n]),
            rotation: AtomicUsize::new(n),
            next_id: AtomicUsize::new(n),
            spare_ids: Mutex::new(Vec::new()),
            scripted_spares: AtomicUsize::new(0),
            scripted_gen: Mutex::new(vec![0; n]),
            refill_left: AtomicUsize::new(BURST_RECONNECT_CAP),
            promotions: AtomicUsize::new(0),
        });
        Self {
            inner,
            bg: Mutex::new(None),
        }
    }

    pub(crate) fn scripted_for_test_spares(n: usize, spares: usize) -> Self {
        let pool = Self::scripted_for_test(n);
        pool.inner
            .scripted_spares
            .store(spares, Ordering::Release);
        pool
    }
}

enum DispatchKind {
    H1 {
        tx: mpsc::Sender<H1Job>,
    },
    H2 {
        send: h2::client::SendRequest<Bytes>,
        writes: Arc<AtomicU64>,
        notify: Arc<Notify>,
        alive: watch::Receiver<bool>,
        goaway: Arc<AtomicU32>,
        meter: Arc<SlotMeter>,
    },
}

fn detach_h1(
    conn_id: usize,
    shot: u64,
    tx: mpsc::Sender<H1Job>,
    permit: HeldPermit,
    parts: http::request::Parts,
    body: Bytes,
    offset_ms: f64,
    notice: LockFreeSender<OrderNotice>,
) -> Result<Option<()>, ConnError> {
    let bytes = encode_h1(&parts, &body)?;
    let (wire_tx, wire_rx) = oneshot::channel();
    let (done_tx, done_rx) = oneshot::channel();
    let job = H1Job {
        bytes,
        wire: wire_tx,
        done: done_tx,
        _permit: permit,
    };
    match tx.try_send(job) {
        Ok(()) => {}
        Err(mpsc::error::TrySendError::Full(job)) => {
            drop(job);
            return Ok(None);
        }
        Err(mpsc::error::TrySendError::Closed(job)) => {
            drop(job);
            return Err(ConnError::new("http/1.1 connection task is gone"));
        }
    }
    tokio::spawn(async move {
        forward_order(conn_id, shot, offset_ms, notice, wire_rx, done_rx).await;
    });
    Ok(Some(()))
}

impl OrderLane {
    fn try_push(
        &self,
        shot: u64,
        parts: Arc<http::request::Parts>,
        body: Bytes,
        offset_ms: f64,
        notice: &LockFreeSender<OrderNotice>,
    ) -> Result<u64, ConnError> {
        if self.link.retired.load(Ordering::Acquire) {
            return Err(ConnError::new("lane down"));
        }
        if lane_is_stalled(&self.link) {
            return Err(ConnError::new("lane stalled"));
        }
        let face = self.link.face.lock().expect("lane");
        if !*face.alive.borrow() {
            return Err(ConnError::new("lane down"));
        }
        let Ok(permit) = Arc::clone(&face.sem).try_acquire_owned() else {
            return Err(ConnError::saturated());
        };
        let generation = self.link.generation.load(Ordering::Acquire);
        let job = OrderJob {
            shot,
            parts,
            body,
            offset_ms,
            notice: notice.clone(),
            permit,
            lane: Arc::clone(&self.link),
            generation,
        };
        match face.tx.try_send(job) {
            Ok(()) => {
                let prev = self.link.inflight.fetch_add(1, Ordering::AcqRel);
                if prev == 0 {
                    self.link.progress_ms.store(mono_ms(), Ordering::Release);
                }
                Ok(generation)
            }
            Err(mpsc::error::TrySendError::Full(job)) => {
                drop(job);
                Err(ConnError::saturated())
            }
            Err(mpsc::error::TrySendError::Closed(job)) => {
                drop(job);
                Err(ConnError::new("lane down"))
            }
        }
    }
}

fn lane_is_stalled(link: &LaneLink) -> bool {
    if link.stall_ms == 0 {
        return false;
    }
    if link.inflight.load(Ordering::Acquire) == 0 {
        return false;
    }
    let progress = link.progress_ms.load(Ordering::Acquire);
    mono_ms().saturating_sub(progress) >= link.stall_ms
}

/// Parks on `recv`. A scheduler `try_send` unparks this task even when the
/// worker is asleep under `--pump block`. This is not a poll loop.
async fn order_lane_worker(
    conn_id: usize,
    kind: OrderKind,
    mut rx: mpsc::Receiver<OrderJob>,
    free: Arc<Notify>,
) {
    while let Some(job) = rx.recv().await {
        let OrderJob {
            shot,
            parts,
            body,
            offset_ms,
            notice,
            permit,
            lane,
            generation,
        } = job;
        let parts = (*parts).clone();
        let permit = HeldPermit {
            _permit: permit,
            free: Arc::clone(&free),
        };
        let guard = InflightGuard { link: lane, generation };
        match kind.clone() {
            OrderKind::H1 { tx, meter } => {
                deliver_h1(
                    conn_id, shot, tx, meter, permit, parts, body, offset_ms, notice,
                )
                .await;
                drop(guard);
            }
            OrderKind::H2 {
                send,
                writes,
                notify,
                alive,
                goaway,
                meter,
            } => {
                let (wire_tx, wire_rx) = oneshot::channel();
                let (done_tx, done_rx) = oneshot::channel();
                tokio::spawn(async move {
                    let _permit = permit;
                    let _guard = guard;
                    let result = h2_roundtrip(
                        send, writes, notify, alive, goaway, meter, parts, body, wire_tx,
                    )
                    .await;
                    let _ = done_tx.send(result);
                });
                tokio::spawn(async move {
                    forward_order(conn_id, shot, offset_ms, notice, wire_rx, done_rx).await;
                });
            }
        }
    }
}

async fn deliver_h1(
    conn_id: usize,
    shot: u64,
    tx: mpsc::Sender<H1Job>,
    meter: Arc<SlotMeter>,
    permit: HeldPermit,
    parts: http::request::Parts,
    body: Bytes,
    offset_ms: f64,
    notice: LockFreeSender<OrderNotice>,
) {
    let bytes = match encode_h1(&parts, &body) {
        Ok(bytes) => bytes,
        Err(err) => {
            let err = err.stamped(&meter);
            let _ = notice.send(failed_notice(shot, conn_id, err));
            return;
        }
    };
    let (wire_tx, wire_rx) = oneshot::channel();
    let (done_tx, done_rx) = oneshot::channel();
    let gone = ConnError::new("http/1.1 connection task is gone").stamped(&meter);
    let queued = H1Job {
        bytes,
        wire: wire_tx,
        done: done_tx,
        _permit: permit,
    };
    if tx.send(queued).await.is_err() {
        let _ = notice.send(failed_notice(shot, conn_id, gone));
        return;
    }
    forward_order(conn_id, shot, offset_ms, notice, wire_rx, done_rx).await;
}

fn failed_notice(shot: u64, conn_id: usize, err: ConnError) -> OrderNotice {
    OrderNotice::Failed {
        shot,
        conn_id,
        goaway: err.goaway(),
        message: err.to_string(),
        fault: err.fault().clone(),
    }
}

fn detach_h2(
    conn_id: usize,
    shot: u64,
    send: h2::client::SendRequest<Bytes>,
    writes: Arc<AtomicU64>,
    notify: Arc<Notify>,
    alive: watch::Receiver<bool>,
    goaway: Arc<AtomicU32>,
    meter: Arc<SlotMeter>,
    permit: HeldPermit,
    parts: http::request::Parts,
    body: Bytes,
    offset_ms: f64,
    notice: LockFreeSender<OrderNotice>,
) -> Result<Option<()>, ConnError> {
    let (wire_tx, wire_rx) = oneshot::channel();
    let (done_tx, done_rx) = oneshot::channel();
    tokio::spawn(async move {
        let _permit = permit;
        let result =
            h2_roundtrip(send, writes, notify, alive, goaway, meter, parts, body, wire_tx).await;
        let _ = done_tx.send(result);
    });
    tokio::spawn(async move {
        forward_order(conn_id, shot, offset_ms, notice, wire_rx, done_rx).await;
    });
    Ok(Some(()))
}

async fn forward_order(
    conn_id: usize,
    shot: u64,
    offset_ms: f64,
    notice: LockFreeSender<OrderNotice>,
    wire_rx: oneshot::Receiver<Result<(), ConnError>>,
    done_rx: oneshot::Receiver<Result<RawResp, ConnError>>,
) {
    let flushed = match wire_rx.await {
        Ok(Ok(())) => true,
        Ok(Err(e)) => {
            let _ = notice.send(failed_notice(shot, conn_id, e));
            return;
        }
        Err(_) => false,
    };
    if flushed {
        let _ = notice.send(OrderNotice::Flushed {
            shot,
            conn_id,
            sent_ms: crate::clock::server_now_ms(offset_ms),
        });
    }
    match done_rx.await {
        Ok(Ok(resp)) => {
            let _ = notice.send(OrderNotice::Finished {
                shot,
                conn_id,
                status: resp.status,
                body: resp.body,
                response_ms: crate::clock::server_now_ms(offset_ms),
            });
        }
        Ok(Err(e)) => {
            let _ = notice.send(failed_notice(shot, conn_id, e));
        }
        Err(_) => {
            let _ = notice.send(failed_notice(
                shot,
                conn_id,
                ConnError::new("order task dropped"),
            ));
        }
    }
}

async fn dispatch_h1(
    _inner: &Inner,
    tx: mpsc::Sender<H1Job>,
    permit: HeldPermit,
    parts: http::request::Parts,
    body: Bytes,
) -> Result<JoinHandle<Result<RawResp, ConnError>>, ConnError> {
    let bytes = encode_h1(&parts, &body)?;
    let (wire_tx, wire_rx) = oneshot::channel();
    let (done_tx, done_rx) = oneshot::channel();
    let job = H1Job {
        bytes,
        wire: wire_tx,
        done: done_tx,
        _permit: permit,
    };
    match tx.try_send(job) {
        Ok(()) => {}
        Err(mpsc::error::TrySendError::Full(job)) => {
            drop(job);
            return Err(ConnError::saturated());
        }
        Err(mpsc::error::TrySendError::Closed(job)) => {
            drop(job);
            return Err(ConnError::new("http/1.1 connection task is gone"));
        }
    }
    match wire_rx.await {
        Ok(Ok(())) => {}
        Ok(Err(e)) => return Err(e),
        Err(_) => return Err(ConnError::new("http/1.1 connection closed before flush")),
    }
    Ok(tokio::spawn(async move {
        done_rx
            .await
            .unwrap_or_else(|_| Err(ConnError::new("http/1.1 response task dropped")))
    }))
}

async fn dispatch_h2(
    send: h2::client::SendRequest<Bytes>,
    writes: Arc<AtomicU64>,
    notify: Arc<Notify>,
    alive: watch::Receiver<bool>,
    goaway: Arc<AtomicU32>,
    meter: Arc<SlotMeter>,
    permit: HeldPermit,
    parts: http::request::Parts,
    body: Bytes,
) -> Result<JoinHandle<Result<RawResp, ConnError>>, ConnError> {
    let (wire_tx, wire_rx) = oneshot::channel();
    let handle = tokio::spawn(async move {
        let _permit = permit;
        let result =
            h2_roundtrip(send, writes, notify, alive, goaway, meter, parts, body, wire_tx).await;
        result
    });
    match wire_rx.await {
        Ok(Ok(())) => Ok(handle),
        Ok(Err(e)) => Err(e),
        Err(_) => match handle.await {
            Ok(Err(e)) => Err(e),
            _ => Err(ConnError::new("h2 task ended before the request was written")),
        },
    }
}

async fn prepare_h2_send(
    mut send: h2::client::SendRequest<Bytes>,
) -> Result<h2::client::SendRequest<Bytes>, ConnError> {
    if send.current_max_send_streams() < usize::MAX {
        let open = std::future::poll_fn(|cx| match send.poll_ready(cx) {
            Poll::Ready(Ok(())) => Poll::Ready(Ok(true)),
            Poll::Ready(Err(e)) => Poll::Ready(Err(e)),
            Poll::Pending => Poll::Ready(Ok(false)),
        })
        .await
        .map_err(|e| ConnError::h2("h2 ready", e))?;
        if !open {
            return Err(ConnError::saturated());
        }
        return Ok(send);
    }
    send.ready()
        .await
        .map_err(|e| ConnError::h2("h2 ready", e))
}

async fn h2_roundtrip(
    send: h2::client::SendRequest<Bytes>,
    writes: Arc<AtomicU64>,
    notify: Arc<Notify>,
    alive: watch::Receiver<bool>,
    goaway: Arc<AtomicU32>,
    meter: Arc<SlotMeter>,
    parts: http::request::Parts,
    body: Bytes,
    wire_tx: oneshot::Sender<Result<(), ConnError>>,
) -> Result<RawResp, ConnError> {
    let end = body.is_empty();
    let mut parts = parts;
    parts.version = http::Version::HTTP_2;
    let req = http::Request::from_parts(parts, ());
    let mut send = prepare_h2_send(send).await.map_err(|err| err.stamped(&meter))?;
    let before = writes.load(Ordering::Acquire);
    let (resp_fut, mut stream) = match send.send_request(req, end) {
        Ok(pair) => pair,
        Err(err) => return Err(goaway_or_h2(&goaway, "h2 send", err, &meter).await),
    };
    if !end {
        if let Err(err) = stream.send_data(body, true) {
            return Err(goaway_or_h2(&goaway, "h2 body", err, &meter).await);
        }
    }
    let flushed = wait_for_write(&writes, &notify, before, &alive, &goaway, &meter).await;
    let _ = wire_tx.send(flushed.clone());
    flushed?;
    let resp = match resp_fut.await {
        Ok(resp) => resp,
        Err(err) => return Err(goaway_or_h2(&goaway, "h2 response", err, &meter).await),
    };
    let status = resp.status().as_u16();
    let headers = header_pairs(resp.headers());
    let mut body_buf = Vec::new();
    let mut recv = resp.into_body();
    while let Some(chunk) = recv.data().await {
        let chunk = match chunk {
            Ok(chunk) => chunk,
            Err(err) => return Err(goaway_or_h2(&goaway, "h2 data", err, &meter).await),
        };
        let n = chunk.len();
        body_buf.extend_from_slice(&chunk);
        let _ = recv.flow_control().release_capacity(n);
    }
    Ok(RawResp {
        status,
        headers,
        body: Bytes::from(body_buf),
        connection_close: false,
    })
}

async fn goaway_or_h2(
    slot: &AtomicU32,
    prefix: &str,
    err: h2::Error,
    meter: &SlotMeter,
) -> ConnError {
    let mut fault = classify_h2(&err, Some(meter.age_ms()), Some(meter.inflight()));
    fault.detail = format!("{prefix}: {err}");
    let mut goaway = goaway_error_code(&err);
    if goaway.is_none() {
        tokio::task::yield_now().await;
        if let Some(code) = remembered_goaway(slot) {
            goaway = Some(code);
            fault.remembered_goaway = Some(code);
        }
    }
    ConnError {
        message: fault.detail.clone(),
        saturated: false,
        goaway,
        fault: Box::new(fault),
    }
}

fn remembered_goaway(slot: &AtomicU32) -> Option<u32> {
    let raw = slot.load(Ordering::Acquire);
    if raw == 0 {
        None
    } else {
        let code = raw - 1;
        if code == 0 {
            None
        } else {
            Some(code)
        }
    }
}

fn remember_goaway(slot: &AtomicU32, err: &h2::Error) {
    let code = if let Some(code) = goaway_error_code(err) {
        code
    } else if err.is_go_away() {
        match err.reason() {
            Some(reason) => u32::from(reason),
            None => return,
        }
    } else {
        return;
    };
    if code != 0 {
        slot.store(code + 1, Ordering::Release);
    }
}

async fn wait_for_write(
    writes: &AtomicU64,
    notify: &Notify,
    before: u64,
    alive: &watch::Receiver<bool>,
    goaway: &AtomicU32,
    meter: &SlotMeter,
) -> Result<(), ConnError> {
    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        if writes.load(Ordering::Acquire) > before {
            return Ok(());
        }
        if !*alive.borrow() {
            if let Some(code) = remembered_goaway(goaway) {
                return Err(ConnError::with_goaway(
                    format!("connection error received: goaway {code}"),
                    code,
                )
                .stamped(meter));
            }
            return Err(ConnError::new(
                "connection closed before the request hit the socket",
            )
            .stamped(meter));
        }
        if Instant::now() >= deadline {
            return Err(ConnError::new("timed out waiting for the socket write").stamped(meter));
        }
        let notified = notify.notified();
        tokio::pin!(notified);
        if writes.load(Ordering::Acquire) > before {
            return Ok(());
        }
        notified.as_mut().enable();
        if writes.load(Ordering::Acquire) > before {
            return Ok(());
        }
        tokio::select! {
            _ = notified => {}
            _ = tokio::time::sleep(Duration::from_millis(1)) => {}
        }
    }
}

fn header_pairs(headers: &http::HeaderMap) -> Vec<(String, String)> {
    headers
        .iter()
        .map(|(k, v)| {
            (
                k.as_str().to_string(),
                String::from_utf8_lossy(v.as_bytes()).into_owned(),
            )
        })
        .collect()
}

fn build_tls_config(roots: &Roots) -> Result<ClientConfig, ConnError> {
    install_ring();
    let root_store = match roots {
        Roots::Native => {
            let mut store = rustls::RootCertStore::empty();
            let loaded = rustls_native_certs::load_native_certs();
            for cert in loaded.certs {
                let _ = store.add(cert);
            }
            if store.is_empty() {
                return Err(ConnError::new("no native root certificates"));
            }
            store
        }
        Roots::Custom(store) => store.clone(),
    };
    let mut config = ClientConfig::builder()
        .with_root_certificates(root_store)
        .with_no_client_auth();
    config.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
    Ok(config)
}

fn note_handshake(inner: &Inner, kind: HsKind, slot: usize) {
    inner.events.lock().expect("events").push(HsEvent {
        kind,
        slot,
        at_unix_ms: unix_ms(),
    });
}

async fn connect_slot(inner: &Arc<Inner>, id: usize) -> Result<Slot, ConnError> {
    let addr = resolve(&inner.host, inner.port).await?;
    let tcp_t0 = Instant::now();
    let std_stream = std::net::TcpStream::connect(addr)
        .map_err(|e| ConnError::new(format!("tcp connect: {e}")))?;
    let tcp_connect_ms = tcp_t0.elapsed().as_secs_f64() * 1000.0;
    tune_tcp(&std_stream)?;
    std_stream
        .set_nonblocking(true)
        .map_err(|e| ConnError::new(format!("nonblocking: {e}")))?;
    let tcp = TcpStream::from_std(std_stream)
        .map_err(|e| ConnError::new(format!("tokio tcp: {e}")))?;
    note_handshake(inner, HsKind::Tcp, id);
    let writes = Arc::new(AtomicU64::new(0));
    let write_notify = Arc::new(Notify::new());
    let goaway = Arc::new(AtomicU32::new(0));
    let (alive_tx, alive_rx) = watch::channel(true);
    let (kind, task, tls_handshake_ms, sem_permits, alpn) = if inner.use_tls {
        let tls_t0 = Instant::now();
        let connector = tokio_rustls::TlsConnector::from(
            inner
                .tls_config
                .clone()
                .ok_or_else(|| ConnError::new("missing tls config"))?,
        );
        let tls = connector
            .connect(inner.server_name.clone(), tcp)
            .await
            .map_err(|e| ConnError::new(format!("tls handshake: {e}")))?;
        let tls_ms = tls_t0.elapsed().as_secs_f64() * 1000.0;
        note_handshake(inner, HsKind::Tls, id);
        let alpn = tls
            .get_ref()
            .1
            .alpn_protocol()
            .map(|p| String::from_utf8_lossy(p).into_owned())
            .unwrap_or_else(|| "http/1.1".into());
        let metered = Metered {
            inner: tls,
            writes: writes.clone(),
            notify: write_notify.clone(),
        };
        if alpn == "h2" {
            let (kind, task, raw_streams, permits) =
                spawn_h2(metered, alive_tx, goaway.clone()).await?;
            if inner.max_streams.load(Ordering::Acquire) == 0 {
                inner.max_streams.store(raw_streams, Ordering::Release);
            }
            (kind, task, tls_ms, permits, alpn)
        } else {
            let (kind, task) = spawn_h1(metered, alive_tx);
            (kind, task, tls_ms, 1, alpn)
        }
    } else {
        let metered = Metered {
            inner: tcp,
            writes: writes.clone(),
            notify: write_notify.clone(),
        };
        let (kind, task) = spawn_h1(metered, alive_tx);
        (kind, task, 0.0, 1, "http/1.1".into())
    };
    if id == 0 {
        *inner.alpn.lock().expect("alpn") = alpn.clone();
    }
    inner.cold.lock().expect("cold").push(ColdSample {
        slot: id,
        tcp_connect_ms,
        tls_handshake_ms,
        first_request_ms: 0.0,
    });
    let permits = stream_permits(sem_permits.max(1), inner.cfg.inflight_budget);
    let sem = Arc::new(Semaphore::new(permits));
    let (orders_tx, orders_rx) = mpsc::channel(256);
    let link = Arc::new(LaneLink {
        face: Mutex::new(LaneFace {
            tx: orders_tx.clone(),
            sem: Arc::clone(&sem),
            alive: alive_rx.clone(),
        }),
        retired: AtomicBool::new(false),
        inflight: AtomicUsize::new(0),
        progress_ms: AtomicU64::new(mono_ms()),
        generation: AtomicU64::new(0),
        stall_ms: inner.cfg.stall_ms,
    });
    let meter = Arc::new(SlotMeter {
        opened_unix_ms: unix_ms(),
        sem: Arc::clone(&sem),
        capacity: permits,
    });
    let worker_kind = match &kind {
        SlotKind::H1(tx) => OrderKind::H1 {
            tx: tx.clone(),
            meter: Arc::clone(&meter),
        },
        SlotKind::H2 { send, .. } => OrderKind::H2 {
            send: send.clone(),
            writes: writes.clone(),
            notify: write_notify.clone(),
            alive: alive_rx.clone(),
            goaway: goaway.clone(),
            meter: Arc::clone(&meter),
        },
    };
    let lane_task = tokio::spawn(order_lane_worker(
        id,
        worker_kind,
        orders_rx,
        Arc::clone(&inner.free),
    ));
    Ok(Slot {
        id,
        sem,
        capacity: permits,
        alive_rx,
        kind,
        task,
        lane_task,
        orders: orders_tx,
        link,
        writes,
        write_notify,
        goaway,
        meter,
    })
}

async fn spawn_h2<T>(
    io: T,
    alive: watch::Sender<bool>,
    goaway: Arc<AtomicU32>,
) -> Result<(SlotKind, JoinHandle<()>, usize, usize), ConnError>
where
    T: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (send, mut connection) = h2::client::handshake(io)
        .await
        .map_err(|e| ConnError::new(format!("h2 handshake: {e}")))?;
    let raw_streams = connection.max_concurrent_send_streams();
    let pong = connection.ping_pong();
    let (ping_tx, ping_rx) = mpsc::channel::<()>(8);
    let task = tokio::spawn(async move {
        drive_h2(connection, pong, ping_rx, goaway).await;
        let _ = alive.send(false);
    });
    let permits = raw_streams.clamp(1, 256);
    Ok((
        SlotKind::H2 {
            send,
            ping: ping_tx,
        },
        task,
        raw_streams,
        permits,
    ))
}

async fn drive_h2<T>(
    connection: h2::client::Connection<T, Bytes>,
    mut pong: Option<h2::PingPong>,
    mut ping_rx: mpsc::Receiver<()>,
    goaway: Arc<AtomicU32>,
) where
    T: AsyncRead + AsyncWrite + Unpin,
{
    let mut connection = connection;
    loop {
        tokio::select! {
            result = &mut connection => {
                if let Err(err) = result {
                    remember_goaway(&goaway, &err);
                }
                break;
            }
            msg = ping_rx.recv() => {
                if msg.is_none() {
                    break;
                }
                if let Some(pp) = pong.as_mut() {
                    let fut = pp.ping(h2::Ping::opaque());
                    tokio::pin!(fut);
                    tokio::select! {
                        _ = &mut fut => {}
                        result = &mut connection => {
                            if let Err(err) = result {
                                remember_goaway(&goaway, &err);
                            }
                            break;
                        }
                    }
                }
            }
        }
    }
}

fn spawn_h1<T>(io: T, alive: watch::Sender<bool>) -> (SlotKind, JoinHandle<()>)
where
    T: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (tx, rx) = mpsc::channel(1);
    let task = tokio::spawn(async move {
        h1_loop(io, rx, alive).await;
    });
    (SlotKind::H1(tx), task)
}

async fn h1_loop<T>(mut io: T, mut rx: mpsc::Receiver<H1Job>, alive: watch::Sender<bool>)
where
    T: AsyncRead + AsyncWrite + Unpin,
{
    while let Some(job) = rx.recv().await {
        let _permit = job._permit;
        if let Err(e) = io.write_all(&job.bytes).await {
            let err = ConnError::new(format!("write: {e}"));
            let _ = job.wire.send(Err(err.clone()));
            let _ = job.done.send(Err(err));
            let _ = alive.send(false);
            break;
        }
        if let Err(e) = io.flush().await {
            let err = ConnError::new(format!("flush: {e}"));
            let _ = job.wire.send(Err(err.clone()));
            let _ = job.done.send(Err(err));
            let _ = alive.send(false);
            break;
        }
        let _ = job.wire.send(Ok(()));
        match read_h1_response(&mut io).await {
            Ok(resp) => {
                let close = resp.connection_close;
                let _ = job.done.send(Ok(resp));
                if close {
                    let _ = alive.send(false);
                    break;
                }
            }
            Err(e) => {
                let _ = job.done.send(Err(e));
                let _ = alive.send(false);
                break;
            }
        }
    }
}

#[derive(Clone)]
struct H1Prefix(Bytes);

/// Headers and the request line are built once. Each shot clones this `Bytes`
/// handle and appends `content-length` plus the body.
pub fn seal_order_parts(mut parts: http::request::Parts) -> http::request::Parts {
    let prefix = build_h1_prefix(&parts);
    parts.extensions.insert(H1Prefix(prefix));
    parts.headers.remove(http::header::CONNECTION);
    parts.headers.remove(http::header::TRANSFER_ENCODING);
    parts.headers.remove(http::header::HOST);
    parts
}

fn build_h1_prefix(parts: &http::request::Parts) -> Bytes {
    let path = parts
        .uri
        .path_and_query()
        .map(|p| p.as_str())
        .unwrap_or("/");
    let mut out = Vec::with_capacity(256);
    out.extend_from_slice(parts.method.as_str().as_bytes());
    out.extend_from_slice(b" ");
    out.extend_from_slice(path.as_bytes());
    out.extend_from_slice(b" HTTP/1.1\r\n");
    let mut saw_host = false;
    let mut saw_conn = false;
    for (k, v) in parts.headers.iter() {
        if k.as_str().eq_ignore_ascii_case("content-length") {
            continue;
        }
        if k.as_str().eq_ignore_ascii_case("host") {
            saw_host = true;
        }
        if k.as_str().eq_ignore_ascii_case("connection") {
            saw_conn = true;
        }
        out.extend_from_slice(k.as_str().as_bytes());
        out.extend_from_slice(b": ");
        out.extend_from_slice(v.as_bytes());
        out.extend_from_slice(b"\r\n");
    }
    if !saw_host {
        let host = parts
            .uri
            .authority()
            .map(|a| a.as_str())
            .unwrap_or("localhost");
        out.extend_from_slice(b"host: ");
        out.extend_from_slice(host.as_bytes());
        out.extend_from_slice(b"\r\n");
    }
    if !saw_conn {
        out.extend_from_slice(b"connection: keep-alive\r\n");
    }
    Bytes::from(out)
}

fn finish_h1(prefix: &Bytes, body: &Bytes) -> Bytes {
    let len = body.len().to_string();
    let mut out = Vec::with_capacity(prefix.len() + 24 + len.len() + body.len());
    out.extend_from_slice(prefix);
    out.extend_from_slice(b"content-length: ");
    out.extend_from_slice(len.as_bytes());
    out.extend_from_slice(b"\r\n\r\n");
    out.extend_from_slice(body);
    Bytes::from(out)
}

fn encode_h1(parts: &http::request::Parts, body: &Bytes) -> Result<Bytes, ConnError> {
    let prefix = if let Some(H1Prefix(prefix)) = parts.extensions.get() {
        prefix.clone()
    } else {
        build_h1_prefix(parts)
    };
    Ok(finish_h1(&prefix, body))
}

async fn read_h1_response<T: AsyncRead + Unpin>(io: &mut T) -> Result<RawResp, ConnError> {
    let mut buf = Vec::with_capacity(1024);
    let mut tmp = [0u8; 8192];
    loop {
        if buf.len() > 65_536 {
            return Err(ConnError::new("response headers too large"));
        }
        let n = io
            .read(&mut tmp)
            .await
            .map_err(|e| ConnError::new(format!("read: {e}")))?;
        if n == 0 {
            return Err(ConnError::new("eof before response headers"));
        }
        buf.extend_from_slice(&tmp[..n]);
        let mut headers = [httparse::EMPTY_HEADER; 64];
        let mut parsed = httparse::Response::new(&mut headers);
        let status = match parsed
            .parse(&buf)
            .map_err(|e| ConnError::new(format!("httparse: {e}")))?
        {
            httparse::Status::Partial => continue,
            httparse::Status::Complete(n) => n,
        };
        let code = parsed.code.unwrap_or(0);
        let mut owned = Vec::new();
        let mut content_length = None;
        let mut chunked = false;
        let mut connection_close = false;
        for h in parsed.headers.iter() {
            let name = h.name.to_ascii_lowercase();
            let value = String::from_utf8_lossy(h.value).into_owned();
            if name == "content-length" {
                content_length = value.trim().parse().ok();
            } else if name == "transfer-encoding" && value.to_ascii_lowercase().contains("chunked")
            {
                chunked = true;
            } else if name == "connection" && value.to_ascii_lowercase().contains("close") {
                connection_close = true;
            }
            owned.push((name, value));
        }
        let rest = buf.split_off(status);
        let body = if chunked {
            read_chunked(io, rest).await?
        } else if let Some(len) = content_length {
            read_content_length(io, rest, len).await?
        } else if connection_close || code == 204 || code == 304 {
            if connection_close {
                read_until_eof(io, rest).await?
            } else {
                Bytes::from(rest)
            }
        } else {
            Bytes::from(rest)
        };
        return Ok(RawResp {
            status: code,
            headers: owned,
            body,
            connection_close,
        });
    }
}

async fn read_content_length<T: AsyncRead + Unpin>(
    io: &mut T,
    mut have: Vec<u8>,
    len: usize,
) -> Result<Bytes, ConnError> {
    while have.len() < len {
        let mut tmp = [0u8; 8192];
        let n = io
            .read(&mut tmp)
            .await
            .map_err(|e| ConnError::new(format!("body read: {e}")))?;
        if n == 0 {
            return Err(ConnError::new("eof during body"));
        }
        have.extend_from_slice(&tmp[..n]);
    }
    if have.len() > len {
        return Err(ConnError::new("response spilled past content-length"));
    }
    Ok(Bytes::from(have))
}

async fn read_until_eof<T: AsyncRead + Unpin>(
    io: &mut T,
    mut have: Vec<u8>,
) -> Result<Bytes, ConnError> {
    let mut tmp = [0u8; 8192];
    loop {
        let n = io
            .read(&mut tmp)
            .await
            .map_err(|e| ConnError::new(format!("body read: {e}")))?;
        if n == 0 {
            break;
        }
        have.extend_from_slice(&tmp[..n]);
    }
    Ok(Bytes::from(have))
}

async fn read_chunked<T: AsyncRead + Unpin>(
    io: &mut T,
    mut have: Vec<u8>,
) -> Result<Bytes, ConnError> {
    let mut out = Vec::new();
    loop {
        let line = read_line(io, &mut have).await?;
        let size_txt = line.split(';').next().unwrap_or("").trim();
        let size = usize::from_str_radix(size_txt, 16)
            .map_err(|_| ConnError::new("bad chunk size"))?;
        if size == 0 {
            loop {
                let trailer = read_line(io, &mut have).await?;
                if trailer.is_empty() {
                    break;
                }
            }
            break;
        }
        while have.len() < size + 2 {
            let mut tmp = [0u8; 8192];
            let n = io
                .read(&mut tmp)
                .await
                .map_err(|e| ConnError::new(format!("chunk read: {e}")))?;
            if n == 0 {
                return Err(ConnError::new("eof in chunk"));
            }
            have.extend_from_slice(&tmp[..n]);
        }
        out.extend_from_slice(&have[..size]);
        have.drain(..size + 2);
    }
    Ok(Bytes::from(out))
}

async fn read_line<T: AsyncRead + Unpin>(
    io: &mut T,
    have: &mut Vec<u8>,
) -> Result<String, ConnError> {
    loop {
        if let Some(i) = have.windows(2).position(|w| w == b"\r\n") {
            let line = String::from_utf8_lossy(&have[..i]).into_owned();
            have.drain(..i + 2);
            return Ok(line);
        }
        let mut tmp = [0u8; 1024];
        let n = io
            .read(&mut tmp)
            .await
            .map_err(|e| ConnError::new(format!("line read: {e}")))?;
        if n == 0 {
            return Err(ConnError::new("eof in chunk line"));
        }
        have.extend_from_slice(&tmp[..n]);
    }
}

fn build_request(
    host: &str,
    port: u16,
    tls: bool,
    method: &str,
    path: &str,
    body: Bytes,
    bearer: Option<&str>,
    extra: &[(String, String)],
    allow_order: bool,
) -> Result<hyper::Request<Full<Bytes>>, ConnError> {
    let bare = path.split('?').next().unwrap_or(path);
    if allow_order {
        require_order_path(bare)?;
    } else {
        reject_order_path(bare)?;
    }
    let scheme = if tls { "https" } else { "http" };
    let authority = if (tls && port == 443) || (!tls && port == 80) {
        host.to_string()
    } else {
        format!("{host}:{port}")
    };
    let uri = format!("{scheme}://{authority}{path}");
    let mut builder = hyper::Request::builder().method(method).uri(uri);
    builder = builder.header("host", &authority);
    builder = builder.header("accept", "application/json, text/plain, */*");
    if let Some(token) = bearer {
        builder = builder.header("authorization", format!("Bearer {token}"));
    }
    for (k, v) in extra {
        builder = builder.header(k.as_str(), v.as_str());
    }
    if !body.is_empty() {
        builder = builder.header("content-type", "application/json");
    }
    builder
        .body(Full::new(body))
        .map_err(|e| ConnError::new(format!("request build: {e}")))
}

pub fn request_builder(
    base_url: &str,
    method: &str,
    path: &str,
    body: Bytes,
    bearer: Option<&str>,
    extra: &[(String, String)],
) -> Result<hyper::Request<Full<Bytes>>, ConnError> {
    let uri: http::Uri = base_url
        .parse()
        .map_err(|e| ConnError::new(format!("base_url: {e}")))?;
    let host = uri
        .host()
        .ok_or_else(|| ConnError::new("base_url missing host"))?;
    let tls = uri.scheme_str() != Some("http");
    let port = uri.port_u16().unwrap_or(if tls { 443 } else { 80 });
    build_request(host, port, tls, method, path, body, bearer, extra, false)
}

pub fn order_request_builder(
    base_url: &str,
    method: &str,
    path: &str,
    body: Bytes,
    bearer: Option<&str>,
    extra: &[(String, String)],
) -> Result<hyper::Request<Full<Bytes>>, ConnError> {
    let uri: http::Uri = base_url
        .parse()
        .map_err(|e| ConnError::new(format!("base_url: {e}")))?;
    let host = uri
        .host()
        .ok_or_else(|| ConnError::new("base_url missing host"))?;
    let tls = uri.scheme_str() != Some("http");
    let port = uri.port_u16().unwrap_or(if tls { 443 } else { 80 });
    build_request(host, port, tls, method, path, body, bearer, extra, true)
}

async fn resolve(host: &str, port: u16) -> Result<SocketAddr, ConnError> {
    let mut iter = tokio::net::lookup_host((host, port))
        .await
        .map_err(|e| ConnError::new(format!("dns: {e}")))?;
    iter.next()
        .ok_or_else(|| ConnError::new("dns returned no addresses"))
}

fn tune_tcp(stream: &std::net::TcpStream) -> Result<(), ConnError> {
    stream
        .set_nodelay(true)
        .map_err(|e| ConnError::new(format!("TCP_NODELAY: {e}")))?;
    let sock = socket2::SockRef::from(stream);
    sock.set_keepalive(true)
        .map_err(|e| ConnError::new(format!("SO_KEEPALIVE: {e}")))?;
    // On, but longer than the 300s idle ladder. HTTP PING/GET is the keepalive
    // that matters; a 30s TCP probe would hide the proxy idle timeout.
    let ka = socket2::TcpKeepalive::new().with_time(Duration::from_secs(600));
    sock.set_tcp_keepalive(&ka)
        .map_err(|e| ConnError::new(format!("TCP_KEEPIDLE: {e}")))?;
    Ok(())
}

struct Metered<T> {
    inner: T,
    writes: Arc<AtomicU64>,
    notify: Arc<Notify>,
}

impl<T: AsyncRead + Unpin> AsyncRead for Metered<T> {
    fn poll_read(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        std::pin::Pin::new(&mut self.inner).poll_read(cx, buf)
    }
}

impl<T: AsyncWrite + Unpin> AsyncWrite for Metered<T> {
    fn poll_write(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        match std::pin::Pin::new(&mut self.inner).poll_write(cx, buf) {
            Poll::Ready(Ok(n)) if n > 0 => {
                self.writes.fetch_add(n as u64, Ordering::Release);
                self.notify.notify_waiters();
                Poll::Ready(Ok(n))
            }
            other => other,
        }
    }

    fn poll_flush(mut self: std::pin::Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        std::pin::Pin::new(&mut self.inner).poll_flush(cx)
    }

    fn poll_shutdown(
        mut self: std::pin::Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<io::Result<()>> {
        std::pin::Pin::new(&mut self.inner).poll_shutdown(cx)
    }
}

async fn keepalive_loop(inner: Arc<Inner>) {
    let ms = inner.cfg.keepalive_ms.max(1);
    let mut ticker = tokio::time::interval(Duration::from_millis(ms));
    ticker.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    ticker.tick().await;
    loop {
        ticker.tick().await;
        if !inner.ready.load(Ordering::Acquire) || !inner.keepalive_on.load(Ordering::Acquire) {
            continue;
        }
        let n = inner.slots.lock().expect("slots").len();
        for id in 0..n {
            let ping = {
                let slots = inner.slots.lock().expect("slots");
                let Some(slot) = slots.get(id) else {
                    continue;
                };
                let alive = *slot.alive_rx.borrow();
                if !alive {
                    continue;
                }
                match &slot.kind {
                    SlotKind::H2 { ping, .. } => Some(ping.clone()),
                    SlotKind::H1(_) => None,
                }
            };
            if let Some(ping) = ping {
                let _ = ping.try_send(());
                continue;
            }
            let idle = {
                let slots = inner.slots.lock().expect("slots");
                slots
                    .get(id)
                    .map(|s| s.sem.available_permits() > 0)
                    .unwrap_or(false)
            };
            if !idle {
                continue;
            }
            let pool = ConnPool {
                inner: inner.clone(),
                bg: Mutex::new(None),
            };
            let Ok(req) = pool.warm_request() else {
                continue;
            };
            if let Ok(handle) = pool.send_on(id, req).await {
                tokio::spawn(async move {
                    let _ = handle.await;
                });
            }
        }
    }
}

pub fn substitute_client_ms(path: &str) -> String {
    let now = unix_ms();
    path.replace("{client_ms}", &now.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn burst_reconnect_is_server_time_gated_and_once_per_slot() {
        let pool = ConnPool::scripted_for_test(4);
        let now = crate::clock::server_now_ms(0.0);
        pool.arm_burst_reconnect(now - 1, 0.0);
        pool.retire_slot(0);
        pool.kick_burst_reconnect(0);
        pool.wait_reconnects(Duration::from_millis(200)).await;
        assert_eq!(pool.reconnect_attempts(), 0);
        assert_eq!(pool.live_count(), 3);

        pool.arm_burst_reconnect(now + 60_000, 0.0);
        for id in 0..4 {
            pool.retire_slot(id);
            pool.kick_burst_reconnect(id);
            pool.kick_burst_reconnect(id);
        }
        pool.wait_reconnects(Duration::from_millis(500)).await;
        assert_eq!(pool.reconnect_attempts(), 4);
        assert_eq!(pool.reconnects_ok(), 4);
        assert_eq!(pool.live_count(), 4);
    }

    #[test]
    fn write_timeout_is_local_and_counts_the_held_stream() {
        let sem = Arc::new(tokio::sync::Semaphore::new(4));
        let meter = SlotMeter {
            opened_unix_ms: unix_ms(),
            sem: Arc::clone(&sem),
            capacity: 4,
        };
        let permit = sem.try_acquire_owned().expect("permit");
        let err = ConnError::new("timed out waiting for the socket write").stamped(&meter);
        assert_eq!(err.fault().kind, "timeout");
        assert_eq!(err.fault().initiator, "local");
        assert_eq!(err.fault().inflight, Some(1));
        assert!(err.fault().conn_age_ms.is_some());
        assert!(err.fault().last_stream_id.is_none());
        assert!(err.goaway().is_none());
        drop(permit);
        let idle = meter.stamp(TransportFault::bare("later"));
        assert_eq!(idle.inflight, Some(0));
        let reset = std::io::Error::new(std::io::ErrorKind::ConnectionReset, "reset by peer");
        assert_eq!(io_kind(Some(&reset)), "tcp_rst");
        let tls = std::io::Error::new(std::io::ErrorKind::UnexpectedEof, "tls close_notify");
        assert_eq!(io_kind(Some(&tls)), "tls_close");
        assert_eq!(h2_reason_name(11), "ENHANCE_YOUR_CALM");
    }

    #[test]
    fn client_ms_placeholder_is_replaced_and_other_paths_stay() {
        let stamped = substitute_client_ms("/x?t={client_ms}");
        let n: i64 = stamped
            .strip_prefix("/x?t=")
            .and_then(|s| s.parse().ok())
            .expect("unix ms");
        assert!((unix_ms() - n).abs() < 2_000);
        assert_eq!(substitute_client_ms("/health"), "/health");
    }

    #[test]
    fn order_path_is_refused() {
        assert!(reject_order_path("/core/api/v2/order").is_err());
        assert!(reject_order_path("/core/api/v2/order?x=1").is_err());
        assert!(reject_order_path("/core/api/v2/order/extra").is_err());
        assert!(reject_order_path("/health").is_ok());
    }

    #[test]
    fn warm_builders_refuse_the_order_path_and_only_the_order_builder_accepts_it() {
        let base = "http://127.0.0.1:9";
        let body = Bytes::from_static(b"{}");
        let refused = [
            "/core/api/v2/order",
            "/core/api/v2/order?x=1",
            "/core/api/v2/order/extra",
        ];
        for path in refused {
            let err = request_builder(base, "GET", path, Bytes::new(), Some("secret-token"), &[])
                .expect_err(path);
            assert!(
                err.to_string().contains("refusing order endpoint"),
                "{path}: {err}"
            );
            assert!(!err.to_string().contains("secret-token"));
        }
        let warm = request_builder(base, "GET", "/health", Bytes::new(), None, &[])
            .expect("non-order warm path");
        assert_eq!(warm.uri().path(), "/health");
        let order = order_request_builder(base, "POST", "/core/api/v2/order", body.clone(), None, &[])
            .expect("order builder");
        assert_eq!(order.uri().path(), "/core/api/v2/order");
        let order_q = order_request_builder(
            base,
            "POST",
            "/core/api/v2/order?x=1",
            body,
            None,
            &[],
        )
        .expect("order path ignores the query");
        assert_eq!(order_q.uri().path(), "/core/api/v2/order");
        let err = order_request_builder(base, "POST", "/health", Bytes::new(), None, &[])
            .expect_err("order builder is not a warm path");
        assert!(err.to_string().contains("submit_order only sends"));
    }

    #[tokio::test]
    async fn establish_refuses_an_order_warm_path_before_any_connect() {
        let refused = ConnPool::establish(PoolConfig {
            base_url: "http://127.0.0.1:9".into(),
            warm_path: "/core/api/v2/order".into(),
            bearer: Some("secret-token".into()),
            extra_headers: Vec::new(),
            conns: Some(1),
            keepalive_ms: 60_000,
            roots: Roots::Native,
            spare_conns: 0,
            inflight_budget: 0,
            stall_ms: 0,
        })
        .await;
        let Err(err) = refused else {
            panic!("warmup must not target the order path");
        };
        let text = err.to_string();
        assert!(text.contains("refusing order endpoint"), "{text}");
        assert!(!text.contains("secret-token"));
        let relative = ConnPool::establish(PoolConfig {
            base_url: "http://127.0.0.1:9".into(),
            warm_path: "health".into(),
            bearer: None,
            extra_headers: Vec::new(),
            conns: Some(1),
            keepalive_ms: 60_000,
            roots: Roots::Native,
            spare_conns: 0,
            inflight_budget: 0,
            stall_ms: 0,
        })
        .await;
        let Err(err) = relative else {
            panic!("relative warm path");
        };
        assert!(err.to_string().contains("absolute path"));
    }

    #[test]
    fn authorization_header_is_redacted() {
        assert_eq!(
            redact_header_value("Authorization", "Bearer secret-token"),
            "[redacted]"
        );
        assert_eq!(redact_header_value("Accept", "application/json"), "application/json");
    }

    #[test]
    fn pool_config_debug_hides_bearer() {
        let cfg = PoolConfig {
            base_url: "http://127.0.0.1".into(),
            warm_path: "/health".into(),
            bearer: Some("secret-token".into()),
            extra_headers: vec![("Cookie".into(), "sid=abc".into())],
            conns: Some(1),
            keepalive_ms: 10_000,
            roots: Roots::Native,
            spare_conns: 0,
            inflight_budget: 0,
            stall_ms: 0,
        };
        let text = format!("{cfg:?}");
        assert!(!text.contains("secret-token"));
        assert!(!text.contains("sid=abc"));
        assert!(text.contains("[redacted]"));
        let resp = RawResp {
            status: 401,
            headers: vec![
                ("Authorization".into(), "Bearer secret-token".into()),
                ("Set-Cookie".into(), "sid=abc".into()),
                ("content-type".into(), "application/json".into()),
            ],
            body: Bytes::from_static(b"{}"),
            connection_close: false,
        };
        let text = format!("{resp:?}");
        assert!(!text.contains("secret-token"));
        assert!(!text.contains("sid=abc"));
        assert!(text.contains("[redacted]"));
        assert!(text.contains("application/json"));
    }

    /// `reconnect_slot` must drop the `slots` guard before the warmup await.
    /// Clippy's await_holding_lock lint follows the binding's block, not a
    /// `drop` that stays in the same block as a later `.await`.
    #[test]
    fn reconnect_slot_drops_slots_before_await() {
        let src = include_str!("conn.rs");
        let body = fn_body(src, "async fn reconnect_slot").expect("reconnect_slot");
        let lock_at = body.find("slots.lock").expect("slots lock");
        let after_lock = &body[lock_at..];
        let await_at = after_lock.find(".await").expect("await after the swap");
        let guarded = &after_lock[..await_at];
        let drop_at = guarded.find("drop(slots)").expect("explicit drop");
        assert!(
            guarded[drop_at..].contains('}'),
            "slots guard block must end before the warmup await"
        );
        let held = order_path_holds_std_mutex_across_await(src);
        assert!(
            held.is_none(),
            "still holding a std Mutex across await in {}",
            held.unwrap_or("")
        );
    }

    #[test]
    fn send_on_and_reconnect_slot_do_not_hold_a_std_mutex_across_await() {
        let src = include_str!("conn.rs");
        for name in [
            "async fn send_on(",
            "async fn try_send_on(",
            "async fn reconnect_slot(",
        ] {
            let body = fn_body(src, name).unwrap_or_else(|| panic!("missing {name}"));
            assert!(
                !holds_guard_across_await(body),
                "{name} still holds a std Mutex across .await"
            );
        }
    }

    #[test]
    fn sealed_order_reuses_one_prefix_and_stays_under_baseline() {
        use crate::buy::{prepare_lab_buy, BuyFields, PreparedShots};
        use std::time::Instant;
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
        let req = order_request_builder(
            "http://127.0.0.1:9",
            "POST",
            "/core/api/v2/order",
            Bytes::new(),
            Some("tok"),
            &prepared.headers,
        )
        .unwrap();
        let parts = seal_order_parts(req.into_parts().0);
        assert!(parts.headers.get(http::header::HOST).is_none());
        assert_eq!(parts.uri.path(), "/core/api/v2/order");
        let ptr = parts.extensions.get::<H1Prefix>().unwrap().0.as_ptr();
        let cloned = parts.clone();
        assert_eq!(ptr, cloned.extensions.get::<H1Prefix>().unwrap().0.as_ptr());
        let shots = PreparedShots::build(&prepared, 1_758_600_000_000, 1_758_600_002_000).unwrap();
        let body = shots.body_for_unix_ms(1_758_600_000_000);
        let frame = encode_h1(&cloned, &body).unwrap();
        let text = String::from_utf8_lossy(&frame);
        assert!(text.starts_with("POST /core/api/v2/order HTTP/1.1\r\n"));
        assert_eq!(text.matches("content-length:").count(), 1);
        assert!(text.contains("host:"));
        let n = 2048u128;
        let started = Instant::now();
        for _ in 0..n {
            let body = shots.body_for_unix_ms(1_758_600_000_000);
            std::hint::black_box(encode_h1(&parts, &body).unwrap());
        }
        let current = started.elapsed().as_nanos() / n;
        let started = Instant::now();
        for _ in 0..n {
            let body = shots.body_for_unix_ms(1_758_600_000_000);
            let prefix = build_h1_prefix(&parts);
            std::hint::black_box(finish_h1(&prefix, &body));
        }
        let rebuild = started.elapsed().as_nanos() / n;
        const BASELINE_NS: u128 = 50_000;
        eprintln!("PREP_NS current={current} rebuild={rebuild} baseline={BASELINE_NS}");
        assert!(current < BASELINE_NS, "current {current}ns");
        assert!(current <= rebuild, "current {current} rebuild {rebuild}");
    }

fn fn_body<'a>(src: &'a str, name: &str) -> Option<&'a str> {
    let at = src.find(name)?;
    let rest = &src[at..];
    let brace = rest.find('{')?;
    let mut depth = 0i32;
    for (i, c) in rest[brace..].char_indices() {
        match c {
            '{' => depth += 1,
            '}' => {
                depth -= 1;
                if depth == 0 {
                    return Some(&rest[..=brace + i]);
                }
            }
            _ => {}
        }
    }
    None
}

fn order_path_holds_std_mutex_across_await(src: &str) -> Option<&'static str> {
    const FNS: &[&str] = &[
        "fn try_submit_order(",
        "fn submit_order(",
        "fn try_spawn_order(",
        "async fn dispatch(",
        "async fn dispatch_h1(",
        "async fn dispatch_h2(",
        "async fn send_on(",
        "async fn try_send_on(",
        "fn detach_h1(",
        "async fn order_lane_worker(",
        "async fn deliver_h1(",
        "fn detach_h2(",
        "async fn h2_roundtrip(",
        "async fn forward_order(",
        "async fn reconnect_slot(",
        "async fn refill_spare(",
    ];
    FNS.iter().copied().find(|name| {
        fn_body(src, name).is_some_and(holds_guard_across_await)
    })
}

struct OpenGuard {
    name: String,
    depth: i32,
}

fn holds_guard_across_await(fn_src: &str) -> bool {
    let mut depth = 0i32;
    let mut guards: Vec<OpenGuard> = Vec::new();
    let bytes = fn_src.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'{' => {
                depth += 1;
                i += 1;
            }
            b'}' => {
                guards.retain(|g| g.depth < depth);
                depth -= 1;
                i += 1;
            }
            b'.' if fn_src[i..].starts_with(".await") => {
                if !guards.is_empty() {
                    return true;
                }
                i += ".await".len();
            }
            _ => {
                if let Some(name) = let_lock_at(fn_src, i) {
                    guards.push(OpenGuard { name, depth });
                }
                if let Some(name) = drop_call_at(fn_src, i) {
                    if let Some(pos) = guards.iter().rposition(|g| g.name == name) {
                        guards.remove(pos);
                    }
                }
                i += 1;
            }
        }
    }
    false
}

fn let_lock_at(src: &str, i: usize) -> Option<String> {
    let rest = src.get(i..)?;
    let rest = rest
        .strip_prefix("let mut ")
        .or_else(|| rest.strip_prefix("let "))?;
    let name = rest
        .split(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
        .next()?;
    if name.is_empty() {
        return None;
    }
    let init_end = rest.find(['{', ';']).unwrap_or(rest.len());
    if rest[..init_end].contains(".lock(") {
        Some(name.to_string())
    } else {
        None
    }
}

fn drop_call_at(src: &str, i: usize) -> Option<String> {
    let rest = src.get(i..)?.strip_prefix("drop(")?;
    let name = rest
        .split(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
        .next()?;
    if name.is_empty() { None } else { Some(name.to_string()) }
}
}

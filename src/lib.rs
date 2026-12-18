//! PRE_OPEN fire clock, warm HTTP/2 pool, and the barrage.
//!
//! The default `fire` command is the warm-pool barrage in this crate.
//! `--legacy-fire` keeps the curl W1/W2/W3 walk. `FIRE_EARLY_MS` stays 0.

pub mod account;
pub mod accounts;
pub mod adapt;
pub mod barrage;
pub mod conn;
pub mod warm_probe;
pub mod auth;
pub mod bcc_offset;
pub mod burst;
pub mod buy;
pub mod clock;
pub mod curl_ffi;
pub mod fire;
pub mod impersonate;
pub mod legs;
pub mod login;
pub mod oms;
pub mod policy;
pub mod probe;
pub mod sense;
pub mod transport;

pub use clock::{
    apply_sanitize_offset, clock_realtime_ns, engine_build, fire_deadline_ns, forced_offset_from_env,
    infra_clock_from_samples, log_offset_decision,
    min_delay_sample, monotonic_ns, ms_past_tehran_hms, observe_gate_window_ms,
    parse_chronyc_tracking_csv, print_chrony_status, probe_metrics_valid, rank_uncertainty_ms,
    refresh_chrony_clock, resolve_forced_offset, robust_offset_from_samples, sample_median,
    sample_network_rtt_ms, sample_std_dev, server_now_ms, server_now_ns, server_to_local_ms,
    should_abort_live_for_past_gate,
    format_tehran_millis, should_skip_resync_rtt, offset_needs_reprobe, tehran_hms_to_server_ms,
    w1_wait_target_ms,
    wait_until_server_ms, wait_until_server_ms_with, wall_time_ns, ChronyStatus, ClockSample,
    CurlTiming, ForcedFrom, ForcedOffset, InfraClockReport, OffsetDecision, OffsetSource,
    WaitConfig, CHRONY_NOTE, CLOCK_SANITY_MAX_MS, FIRE_EARLY_MS, LIVE_PAST_GATE_ABORT_MS,
    MIN_INTERVAL_MS, OFFSET_ENV_VAR, ONE_WAY_JITTER_MAX_MS, RANK_PER_MS, RANK_UNCERTAINTY_PER_MS,
    RESYNC_SKIP_RTT_MS, SEQUENTIAL_RESYNC_THRESHOLDS_S, SPIN_REMAINING_MS, W1_OFFSET_MS,
    W2_OFFSET_MS, W3_OFFSET_MS, WAIT_RESYNC_BUDGET_MS, WINDOW_OFFSETS_MS,
};

pub use burst::{
    compute_first_shot_windows, should_continue_burst, walk_first_shot_windows, BurstFireReply,
    BurstWalkResult, BurstWindow,
};
pub use buy::{
    order_create_datetime, prepare_lab_buy, prepare_lab_buy_from_session, prepared_body_bytes,
    BuyFields, PreparedBuy, ORDER_PATH,
};
pub use account::{
    fetch_account_snapshot, fetch_buying_power_rials, print_snapshot, AccountSnapshot, BuyingPower,
    Holding, OrderLine, MARKET_WATCH_PATH, MONEY_PATH, PERFORMANCE_PATH,
};
pub use auth::{AuthToken, SessionCache, DEFAULT_ORIGIN, DEFAULT_REFERER};
pub use bcc_offset::{
    kernel_ack_one_way_ms, kernel_rtt_ms, offset_from_kernel_rtts, parse_bpf_jsonl, probe_offset,
    probe_with_curl, BccOffset, BpfEvent, ACK_MAX_SIZE, BCC_NOTE, BODY_MIN_SIZE,
};
pub use fire::{
    compute_accept_latency_ms, extract_server_create_datetime, fetch_order_details,
    fire_prepared_buy, health_url, keep_oms_conn_until, keep_oms_from_until, keepalive_slice_ms, new_fire_session_id,
    parse_oms_create_datetime_ms, ping_oms_health, pre_queue_followup, prime_prepared_buy,
    decide_probe_offset, qty_from_buying_power, report_w1_sit, sit_shot_from_submit,
    sit_shot_from_walk,
    validate_cadence_ahead_ms, validate_cadence_interval_ms, validate_pre_queue_ms,
    walk_preopen_cadence, walk_prepared_buy, CadenceWalkResult, FireParams, MeasureNowOpts,
    OrderAcceptSnapshot, PreQueueFollowup, SitShot, W1ReportMeta, WarmPing, CADENCE_AHEAD_MS,
    CADENCE_INTERVAL_MS, CONN_KEEPALIVE_EVERY_MS, CONN_KEEPALIVE_STOP_MS, CONN_WARM_AHEAD_MS,
    HEALTH_PATH, ORDER_PLACE_PATH, PRE_QUEUE_MAX_MS, PRE_QUEUE_MIN_MS, W1_ORDER_SETTLE_S,
};
pub use probe::{
    compose_probe_result, min_filter, probe_one_way, probe_one_way_at, probe_one_way_session,
    std_dev, ProbeResult, MTS_BASE, PROBE_NOTE, SERVER_TIME_PATH,
};
pub use login::{
    login, load_broker_creds, login_session_path, write_session_file, BrokerCreds, LoginError,
    LoginResult, default_session_path,
};
pub use impersonate::{resolve_impersonate_target, DEFAULT_ALIAS, DEFAULT_CHROME};
pub use oms::{
    classify_message, fetch_symbol_info, is_group_state_error, is_hard_oms_error,
    is_transient_oms_error, oms_code_tag, probe_oms_reject, OmsClass, OmsRejectProbe, SubmitResult,
    SymbolInfo,
};
pub use transport::{
    curl_timing_from_time_t_us, libcurl_version, Response, Transport, TransportError,
};

//! CLI for the warm-pool barrage. `--legacy-fire` keeps the curl walk.
//!
//! `--confirm` POSTs. This binary never prints tokens or cookies.
//! `FIRE_EARLY_MS` stays 0.

use clap::{Parser, Subcommand};
use sarkhati_fire_engine::adapt::{
    account_prefix_from_token_cache, last_grid_index, load_calibrated_params, load_jump_j,
    load_prior_file, target_ms as adapt_target_ms, validate_key_index, AdaptiveMode, AdaptiveModel,
    AdaptiveOpts,
    ACTIVE_BASE_KEY_MS, ACTIVE_CLAMP_MAX_MS, ACTIVE_CLAMP_MIN_MS,
};
use sarkhati_fire_engine::barrage::{
    dry_run_leads, run_barrage, run_barrage_legs, run_offhours_probe, BarrageConfig, OffhoursConfig,
    SplitOpts,
};
use sarkhati_fire_engine::legs::{parse_legs, LegFire, LegMode};
use sarkhati_fire_engine::conn::Roots;
use sarkhati_fire_engine::sense::{parse_sense_path, run_sense, SenseOpts};
use sarkhati_fire_engine::warm_probe::{run_warm_probe, WarmProbeOpts};
use sarkhati_fire_engine::{
    compute_first_shot_windows, decide_probe_offset, engine_build, fetch_account_snapshot,
    fire_prepared_buy,
    forced_offset_from_env, keep_oms_conn_until, keep_oms_from_until, load_broker_creds, login,
    login_session_path, monotonic_ns, ms_past_tehran_hms, new_fire_session_id,
    order_create_datetime, pre_queue_followup,
    prepare_lab_buy_from_session, prime_prepared_buy, print_chrony_status, print_snapshot,
    probe_offset, refresh_chrony_clock, report_w1_sit, should_abort_live_for_past_gate,
    format_tehran_millis, sit_shot_from_submit, sit_shot_from_walk, tehran_hms_to_server_ms,
    validate_cadence_ahead_ms,
    validate_cadence_interval_ms, validate_pre_queue_ms, walk_preopen_cadence, walk_prepared_buy,
    wall_time_ns, write_session_file, AuthToken, BuyFields, CurlTiming, FireParams, LoginResult,
    MeasureNowOpts, PreQueueFollowup, SessionCache, Transport, W1ReportMeta, WaitConfig,
    default_session_path, FIRE_EARLY_MS, MIN_INTERVAL_MS, MTS_BASE, PRE_QUEUE_MAX_MS,
    PRE_QUEUE_MIN_MS, PROBE_NOTE, SERVER_TIME_PATH, W1_ORDER_SETTLE_S, WINDOW_OFFSETS_MS,
};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::Duration;

/// `<crate version> (<git sha>[-dirty])`, from build.rs.
const VERSION: &str = concat!(
    env!("CARGO_PKG_VERSION"),
    " (",
    env!("ENGINE_BUILD"),
    ")"
);

#[derive(Parser)]
#[command(
    name = "sarkhati-fire-engine",
    version = VERSION,
    about = "PRE_OPEN barrage. --legacy-fire keeps the curl W1/W2/W3 walk."
)]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand)]
enum Cmd {
    /// Native PKCE + userinfo + same-login + startsession (Python login.py).
    Login {
        #[arg(long)]
        env_file: Option<PathBuf>,
        #[arg(long)]
        token_only: bool,
        #[arg(long, default_value_os_t = default_session_path())]
        save: PathBuf,
        /// Write the session here instead of --save. One file per account on a shared host.
        #[arg(long)]
        token_cache: Option<PathBuf>,
        /// Log in every account that has credentials in --env-file (default `.env`), one
        /// after another. Writes `<dir>/<id>/.env` and `<dir>/<id>/token-cache`.
        #[arg(long)]
        accounts_dir: Option<PathBuf>,
    },
    /// Rewrite every `<accounts-dir>/<id>/.env` from --env-file (default `.env`). No network.
    /// `login --accounts-dir` and `fire --accounts-dir` already do this before they start.
    Sync {
        #[arg(long)]
        accounts_dir: PathBuf,
        #[arg(long)]
        env_file: Option<PathBuf>,
    },
    /// Probe C: NTP min-filter one_way on server-time. Report-only.
    Probe {
        #[arg(long, default_value_os_t = default_session_path())]
        token_cache: PathBuf,
        #[arg(long)]
        login: bool,
        #[arg(long)]
        env_file: Option<PathBuf>,
        #[arg(long, default_value_t = 30)]
        samples: usize,
        #[arg(long, default_value = MTS_BASE)]
        base_url: String,
        #[arg(long, default_value_t = 50)]
        pause_ms: u64,
        /// Force the clock offset (ms). Beats SARKHATI_OFFSET_MS. The probe still measures.
        #[arg(long, allow_negative_numbers = true)]
        offset_ms: Option<f64>,
    },
    /// Sequential W1/W2/W3. Needs --dry-run or --confirm. --dry-run wins.
    Fire {
        /// Required on a live run. Loopback --dry-run defaults to فخوز.
        #[arg(long)]
        symbol: Option<String>,
        /// Required on a live run. Loopback --dry-run defaults to IRO1FKHZ0001.
        #[arg(long)]
        isin: Option<String>,
        /// Optional fallback; arm-time OMS highAllowedPrice wins when measured.
        #[arg(long)]
        price: Option<i64>,
        /// Legacy fire fallback. The barrage refuses this flag and sizes an equal split.
        #[arg(long)]
        qty: Option<i64>,
        /// Percent of buying power left untouched, from 0 to 5. 0.5 means 0.5%.
        #[arg(long, default_value_t = 0.5)]
        reserve_pct: f64,
        /// Fixed count of equal orders. Barrage only.
        #[arg(long)]
        orders: Option<u64>,
        /// Fixed size in shares. As many orders as fit, unless --orders is also set.
        #[arg(long)]
        qty_each: Option<u64>,
        /// Printed on the report. Does not stop the barrage.
        #[arg(long)]
        max_sits: Option<u64>,
        /// Off-hours: send the group-closed gate shot and do not burst.
        #[arg(long, default_value_t = false)]
        gate_only: bool,
        /// Fetch buying power and the ceiling, print auto / orders / qty-each, send nothing.
        #[arg(long, default_value_t = false)]
        print_size: bool,
        #[arg(long, default_value = "08:45:00")]
        gate: String,
        #[arg(long, default_value_os_t = default_session_path())]
        token_cache: PathBuf,
        #[arg(long)]
        login: bool,
        #[arg(long)]
        env_file: Option<PathBuf>,
        #[arg(long, default_value_t = 5000)]
        pre_queue_ms: i64,
        /// Sequential pre-T0 POSTs from T−N ms (0 disables). Not barrage; waits for each reply.
        #[arg(long, default_value_t = 30_000)]
        cadence_ahead_ms: i64,
        /// Gap between cadence POSTs. 13021 uses 300ms backoff instead.
        #[arg(long, default_value_t = 310)]
        cadence_interval_ms: i64,
        #[arg(long)]
        dry_run: bool,
        #[arg(long)]
        confirm: bool,
        /// Continue even when probe valid=false (unstable jitter/srtt).
        #[arg(long)]
        force: bool,
        #[arg(long, default_value = MTS_BASE)]
        base_url: String,
        #[arg(long, default_value_t = 8)]
        probe_samples: usize,
        /// Keep the curl W1/W2/W3 walk. The default path is the warm-pool barrage.
        #[arg(long, default_value_t = false)]
        legacy_fire: bool,
        #[arg(long, default_value_t = 16)]
        conns: usize,
        /// Tehran `HH:MM:SS` or `HH:MM:SS.mmm` (1–3 digits; `.9` is 900 ms).
        #[arg(long, default_value = "08:44:52")]
        burst_start: String,
        /// Tehran `HH:MM:SS` or `HH:MM:SS.mmm` (1–3 digits; `.9` is 900 ms).
        #[arg(long, default_value = "08:45:05")]
        burst_end: String,
        #[arg(long, default_value_t = 1)]
        spacing_ms: i64,
        #[arg(long, default_value_t = 15_000)]
        max_shots: u64,
        #[arg(long, default_value_t = 120_000)]
        warm_ahead_ms: i64,
        #[arg(long, default_value_t = 30_000)]
        ntp_ahead_ms: i64,
        #[arg(long, default_value_t = 3_000)]
        ready_ahead_ms: i64,
        #[arg(long, default_value_t = 60_000)]
        keepalive_ms: u64,
        #[arg(long, default_value_t = 30)]
        samples: u64,
        #[arg(long, default_value_t = 200)]
        ntp_spacing_ms: u64,
        #[arg(long, default_value = "/health")]
        warm_path: String,
        /// One shot, then a short burst, only from 14:00 to 07:30 Tehran.
        #[arg(long, default_value_t = false)]
        offhours_probe: bool,
        #[arg(long, default_value_t = 1000)]
        probe_duration_ms: i64,
        #[arg(long)]
        report: Option<PathBuf>,
        /// Fire even when server time is already past burst_start-ready_ahead.
        #[arg(long, default_value_t = false)]
        allow_late: bool,
        /// Stop after this many unknown responses in a row. 0 disables the stop.
        #[arg(long, default_value_t = 5)]
        max_consecutive_unknown: u64,
        /// Hand each shot to the connection lane and return. The socket write
        /// runs on that lane. `--detach-writes=false` writes inside the scheduler.
        #[arg(long, default_value_t = true)]
        detach_writes: bool,
        /// Pin the scheduler OS thread to this core. Default: not pinned.
        #[arg(long)]
        pin_scheduler_core: Option<usize>,
        /// Run everything except the scheduler (sockets, TLS, responses) on this one cpu.
        /// Must differ from --pin-scheduler-core. Default: the runtime is not pinned.
        /// Mutually exclusive with --io-cpus.
        #[arg(long, conflicts_with = "io_cpus")]
        io_core: Option<usize>,
        /// Send a shot whose scheduler wake is at most this many milliseconds late.
        /// 1..=100. The effective budget is min(this, spacing_ms/2). Default 1.
        #[arg(long, default_value_t = 1, value_parser = clap::value_parser!(u64).range(1..=100))]
        late_limit_ms: u64,
        /// SCHED_FIFO priority for the scheduler thread only, 1..=99.
        /// Applied only when that thread has its own cpu and rt runtime is unlimited.
        /// A failed guard does not abort the run.
        #[arg(long, value_parser = clap::value_parser!(u8).range(1..=99))]
        scheduler_fifo: Option<u8>,
        /// Pin the main thread and every tokio thread to this set (`0,1`, `15-23`, `0,1,23`).
        /// Mutually exclusive with --io-core. Must not include --pin-scheduler-core.
        #[arg(long, conflicts_with = "io_core")]
        io_cpus: Option<String>,
        /// `spin` keeps the yield pump. `block` parks on the notice channel.
        #[arg(long, default_value = "spin", value_parser = ["spin", "block"])]
        pump: String,
        /// Keep firing while at least N connections are live.
        /// Omit the flag to keep the default: stop when more than half are dead
        /// (`dead * 2 > total`).
        #[arg(long)]
        min_live_conns: Option<usize>,
        /// Extra connections warmed before the burst. A dead slot takes one
        /// that has already finished its handshake.
        #[arg(long, default_value_t = 8)]
        spare_conns: usize,
        /// In-flight streams per connection. Below the broker's usual limit of 10.
        #[arg(long, default_value_t = 4)]
        max_inflight: usize,
        /// Skip a connection that still has in-flight work and no response for this many ms.
        #[arg(long, default_value_t = 150)]
        stall_ms: u64,
        /// `shadow`: fit w(t) from probe responses, solve s + w(s) = T_OPEN_MS + AIM_MS,
        /// log `ADAPT s_star=…` and stamp the report. Does not move a shot.
        /// `active`: same fit. When s* is final, retimes only the key shot to
        /// clamp(s*, -215, -110), or leaves it at -200 on fallback. A raw slope
        /// at or below 0 is fit as 0. A raw slope above 1 falls back. The next
        /// safety shot moves only if it would be closer than 340 ms.
        /// `t = 0` is --gate.
        #[arg(long)]
        adaptive: Option<String>,
        /// Share probe points with the other accounts on this host:
        /// `<dir>/<account-prefix>-<shot>.json`, written atomically off the send path,
        /// and every file written today is read back into the fit.
        #[arg(long)]
        peer_dir: Option<PathBuf>,
        /// File-name prefix for --peer-dir. Default: the --token-cache file stem.
        #[arg(long)]
        account_prefix: Option<String>,
        /// Arrival target for `s + w(s)`, milliseconds after `--gate`.
        /// Absent: `T_OPEN_MS + AIM_MS` (defaults 70 + 10 = 80).
        #[arg(long, allow_negative_numbers = true)]
        adaptive_target_ms: Option<f64>,
        /// `linear` (default) is the shadow fit. `calibrated` uses
        /// `w_key = a + b·w_probe2 + c·w_probe1` from `--adaptive-params`,
        /// then `key = target − w_key`, with the same clamp and fallbacks.
        #[arg(long, default_value = "linear")]
        adaptive_model: String,
        /// JSON `{"a","b","c"}` for `--adaptive-model calibrated`, and optional
        /// `J` for the logged `would_key_jump = 80 - (w2 + J)`. A missing file
        /// logs `none` and the run continues. Required only for calibrated.
        #[arg(long)]
        adaptive_params: Option<PathBuf>,
        /// JSON `{"W_star_hat", "interval80"}` for the logged `would_key_prior`.
        /// A missing file logs `none` and the run continues.
        #[arg(long)]
        adaptive_prior: Option<PathBuf>,
        /// Shot index --adaptive treats as the key shot. Default: the last grid index.
        /// Shots before it are probes. In `active`, only this index is retimed, plus the
        /// next shot when it would land closer than 340 ms after the new key.
        #[arg(long)]
        key_index: Option<u64>,
        /// Force the clock offset (ms) used for scheduling. Beats SARKHATI_OFFSET_MS.
        /// The offset is still measured and reported.
        #[arg(long, allow_negative_numbers = true)]
        offset_ms: Option<f64>,
        /// One process per account that has credentials in --env-file (A1, A2, … A11).
        /// Each gets its own pool, core, and log under this directory.
        #[arg(long)]
        accounts_dir: Option<PathBuf>,
        /// Per-account header file. Absent flag sends nothing extra. Missing file is an error.
        #[arg(long)]
        headers_file: Option<PathBuf>,
        /// Key-shot stagger for --accounts-dir, milliseconds. Default 40. A1 +0, A2 +Δ, A3 +2Δ,
        /// and so on, unless an account sets key_offset_ms. Errors without --accounts-dir.
        #[arg(long, default_value_t = 40)]
        key_stagger_ms: i64,
        /// With --accounts-dir: cpus per account. 1 (default) keeps the scheduler and the
        /// network thread on one cpu. 2 adds a second cpu for the network thread
        /// (2+3, 4+5, …) and the scheduler spins on its own. Measured on this host, 2 is
        /// not faster: 22 busy cpus raise the hypervisor's steal time.
        #[arg(long, default_value_t = 1, value_parser = clap::value_parser!(u8).range(1..=2))]
        cores_per_account: u8,
        /// Delay this account's warm and buying-power read. 0 is the single-account path.
        #[arg(long, default_value_t = 0)]
        read_delay_ms: u64,
        /// Milliseconds after the last shot: one more GET for the queue place of the orders
        /// that sat. Its answer is the report's rank / volume_ahead. 0 turns it off.
        #[arg(long, default_value_t = 30_000)]
        rank_after_ms: u64,
        /// One buy leg, repeatable 1 to 3 times: `ISIN:symbol:qty`.
        /// `qty` is a positive share count or `max`. Flag order is priority
        /// (first is highest). Omitting `--leg` keeps the single-symbol barrage.
        #[arg(long = "leg", value_name = "ISIN:SYMBOL:QTY")]
        leg: Vec<String>,
        /// How `--leg` shares each deadline. `all` sends one order per active leg.
        /// `rotate` sends exactly one order, round-robin in priority order,
        /// skipping finished legs. Requires `--leg`. Default when `--leg` is set: all.
        #[arg(long, value_parser = ["all", "rotate"])]
        leg_mode: Option<String>,
        /// Minimum `qty * price` in rials on the `--leg` path. A leg below this
        /// is dropped and not sent. Ignored without `--leg`. Default 5000000.
        #[arg(long, default_value_t = 5_000_000)]
        min_order_rials: u64,
        /// With `--leg`: skip a leg at the next deadline while one of its orders
        /// is still unanswered, unless that order was sent more than
        /// `--leg-hold-max-ms` ago. The skipped rung is a shot of class `held`
        /// (not sent, not missed). Default off, and the send path does not
        /// consult in-flight orders unless this is set. Requires `--leg`.
        #[arg(long, default_value_t = false)]
        leg_hold_inflight: bool,
        /// Age, in milliseconds, after which an unanswered `--leg` order no longer
        /// blocks the next deadline. Used only with `--leg-hold-inflight`. Default 700.
        #[arg(long, default_value_t = 700)]
        leg_hold_max_ms: u64,
    },
    /// One live POST /core/api/v2/order (no W2/W3). For BCC observe. Needs --confirm.
    Buy {
        #[arg(long, default_value_os_t = default_session_path())]
        token_cache: PathBuf,
        #[arg(long)]
        login: bool,
        #[arg(long)]
        env_file: Option<PathBuf>,
        #[arg(long)]
        symbol: Option<String>,
        #[arg(long)]
        isin: Option<String>,
        #[arg(long, default_value_t = 1)]
        price: i64,
        #[arg(long, default_value_t = 1)]
        qty: i64,
        #[arg(long, default_value_t = 0.0)]
        delay_s: f64,
        #[arg(long)]
        confirm: bool,
        #[arg(long, default_value = MTS_BASE)]
        base_url: String,
    },
    /// Holdings + buying power + orders + watchlist (Python fetch_account.py).
    Account {
        #[arg(long, default_value_os_t = default_session_path())]
        token_cache: PathBuf,
        #[arg(long)]
        login: bool,
        #[arg(long)]
        env_file: Option<PathBuf>,
        #[arg(long, default_value = MTS_BASE)]
        base_url: String,
    },
    /// Today's order history as the web app reads it (rejected orders included). Read-only.
    OrderHistory {
        #[arg(long, default_value_os_t = default_session_path())]
        token_cache: PathBuf,
        #[arg(long, default_value = MTS_BASE)]
        base_url: String,
        #[arg(long, default_value_t = 1)]
        page: u32,
        #[arg(long, default_value_t = 50)]
        page_size: u32,
        /// Sort by create time with this direction code; left out, the broker's own order.
        #[arg(long)]
        sort_dir: Option<i32>,
        /// The broker's answer, unchanged.
        #[arg(long)]
        out: PathBuf,
    },
    /// Print chrony tracking and apply residual to wall clock (FIRE_EARLY stays 0).
    Chrony,
    /// Phase 1 warm-connection probe. Does not touch the order endpoint.
    WarmProbe {
        #[arg(long, default_value = MTS_BASE)]
        base_url: String,
        /// Lightweight GET path. Required. No default.
        #[arg(long)]
        warm_path: String,
        /// Optional clock GET. `{client_ms}` is replaced with the local epoch ms.
        #[arg(long)]
        clock_path: Option<String>,
        #[arg(long, default_value_os_t = default_session_path())]
        token_cache: PathBuf,
        #[arg(long)]
        conns: Option<usize>,
        #[arg(long, default_value_t = 60)]
        duration_s: u64,
        #[arg(long, default_value_t = 500)]
        interval_ms: u64,
        #[arg(long, default_value_t = 10_000)]
        keepalive_ms: u64,
        #[arg(long)]
        idle_test: bool,
        /// Lab/mock only. Rejected unless the host is loopback.
        #[arg(long, default_value_t = false)]
        burst: bool,
        #[arg(long, default_value_t = 1000)]
        spacing_us: u64,
        #[arg(long, default_value_t = 2000)]
        burst_ms: u64,
        /// NTP samples on the warm pool. Does not change cmd_fire.
        #[arg(long, default_value_t = false)]
        ntp: bool,
        /// NTP sample count. Used only with --ntp.
        #[arg(long, default_value_t = 30)]
        samples: u64,
        /// Gap between NTP sample starts, in milliseconds.
        #[arg(long, default_value_t = 200)]
        spacing_ms: u64,
        #[arg(long, default_value = "/tmp/sarkhati-warm-probe.json")]
        report: PathBuf,
    },
    /// Read-only latency recorder: GET requests at a fixed spacing, one line per request.
    /// Never the order endpoint.
    Sense {
        #[arg(long, default_value = MTS_BASE)]
        base_url: String,
        #[arg(long, default_value_os_t = default_session_path())]
        token_cache: PathBuf,
        /// `tag=/path`, repeatable; the paths are requested in turn. `{client_ms}` is replaced
        /// with the local epoch ms.
        #[arg(long = "path", required = true)]
        paths: Vec<String>,
        /// Gap between two request starts, in milliseconds (20 or more on a real host).
        #[arg(long, default_value_t = 100)]
        spacing_ms: u64,
        #[arg(long, default_value_t = 10)]
        duration_s: u64,
        /// Wait until this wall-clock time (epoch ms) before the first request.
        #[arg(long)]
        start_unix_ms: Option<i64>,
        #[arg(long)]
        conns: Option<usize>,
        /// Skip a request while this many answers are still outstanding.
        #[arg(long, default_value_t = 16)]
        max_in_flight: usize,
        /// Keep the text of every answer on its line.
        #[arg(long, default_value_t = false)]
        bodies: bool,
        /// One JSON line per request.
        #[arg(long)]
        out: PathBuf,
    },
}

fn load_token(path: &PathBuf) -> Result<AuthToken, String> {
    let auth = AuthToken::from_cache(path).map_err(|e| format!("token-cache {}: {e}", path.display()))?;
    if !auth.is_valid() {
        return Err(format!(
            "token-cache {} expired or missing expires_at (60s margin)",
            path.display()
        ));
    }
    Ok(auth)
}

struct Authed {
    tx: Transport,
    auth: SessionCache,
    cookies_in_jar: bool,
    source: String,
}

fn run_native_login(
    tx: &mut Transport,
    env_file: Option<&Path>,
    token_only: bool,
) -> Result<LoginResult, String> {
    let creds = load_broker_creds(env_file).map_err(|e| e.to_string())?;
    println!(
        "login credentials user_len={} pass_len={}",
        creds.username.len(),
        creds.password.len()
    );
    login(tx, &creds, !token_only).map_err(|e| e.to_string())
}

fn print_login(result: &LoginResult) {
    let uuid_prefix: String = result.device_uuid.chars().take(8).collect();
    println!("login {}", result.source);
    println!(
        "  token_ok=true expires_in={}s cookie_n={}",
        result.expires_in,
        result.session.cookies.len()
    );
    println!("  grant_type={}", result.grant_type);
    println!(
        "  user_type={} two_factor={}",
        result.user_type.as_deref().unwrap_or("?"),
        result
            .two_factor
            .as_ref()
            .map(|v| v.to_string())
            .unwrap_or_else(|| "?".into())
    );
    println!("  device_uuid={uuid_prefix}…");
    if let Some(s) = result.same_login_status {
        println!("  same_login status={s}");
    }
    if let Some(s) = result.startsession_status {
        println!("  startsession status={s}");
    }
}

fn cmd_login(
    env_file: Option<PathBuf>,
    token_only: bool,
    save: PathBuf,
    token_cache: Option<PathBuf>,
) -> Result<(), String> {
    let target = login_session_path(save, token_cache);
    let mut tx = Transport::new().map_err(|e| e.to_string())?;
    let result = run_native_login(&mut tx, env_file.as_deref(), token_only)?;
    print_login(&result);
    write_session_file(&target, &result).map_err(|e| e.to_string())?;
    println!("  session saved → {}", target.display());
    Ok(())
}

/// One `login` child per configured account, one after another. A failed login leaves
/// that account's earlier token-cache alone: it is still the same person's session.
fn cmd_login_accounts(dir: PathBuf, root_env: PathBuf) -> Result<(), String> {
    use sarkhati_fire_engine::accounts::{
        holder_name, now_unix_ms, sync_account_envs, token_state, DEFAULT_READ_GAP_MS,
    };
    let ids = sync_account_envs(&root_env, &dir)?;
    let bin = std::env::current_exe().map_err(|e| format!("current exe: {e}"))?;
    let mut failed = Vec::new();
    for (index, id) in ids.iter().enumerate() {
        if index > 0 {
            std::thread::sleep(Duration::from_millis(DEFAULT_READ_GAP_MS));
        }
        let home = dir.join(id);
        let cache = home.join("token-cache");
        println!("-- {id}");
        let logged_in = std::process::Command::new(&bin)
            .arg("login")
            .arg("--env-file")
            .arg(home.join(".env"))
            .arg("--token-cache")
            .arg(&cache)
            .status()
            .map(|status| status.success())
            .unwrap_or(false);
        if logged_in {
            println!(
                "{id} login=ok name={}",
                holder_name(&cache).unwrap_or_else(|| "?".into())
            );
        } else {
            println!(
                "{id} login=FAIL earlier_token={}",
                token_state(&cache, now_unix_ms())
            );
            failed.push(id.clone());
        }
    }
    println!(
        "accounts={} ok={} failed={}",
        ids.len(),
        ids.len() - failed.len(),
        failed.len()
    );
    if failed.is_empty() {
        Ok(())
    } else {
        Err(format!("login failed: {}", failed.join(" ")))
    }
}

/// The root env is the only file a person edits. This copies it out to the account files.
fn cmd_sync(dir: PathBuf, root_env: PathBuf) -> Result<(), String> {
    use sarkhati_fire_engine::accounts::{now_unix_ms, sync_account_envs, token_state};
    let ids = sync_account_envs(&root_env, &dir)?;
    for id in &ids {
        println!(
            "{id} env={} token={}",
            dir.join(id).join(".env").display(),
            token_state(&dir.join(id).join("token-cache"), now_unix_ms())
        );
    }
    println!("synced={}", ids.len());
    Ok(())
}

fn acquire_authed(
    do_login: bool,
    token_cache: PathBuf,
    env_file: Option<PathBuf>,
) -> Result<Authed, String> {
    if do_login {
        let mut tx = Transport::new().map_err(|e| e.to_string())?;
        let result = run_native_login(&mut tx, env_file.as_deref(), false)?;
        print_login(&result);
        return Ok(Authed {
            tx,
            auth: result.session,
            cookies_in_jar: result.cookies_in_jar,
            source: "native-pkce".into(),
        });
    }
    let auth = load_token(&token_cache)?;
    let tx = Transport::new().map_err(|e| e.to_string())?;
    Ok(Authed {
        tx,
        auth,
        cookies_in_jar: false,
        source: token_cache.display().to_string(),
    })
}

fn cookie_opt(auth: &SessionCache, cookies_in_jar: bool) -> Option<String> {
    if cookies_in_jar {
        return None;
    }
    let c = auth.cookie_header();
    if c.is_empty() {
        None
    } else {
        Some(c)
    }
}

fn session_for_http(auth: &SessionCache, cookies_in_jar: bool) -> SessionCache {
    let mut s = auth.clone();
    if cookies_in_jar {
        s.cookies.clear();
    }
    s
}

#[allow(dead_code)]
fn print_probe(label: &str, r: &sarkhati_fire_engine::ProbeResult) {
    println!("{label}");
    println!("  n={}", r.n);
    println!("one_way_ms={:.3}", r.one_way_ms);
    println!("one_way_jitter_ms={:.3}", r.one_way_jitter_ms);
    println!("  drift_ms={:.3}", r.drift_ms);
    println!("  fire_offset_ms={:.3}", r.fire_offset_ms);
    println!("  srtt_ms={:.3}", r.srtt_ms);
    println!("rank_uncertainty=±{:.0}", r.rank_uncertainty);
    println!("valid={}", r.valid);
    println!("  FIRE_EARLY_MS={FIRE_EARLY_MS} (unchanged)");
    println!("  note={}", r.note);
    if !r.valid {
        eprintln!(
            "WARN: valid=false — srtt>=30ms or one_way_jitter>=10ms; rank unpredictable"
        );
    }
}

fn print_bcc(label: &str, r: &sarkhati_fire_engine::BccOffset, cookie_n: usize) {
    println!("{label}");
    println!("  method={}", r.method);
    println!("  n={}", r.n);
    println!("one_way_ms={:.3}", r.one_way_ms);
    println!("one_way_jitter_ms={:.3}", r.one_way_jitter_ms);
    println!("  drift_ms={:.3}", r.drift_ms);
    println!("  fire_offset_ms={:.3}  (report-only; wait still uses mofid diff)", r.fire_offset_ms);
    println!("  srtt_ms={:.3}", r.srtt_ms);
    println!("rank_uncertainty=±{:.0}", r.rank_uncertainty);
    println!("valid={}", r.valid);
    println!("  cookie_n={cookie_n}");
    println!("  FIRE_EARLY_MS={FIRE_EARLY_MS} (unchanged — not fed by fire_offset)");
    println!("  note={}", r.note);
    if !r.valid {
        eprintln!(
            "WARN: valid=false — srtt>=30ms or one_way_jitter>=10ms; rank unpredictable"
        );
    }
}

fn emit(row: serde_json::Value) {
    println!("{row}");
}

fn clip(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

fn curl_timing_json(ct: &CurlTiming) -> serde_json::Value {
    serde_json::json!({
        "namelookup_ms": ct.namelookup_ms,
        "connect_ms": ct.connect_ms,
        "appconnect_ms": ct.appconnect_ms,
        "pretransfer_ms": ct.pretransfer_ms,
        "starttransfer_ms": ct.starttransfer_ms,
        "total_ms": ct.total_ms,
    })
}

fn cmd_buy(
    token_cache: PathBuf,
    do_login: bool,
    env_file: Option<PathBuf>,
    symbol: Option<String>,
    isin: Option<String>,
    price: i64,
    qty: i64,
    delay_s: f64,
    confirm: bool,
    base_url: String,
) -> Result<(), String> {
    if !confirm {
        return Err("buy needs --confirm".into());
    }
    let (symbol, isin) = resolve_names(symbol, isin, false, false)?;
    if FIRE_EARLY_MS != 0.0 {
        return Err("FIRE_EARLY_MS must stay 0".into());
    }
    let chrony = refresh_chrony_clock();
    let pid = std::process::id();
    emit(serde_json::json!({
        "kind": "pid",
        "pid": pid,
        "delay_s": delay_s,
        "FIRE_EARLY_MS": FIRE_EARLY_MS,
        "chrony_source": chrony.source,
        "chrony_synced": chrony.synced,
        "chrony_residual_ns": chrony.residual_ns,
        "chrony_applied_ns": chrony.applied_residual_ns,
        "chrony_leap": chrony.leap,
    }));
    if delay_s > 0.0 {
        std::thread::sleep(std::time::Duration::from_secs_f64(delay_s));
    }
    let mut authed = acquire_authed(do_login, token_cache, env_file)?;
    let auth = session_for_http(&authed.auth, authed.cookies_in_jar);
    let cookie_n = authed.auth.cookies.len();
    let tx = &mut authed.tx;
    let base = base_url.trim_end_matches('/');

    let wall0 = wall_time_ns();
    let mono0 = monotonic_ns();
    let health = tx
        .get_session(&format!("{base}/health"), &auth)
        .map_err(|e| e.to_string())?;
    let wall1 = wall_time_ns();
    let mono1 = monotonic_ns();
    emit(serde_json::json!({
        "kind": "phase",
        "label": "warmup_health",
        "pid": pid,
        "wall_ns_before": wall0,
        "wall_ns_after": wall1,
        "mono_ns_before": mono0,
        "mono_ns_after": mono1,
        "python_span_ns": mono1 - mono0,
        "status": health.status_code,
        "curl_timing": curl_timing_json(&health.curl_timing),
    }));

    let client_ms = wall_time_ns() / 1_000_000;
    let wall0 = wall_time_ns();
    let mono0 = monotonic_ns();
    let st = tx
        .get_session(
            &format!("{base}{SERVER_TIME_PATH}/{client_ms}"),
            &auth,
        )
        .map_err(|e| e.to_string())?;
    let wall1 = wall_time_ns();
    let mono1 = monotonic_ns();
    emit(serde_json::json!({
        "kind": "phase",
        "label": "warmup_server_time",
        "pid": pid,
        "wall_ns_before": wall0,
        "wall_ns_after": wall1,
        "mono_ns_before": mono0,
        "mono_ns_after": mono1,
        "python_span_ns": mono1 - mono0,
        "status": st.status_code,
        "curl_timing": curl_timing_json(&st.curl_timing),
    }));

    let cookie = cookie_opt(&authed.auth, authed.cookies_in_jar);
    let prepared = prepare_lab_buy_from_session(
        base,
        &auth.access_token,
        &BuyFields {
            isin: isin.clone(),
            symbol_name: symbol.clone(),
            price,
            quantity: qty,
        },
        cookie.as_deref(),
        &auth.origin,
        &auth.referer,
    );
    let cdt = order_create_datetime(None, 0.0);
    prime_prepared_buy(tx, &prepared, &cdt).map_err(|e| e.to_string())?;
    let body_len = sarkhati_fire_engine::prepared_body_bytes(&prepared, &cdt)
        .map(|b| b.len())
        .unwrap_or(0);

    let wall0 = wall_time_ns();
    let mono0 = monotonic_ns();
    let sub = fire_prepared_buy(tx, &prepared, &cdt).map_err(|e| e.to_string())?;
    let wall1 = wall_time_ns();
    let mono1 = monotonic_ns();
    emit(serde_json::json!({
        "kind": "phase",
        "label": "buy_post",
        "pid": pid,
        "symbol": symbol,
        "isin": isin,
        "price": price,
        "qty": qty,
        "endpoint": "POST /core/api/v2/order",
        "body_template_bytes": body_len,
        "wall_ns_before": wall0,
        "wall_ns_after": wall1,
        "mono_ns_before": mono0,
        "mono_ns_after": mono1,
        "python_span_ns": mono1 - mono0,
        "ok": sub.ok,
        "status": sub.status_code,
        "order_id": sub.order_id,
        "class": format!("{:?}", sub.class),
        "message": clip(&sub.message, 240),
        "curl_timing": curl_timing_json(&sub.curl_timing),
        "FIRE_EARLY_MS": FIRE_EARLY_MS,
        "cookie_n": cookie_n,
    }));
    Ok(())
}

fn cmd_probe(
    token_cache: PathBuf,
    do_login: bool,
    env_file: Option<PathBuf>,
    samples: usize,
    base_url: String,
    pause_ms: u64,
    offset_ms: Option<f64>,
) -> Result<(), String> {
    let forced = forced_offset_from_env(offset_ms, env_file.as_deref())?;
    let mut authed = acquire_authed(do_login, token_cache, env_file)?;
    let auth = session_for_http(&authed.auth, authed.cookies_in_jar);
    println!(
        "probe source={} token_ok=true expires_at_unix_ms={} cookie_n={} jar={}",
        authed.source,
        authed.auth.expires_at,
        authed.auth.cookies.len(),
        authed.cookies_in_jar
    );
    print_chrony_status(&refresh_chrony_clock());
    let result = probe_offset(&mut authed.tx, &auth, samples, &base_url, pause_ms)
        .map_err(|e| e.to_string())?;
    print_bcc("Probe C", &result, authed.auth.cookies.len());
    let offset = decide_probe_offset(
        &mut authed.tx,
        &auth,
        samples,
        &base_url,
        pause_ms,
        result.fire_offset_ms,
        forced,
    );
    println!(
        "  offset raw_ms={:.3} final_ms={:.3} source={}",
        offset.raw_ms,
        offset.final_ms,
        offset.source.as_str()
    );
    if !result.valid {
        return Err(
            "valid=false — srtt>=30ms or one_way_jitter>=10ms; rank unpredictable".into(),
        );
    }
    Ok(())
}

fn cmd_fire(
    symbol: Option<String>,
    isin: Option<String>,
    price: Option<i64>,
    qty: Option<i64>,
    gate: String,
    token_cache: PathBuf,
    do_login: bool,
    env_file: Option<PathBuf>,
    pre_queue_ms: i64,
    cadence_ahead_ms: i64,
    cadence_interval_ms: i64,
    dry_run: bool,
    confirm: bool,
    force: bool,
    base_url: String,
    probe_samples: usize,
    offset_ms: Option<f64>,
) -> Result<(), String> {
    eprintln!("engine_build={}", engine_build());
    if FIRE_EARLY_MS != 0.0 {
        return Err("FIRE_EARLY_MS must stay 0".into());
    }
    let forced = forced_offset_from_env(offset_ms, env_file.as_deref())?;
    let (symbol, isin) = resolve_names(symbol, isin, dry_run, host_is_loopback(&base_url))?;
    if !dry_run && !confirm {
        return Err("fire needs --dry-run or --confirm".into());
    }
    let dry_run = dry_run || !confirm;
    validate_pre_queue_ms(pre_queue_ms)?;
    validate_cadence_ahead_ms(cadence_ahead_ms)?;
    validate_cadence_interval_ms(cadence_interval_ms)?;
    let gate_ms = tehran_hms_to_server_ms(&gate, 0.0, None).map_err(|e| e.to_string())?;
    let windows = compute_first_shot_windows(MIN_INTERVAL_MS as f64);
    println!("fire plan");
    println!("  symbol={symbol} isin={isin}");
    println!("  gate={gate} gate_ms={gate_ms}");
    println!("  FIRE_EARLY_MS={FIRE_EARLY_MS}");
    print_chrony_status(&refresh_chrony_clock());
    println!("  windows={:?}  (W1/W2/W3 untouched)", WINDOW_OFFSETS_MS);
    for w in &windows {
        println!("    W{} +{}ms {}", w.index, w.offset_ms, w.role);
    }
    println!(
        "  pre_queue_ms={pre_queue_ms}  (library default is 0; CLI default 5000; range {PRE_QUEUE_MIN_MS}..={PRE_QUEUE_MAX_MS})"
    );
    println!(
        "  cadence_ahead_ms={cadence_ahead_ms} interval_ms={cadence_interval_ms}  (0 ahead disables; CLI default 30000/310; same curl handle, max_inflight=1)"
    );
    if cadence_ahead_ms > 0 && pre_queue_ms > 0 {
        println!(
            "  note: cadence on — skipping single --pre-queue-ms {pre_queue_ms} (cadence covers T−N)"
        );
    }
    println!(
        "  auth={} login={} force={force}",
        token_cache.display(),
        do_login
    );
    println!("  dry_run={dry_run} confirm={}", !dry_run && confirm);
    println!("  {PROBE_NOTE}");

    if dry_run {
        let params = FireParams::policy_only();
        params.print_summary(gate_ms as u64);
        println!("dry-run: no GET probe, no POST, no login");
        return Ok(());
    }

    let mut authed = acquire_authed(do_login, token_cache, env_file)?;
    let cookie_n = authed.auth.cookies.len();
    let cookies_in_jar = authed.cookies_in_jar;
    let auth_http = session_for_http(&authed.auth, cookies_in_jar);
    println!(
        "  token_ok=true cookie_n={cookie_n} jar={cookies_in_jar}"
    );
    println!("[arm] measuring all parameters...");
    let mut params = FireParams::measure_now(
        &mut authed.tx,
        &auth_http,
        &isin,
        &symbol,
        &base_url,
        MeasureNowOpts {
            n_probe: probe_samples.max(1),
            probe_oms_reject: true,
            use_bcc: true,
            pause_ms: 50,
            forced_offset: forced,
        },
    )?;
    if params.price == 0 {
        if let Some(p) = price.filter(|v| *v > 0) {
            params.price = p as u64;
        }
    }
    if params.qty == 0 {
        if let Some(q) = qty.filter(|v| *v > 0) {
            params.qty = q as u64;
        }
    }
    params.print_summary(gate_ms as u64);
    if params.price == 0 || params.qty == 0 {
        return Err("OMS price/qty measured 0 and no --price/--qty fallback".into());
    }
    if !params.valid {
        eprintln!("WARNING: network not stable");
        eprintln!(
            "   jitter={:.1}ms (threshold: 10ms)",
            params.jitter_ms
        );
        eprintln!("   rank_uncertainty=±{:.0}", params.rank_uncertainty);
        if !force {
            return Err("abort: unstable network (pass --force to continue)".into());
        }
    }

    let offset = params.fire_offset_ms;

    let lag = ms_past_tehran_hms(&gate, offset, None, None).map_err(|e| e.to_string())?;
    if should_abort_live_for_past_gate(lag, true, false, false) {
        return Err(format!("gate already past by {lag:.0}ms; abort"));
    }

    let cookie = cookie_opt(&authed.auth, cookies_in_jar);
    let session_id = new_fire_session_id();
    let report_meta = W1ReportMeta {
        session_id,
        symbol: symbol.clone(),
        isin: isin.clone(),
        gate: gate.clone(),
        price: params.price,
        qty: params.qty,
    };
    let prepared = prepare_lab_buy_from_session(
        &base_url,
        &auth_http.access_token,
        &BuyFields {
            isin,
            symbol_name: symbol,
            price: params.price as i64,
            quantity: params.qty as i64,
        },
        cookie.as_deref(),
        &auth_http.origin,
        &auth_http.referer,
    );
    let cfg = WaitConfig {
        fire_early_ms: params.fire_early_ms,
        forced_offset: forced,
        ..WaitConfig::default()
    };

    if cadence_ahead_ms > 0 {
        let cadence_start = gate_ms - cadence_ahead_ms;
        println!(
            "cadence wait until server≈{cadence_start} then POST every {cadence_interval_ms}ms until T0-{}ms",
            sarkhati_fire_engine::CONN_KEEPALIVE_STOP_MS
        );
        let pings = keep_oms_from_until(
            &mut authed.tx,
            &auth_http,
            &base_url,
            gate_ms - sarkhati_fire_engine::CONN_WARM_AHEAD_MS,
            cadence_start,
            offset,
            &cfg,
        );
        println!("conn keepalive cadence-start pings={}", pings.len());
        let cad = walk_preopen_cadence(
            &mut authed.tx,
            &prepared,
            gate_ms,
            offset,
            cadence_ahead_ms,
            cadence_interval_ms,
        );
        println!(
            "cadence sat={} hard_fail={} attempts={} ok_count={}",
            cad.sat, cad.hard_fail, cad.attempts, cad.ok_count
        );
        if cad.sat {
            if let (Some(sub), Some(send_ms)) = (cad.last.as_ref(), cad.last_send_ms) {
                let shot = sit_shot_from_submit(sub, send_ms, "cadence");
                if let Err(e) = report_w1_sit(
                    &mut authed.tx,
                    &auth_http,
                    &base_url,
                    &shot,
                    &params,
                    &report_meta,
                    Duration::from_secs(W1_ORDER_SETTLE_S),
                    Path::new("/tmp"),
                ) {
                    eprintln!("WARN fire report: {e}");
                }
            }
            return Ok(());
        }
        if cad.hard_fail {
            return Err("cadence hard OMS error — abort before W1/W2/W3".into());
        }
        println!("cadence miss — T0 W1 then W2/W3 on the same handle");
    } else if pre_queue_ms > 0 {
        let target = gate_ms - pre_queue_ms;
        println!("pre-queue wait until server≈{target} (T0-{pre_queue_ms}ms)");
        let pings = keep_oms_conn_until(
            &mut authed.tx,
            &auth_http,
            &base_url,
            target,
            offset,
            &cfg,
        );
        println!("conn keepalive pre-queue pings={}", pings.len());
        let send_ms = sarkhati_fire_engine::server_now_ms(offset);
        let cdt = order_create_datetime(None, offset);
        let sub = fire_prepared_buy(&mut authed.tx, &prepared, &cdt).map_err(|e| e.to_string())?;
        println!(
            "pre-queue POST status={} ok={} class={:?} msg_len={}",
            sub.status_code,
            sub.ok,
            sub.class,
            sub.message.len()
        );
        match pre_queue_followup(&sub) {
            PreQueueFollowup::SkipBurst => {
                println!("pre-queue sit — skipping W1/W2/W3");
                let shot = sit_shot_from_submit(&sub, send_ms, "pre-queue");
                if let Err(e) = report_w1_sit(
                    &mut authed.tx,
                    &auth_http,
                    &base_url,
                    &shot,
                    &params,
                    &report_meta,
                    Duration::from_secs(W1_ORDER_SETTLE_S),
                    Path::new("/tmp"),
                ) {
                    eprintln!("WARN fire report: {e}");
                }
                return Ok(());
            }
            PreQueueFollowup::AbortHard => {
                return Err("pre-queue hard OMS error — abort before burst".into());
            }
            PreQueueFollowup::ContinueBurst => {
                println!("pre-queue miss — continuing W1/W2/W3");
            }
        }
    }

    println!("burst W1/W2/W3 FIRE_EARLY_MS={FIRE_EARLY_MS} offset={offset:.3}");
    let pings = keep_oms_conn_until(
        &mut authed.tx,
        &auth_http,
        &base_url,
        gate_ms,
        offset,
        &cfg,
    );
    println!("conn keepalive burst pings={}", pings.len());
    let walk = walk_prepared_buy(&mut authed.tx, &prepared, gate_ms, offset);
    println!(
        "burst sat={} hard_fail={} attempts={}",
        walk.sat,
        walk.hard_fail,
        walk.attempts.len()
    );
    for a in &walk.attempts {
        println!(
            "  W{} offset_ms={} ok={} msg_len={} ttfb_ms={:?} total_ms={:?}",
            a.window_index,
            a.offset_ms,
            a.ok,
            a.message.len(),
            a.ttfb_ms,
            a.total_ms
        );
    }
    if walk.sat {
        if let Some(shot) = sit_shot_from_walk(&walk) {
            if let Err(e) = report_w1_sit(
                &mut authed.tx,
                &auth_http,
                &base_url,
                &shot,
                &params,
                &report_meta,
                Duration::from_secs(W1_ORDER_SETTLE_S),
                Path::new("/tmp"),
            ) {
                eprintln!("WARN fire report: {e}");
            }
        }
    }
    Ok(())
}

fn cmd_order_history(
    token_cache: PathBuf,
    base_url: String,
    page: u32,
    page_size: u32,
    sort_dir: Option<i32>,
    out: PathBuf,
) -> Result<(), String> {
    let mut authed = acquire_authed(false, token_cache, None)?;
    let cookie = cookie_opt(&authed.auth, authed.cookies_in_jar);
    let (status, text) = sarkhati_fire_engine::account::fetch_order_history(
        &mut authed.tx,
        &authed.auth.access_token,
        cookie.as_deref(),
        &base_url,
        page,
        page_size,
        sort_dir,
    )
    .map_err(|e| e.to_string())?;
    std::fs::write(&out, &text).map_err(|e| format!("write {}: {e}", out.display()))?;
    println!("order-history status={status} bytes={} out={}", text.len(), out.display());
    Ok(())
}

fn cmd_account(
    token_cache: PathBuf,
    do_login: bool,
    env_file: Option<PathBuf>,
    base_url: String,
) -> Result<(), String> {
    let mut authed = match acquire_authed(do_login, token_cache.clone(), env_file.clone()) {
        Ok(a) => a,
        Err(e) if !do_login && e.contains("expired") => {
            eprintln!("{e}");
            eprintln!("session expired — PKCE login then account");
            acquire_authed(true, token_cache, env_file)?
        }
        Err(e) => return Err(e),
    };
    let cookie = cookie_opt(&authed.auth, authed.cookies_in_jar);
    let now_ms = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0);
    let hours_left = if authed.auth.expires_at > now_ms {
        (authed.auth.expires_at - now_ms) as f64 / 3_600_000.0
    } else {
        0.0
    };
    println!(
        "session source={} cookie_n={} jar={} token_hours_left={:.1}",
        authed.source,
        authed.auth.cookies.len(),
        authed.cookies_in_jar,
        hours_left
    );
    let snap = fetch_account_snapshot(
        &mut authed.tx,
        &authed.auth.access_token,
        cookie.as_deref(),
        &base_url,
    )
    .map_err(|e| e.to_string())?;
    print_snapshot(&snap);
    Ok(())
}

fn cmd_warm_probe(
    base_url: String,
    warm_path: String,
    clock_path: Option<String>,
    token_cache: PathBuf,
    conns: Option<usize>,
    duration_s: u64,
    interval_ms: u64,
    keepalive_ms: u64,
    idle_test: bool,
    burst: bool,
    spacing_us: u64,
    burst_ms: u64,
    ntp: bool,
    samples: u64,
    spacing_ms: u64,
    report: PathBuf,
) -> Result<(), String> {
    let loopback = base_url.contains("127.0.0.1")
        || base_url.contains("localhost")
        || base_url.contains("[::1]");
    let (bearer, extra_headers) = if token_cache.is_file() {
        let auth = load_token(&token_cache)?;
        (
            Some(auth.access_token),
            vec![
                ("Origin".into(), auth.origin),
                ("Referer".into(), auth.referer),
            ],
        )
    } else if loopback {
        (None, Vec::new())
    } else {
        return Err(format!(
            "token-cache {} missing",
            token_cache.display()
        ));
    };
    println!(
        "warm-probe host_set=true token_loaded={} warm_path_len={} idle_test={idle_test}",
        bearer.is_some(),
        warm_path.len()
    );
    let rt = tokio::runtime::Runtime::new().map_err(|e| e.to_string())?;
    rt.block_on(run_warm_probe(WarmProbeOpts {
        base_url,
        warm_path,
        clock_path,
        bearer,
        extra_headers,
        conns,
        duration_s,
        interval_ms,
        keepalive_ms,
        idle_test,
        burst,
        spacing_us,
        burst_ms,
        ntp,
        ntp_samples: samples.max(1) as usize,
        ntp_spacing_ms: spacing_ms,
        report_path: report,
        roots: Roots::Native,
    }))?;
    Ok(())
}

fn cmd_sense(
    base_url: String,
    token_cache: PathBuf,
    paths: Vec<String>,
    spacing_ms: u64,
    duration_s: u64,
    start_unix_ms: Option<i64>,
    conns: Option<usize>,
    max_in_flight: usize,
    bodies: bool,
    out: PathBuf,
) -> Result<(), String> {
    let paths = paths
        .iter()
        .map(|p| parse_sense_path(p))
        .collect::<Result<Vec<_>, _>>()?;
    let loopback = base_url.contains("127.0.0.1")
        || base_url.contains("localhost")
        || base_url.contains("[::1]");
    let (bearer, extra_headers) = if token_cache.is_file() {
        let auth = load_token(&token_cache)?;
        (
            Some(auth.access_token),
            vec![
                ("Origin".into(), auth.origin),
                ("Referer".into(), auth.referer),
            ],
        )
    } else if loopback {
        (None, Vec::new())
    } else {
        return Err(format!("token-cache {} missing", token_cache.display()));
    };
    let rt = tokio::runtime::Runtime::new().map_err(|e| e.to_string())?;
    rt.block_on(run_sense(SenseOpts {
        base_url,
        bearer,
        extra_headers,
        paths,
        spacing_ms,
        start_unix_ms,
        duration_s,
        conns,
        max_in_flight,
        bodies,
        out,
        roots: Roots::Native,
    }))?;
    Ok(())
}

fn resolve_names(
    symbol: Option<String>,
    isin: Option<String>,
    dry_run: bool,
    loopback: bool,
) -> Result<(String, String), String> {
    let symbol = symbol.filter(|s| !s.trim().is_empty());
    let isin = isin.filter(|s| !s.trim().is_empty());
    match (symbol, isin) {
        (Some(symbol), Some(isin)) => Ok((symbol, isin)),
        _ if dry_run && loopback => Ok(("فخوز".into(), "IRO1FKHZ0001".into())),
        _ => Err("--isin and --symbol are required for a live run".into()),
    }
}

fn host_is_loopback(base_url: &str) -> bool {
    base_url.contains("127.0.0.1")
        || base_url.contains("localhost")
        || base_url.contains("[::1]")
}

fn print_size_modes(
    isin: String,
    symbol: String,
    token_cache: PathBuf,
    base_url: String,
    reserve_pct: f64,
    orders: Option<u64>,
    qty_each: Option<u64>,
) -> Result<(), String> {
    use sarkhati_fire_engine::buy::{plan_equal_orders, print_order_plan, DEFAULT_COMMISSION};
    use sarkhati_fire_engine::{fetch_buying_power_rials, fetch_symbol_info};
    let mut authed = acquire_authed(false, token_cache, None)?;
    let cookie = cookie_opt(&authed.auth, authed.cookies_in_jar);
    let buying_power = fetch_buying_power_rials(
        &mut authed.tx,
        &authed.auth.access_token,
        cookie.as_deref(),
        &base_url,
    )
    .map_err(|e| e.to_string())?;
    let info = fetch_symbol_info(&mut authed.tx, &authed.auth, &isin, &base_url)
        .map_err(|e| e.to_string())?;
    let price = info.high_allowed_price as i64;
    let max_qty = info.max_valid_buy_volume;
    // CLI --symbol wins over OMS (OMS often appends board digit, e.g. فنقره1).
    let symbol_name = if symbol.is_empty() {
        info.symbol_name
    } else {
        symbol
    };
    println!(
        "size isin={isin} symbol={symbol_name} buying_power={buying_power} price={price} max_qty={max_qty}"
    );
    let specs = [
        ("auto", None, None),
        ("orders", Some(orders.unwrap_or(2)), None),
        ("qty-each", None, Some(qty_each.unwrap_or(max_qty))),
    ];
    for (label, n, q) in specs {
        match plan_equal_orders(
            buying_power,
            price,
            max_qty,
            reserve_pct,
            n,
            q,
            DEFAULT_COMMISSION,
        ) {
            Ok(mut plan) => {
                plan.isin.clone_from(&isin);
                plan.symbol_name.clone_from(&symbol_name);
                print_order_plan(label, &plan);
            }
            Err(err) => println!("{label} refused: {err}"),
        }
    }
    if orders.is_some() && qty_each.is_some() {
        match plan_equal_orders(
            buying_power,
            price,
            max_qty,
            reserve_pct,
            orders,
            qty_each,
            DEFAULT_COMMISSION,
        ) {
            Ok(mut plan) => {
                plan.isin = isin;
                plan.symbol_name = symbol_name;
                print_order_plan("orders+qty-each", &plan);
            }
            Err(err) => println!("orders+qty-each refused: {err}"),
        }
    }
    Ok(())
}

fn log_active_base_schedule(
    tag: &str,
    burst_start: &str,
    burst_end: &str,
    spacing_ms: i64,
    max_shots: u64,
    gate: &str,
    key_index: Option<u64>,
) {
    let Ok(start) = tehran_hms_to_server_ms(burst_start, 0.0, None) else {
        return;
    };
    let Ok(end) = tehran_hms_to_server_ms(burst_end, 0.0, None) else {
        return;
    };
    let Ok(gate_ms) = tehran_hms_to_server_ms(gate, 0.0, None) else {
        return;
    };
    if spacing_ms <= 0 {
        return;
    }
    let mut index = 0u64;
    while index < max_shots {
        let scheduled = start.saturating_add(index as i64 * spacing_ms);
        if scheduled >= end {
            break;
        }
        let rel = scheduled - gate_ms;
        let role = match key_index {
            Some(key) if index < key => "probe",
            Some(key) if index == key => "key",
            Some(_) => "safety",
            None => "grid",
        };
        eprintln!(
            "{tag} schedule index={index} role={role} rel_ms={rel} abs_ms={scheduled} ({})",
            format_tehran_millis(scheduled)
        );
        index += 1;
    }
}

fn prepare_leg_fire(
    leg_args: &[String],
    leg_mode: Option<&str>,
    min_order_rials: u64,
    has_symbol: bool,
    has_isin: bool,
    has_price: bool,
    has_qty_each: bool,
    orders: Option<u64>,
    hold_inflight: bool,
    hold_max_ms: u64,
    adaptive: Option<&str>,
    has_peer_dir: bool,
    has_key_index: bool,
    has_adaptive_target: bool,
    adaptive_model: &str,
    has_adaptive_params: bool,
    has_adaptive_prior: bool,
    offhours: bool,
) -> Result<Option<LegFire>, String> {
    if leg_args.is_empty() {
        if leg_mode.is_some() {
            return Err("--leg-mode requires --leg".into());
        }
        if hold_inflight {
            return Err("--leg-hold-inflight requires --leg".into());
        }
        return Ok(None);
    }
    if has_symbol || has_isin {
        return Err(
            "--isin and --symbol cannot be combined with --leg; put each symbol on --leg ISIN:symbol:qty"
                .into(),
        );
    }
    if has_qty_each {
        return Err(
            "--qty-each cannot be combined with --leg; the quantity is the third field of --leg"
                .into(),
        );
    }
    if has_price {
        return Err(
            "--price cannot be combined with --leg; each leg is priced at that symbol's highAllowedPrice"
                .into(),
        );
    }
    if offhours {
        return Err("--leg is only supported on the barrage path, not --offhours-probe".into());
    }
    if adaptive.is_some() {
        return Err("--adaptive cannot be combined with --leg".into());
    }
    if has_peer_dir {
        return Err("--peer-dir cannot be combined with --leg".into());
    }
    if has_key_index {
        return Err("--key-index cannot be combined with --leg".into());
    }
    if has_adaptive_target {
        return Err("--adaptive-target-ms cannot be combined with --leg".into());
    }
    if has_adaptive_params {
        return Err("--adaptive-params cannot be combined with --leg".into());
    }
    if has_adaptive_prior {
        return Err("--adaptive-prior cannot be combined with --leg".into());
    }
    if adaptive_model != "linear" {
        return Err("--adaptive-model cannot be combined with --leg".into());
    }
    let orders = match orders {
        None | Some(1) => 1,
        Some(n) => {
            return Err(format!(
                "--orders {n} is refused with --leg. This path sends one order per active leg per deadline and stops that leg on its first ok; pass --orders 1"
            ));
        }
    };
    let specs = parse_legs(leg_args)?;
    let mode = match leg_mode {
        None => LegMode::All,
        Some(text) => LegMode::parse(text)?,
    };
    Ok(Some(LegFire {
        specs,
        mode,
        min_order_rials,
        orders,
        hold_inflight,
        hold_max_ms,
    }))
}

fn cmd_barrage(
    symbol: Option<String>,
    isin: Option<String>,
    price: Option<i64>,
    qty: Option<i64>,
    token_cache: PathBuf,
    dry_run: bool,
    confirm: bool,
    base_url: String,
    conns: usize,
    burst_start: String,
    burst_end: String,
    spacing_ms: i64,
    max_shots: u64,
    warm_ahead_ms: i64,
    ntp_ahead_ms: i64,
    ready_ahead_ms: i64,
    keepalive_ms: u64,
    samples: u64,
    ntp_spacing_ms: u64,
    warm_path: String,
    offhours_probe: bool,
    probe_duration_ms: i64,
    report: Option<PathBuf>,
    reserve_pct: f64,
    orders: Option<u64>,
    qty_each: Option<u64>,
    max_sits: Option<u64>,
    gate_only: bool,
    print_size: bool,
    allow_late: bool,
    max_consecutive_unknown: u64,
    detach_writes: bool,
    pin_scheduler_core: Option<usize>,
    io_core: Option<usize>,
    late_limit_ms: u64,
    scheduler_fifo: Option<u8>,
    io_cpus: Option<String>,
    pump: String,
    min_live_conns: Option<usize>,
    spare_conns: usize,
    max_inflight: usize,
    stall_ms: u64,
    adaptive: Option<String>,
    adaptive_target_ms: Option<f64>,
    adaptive_model: String,
    adaptive_params: Option<PathBuf>,
    adaptive_prior: Option<PathBuf>,
    peer_dir: Option<PathBuf>,
    account_prefix: Option<String>,
    key_index: Option<u64>,
    gate: String,
    env_file: Option<PathBuf>,
    offset_ms: Option<f64>,
    headers_file: Option<PathBuf>,
    read_delay_ms: u64,
    rank_after_ms: u64,
    leg_args: Vec<String>,
    leg_mode: Option<String>,
    min_order_rials: u64,
    leg_hold_inflight: bool,
    leg_hold_max_ms: u64,
) -> Result<(), String> {
    eprintln!("engine_build={}", engine_build());
    // Fail-fast on a bad override before any network or size probe.
    let forced_offset = forced_offset_from_env(offset_ms, env_file.as_deref())?;
    if qty.is_some() {
        return Err(
            "barrage quantity is the equal split of buying power; drop --qty".into(),
        );
    }
    let leg_fire = prepare_leg_fire(
        &leg_args,
        leg_mode.as_deref(),
        min_order_rials,
        symbol.is_some(),
        isin.is_some(),
        price.is_some(),
        qty_each.is_some(),
        orders,
        leg_hold_inflight,
        leg_hold_max_ms,
        adaptive.as_deref(),
        peer_dir.is_some(),
        key_index.is_some(),
        adaptive_target_ms.is_some(),
        &adaptive_model,
        adaptive_params.is_some(),
        adaptive_prior.is_some(),
        offhours_probe || gate_only,
    )?;
    let adaptive_mode = match adaptive.as_deref() {
        None => AdaptiveMode::Off,
        Some(s) => s.parse::<AdaptiveMode>()?,
    };
    let adaptive_model = adaptive_model.parse::<AdaptiveModel>()?;
    let target_ms = match adaptive_target_ms {
        Some(v) if v.is_finite() => v,
        Some(_) => return Err("--adaptive-target-ms must be finite".into()),
        None => adapt_target_ms(),
    };
    let calibrated = if adaptive_model == AdaptiveModel::Calibrated {
        let Some(path) = adaptive_params.as_ref() else {
            return Err("--adaptive-model calibrated needs --adaptive-params".into());
        };
        if adaptive_mode == AdaptiveMode::Off {
            return Err("--adaptive-model calibrated needs --adaptive shadow or --adaptive active".into());
        }
        let (coeffs, sha) = load_calibrated_params(path)?;
        eprintln!(
            "ADAPT_MODEL model=calibrated target_ms={target_ms} params={} sha256={sha} a={} b={} c={}",
            path.display(),
            coeffs.a,
            coeffs.b,
            coeffs.c,
        );
        Some(coeffs)
    } else {
        if adaptive_mode != AdaptiveMode::Off {
            eprintln!("ADAPT_MODEL model=linear target_ms={target_ms}");
        }
        None
    };
    if peer_dir.is_some() && adaptive_mode == AdaptiveMode::Off {
        return Err("--peer-dir needs --adaptive shadow or --adaptive active".into());
    }
    if key_index.is_some() && adaptive_mode == AdaptiveMode::Off {
        return Err("--key-index needs --adaptive shadow or --adaptive active".into());
    }
    let jump = match adaptive_params.as_ref() {
        Some(path) => load_jump_j(path)?,
        None => None,
    };
    let prior = match adaptive_prior.as_ref() {
        Some(path) => load_prior_file(path)?,
        None => None,
    };
    if adaptive_mode != AdaptiveMode::Off {
        match &jump {
            Some((j, sha)) => eprintln!("ADAPT_PARAMS sha256={sha} J={j}"),
            None => eprintln!("ADAPT_PARAMS sha256=none"),
        }
        match &prior {
            Some(prior) => eprintln!(
                "ADAPT_PRIOR sha256={} W_star_hat={}",
                prior.sha256, prior.w_star_hat
            ),
            None => eprintln!("ADAPT_PRIOR sha256=none"),
        }
    }
    if adaptive_mode == AdaptiveMode::Active {
        eprintln!(
            "ADAPT_ACTIVE armed base_key={ACTIVE_BASE_KEY_MS} clamp={ACTIVE_CLAMP_MIN_MS}..={ACTIVE_CLAMP_MAX_MS} fallback={ACTIVE_BASE_KEY_MS} key_index={}",
            key_index
                .map(|k| k.to_string())
                .unwrap_or_else(|| "last".into())
        );
        log_active_base_schedule(
            "ADAPT_ACTIVE",
            &burst_start,
            &burst_end,
            spacing_ms,
            max_shots,
            &gate,
            key_index,
        );
    } else if adaptive_mode == AdaptiveMode::Shadow {
        log_active_base_schedule(
            "ADAPT_SHADOW",
            &burst_start,
            &burst_end,
            spacing_ms,
            max_shots,
            &gate,
            key_index,
        );
    }
    if gate_only && !offhours_probe {
        return Err("--gate-only requires --offhours-probe".into());
    }
    let loopback = host_is_loopback(&base_url);
    let (symbol, isin) = if leg_fire.is_some() {
        (String::new(), String::new())
    } else {
        resolve_names(symbol, isin, dry_run, loopback)?
    };
    if print_size {
        if leg_fire.is_some() {
            return Err("--print-size cannot be combined with --leg".into());
        }
        return print_size_modes(
            isin,
            symbol,
            token_cache,
            base_url,
            reserve_pct,
            orders,
            qty_each,
        );
    }
    if offhours_probe {
        if dry_run {
            return Err("off-hours probe sends orders; it is not a dry run".into());
        }
        if !confirm {
            return Err("off-hours probe needs --confirm".into());
        }
    } else if dry_run {
        if !loopback {
            return Err("dry-run barrage is limited to loopback".into());
        }
    } else if !confirm {
        return Err("pass --dry-run or --confirm".into());
    }
    let (token, origin, referer) = if token_cache.is_file() {
        let auth = load_token(&token_cache)?;
        (auth.access_token, auth.origin, auth.referer)
    } else if loopback {
        (
            "lab".into(),
            sarkhati_fire_engine::DEFAULT_ORIGIN.into(),
            sarkhati_fire_engine::DEFAULT_REFERER.into(),
        )
    } else {
        return Err(format!("token-cache {} missing", token_cache.display()));
    };
    let split = SplitOpts {
        measure: true,
        reserve: reserve_pct,
        orders,
        qty_each,
        max_sits,
        n_orders: 1,
        isin: isin.clone(),
        symbol_name: symbol.clone(),
        origin: origin.clone(),
        referer: referer.clone(),
        price_override: price,
    };
    let mut prepared = prepare_lab_buy_from_session(
        &base_url,
        &token,
        &sarkhati_fire_engine::BuyFields {
            isin,
            symbol_name: symbol,
            price: price.unwrap_or(1),
            quantity: 1,
        },
        None,
        &origin,
        &referer,
    );
    let mut extra_headers = vec![
        ("Origin".into(), origin),
        ("Referer".into(), referer),
    ];
    if let Some(path) = &headers_file {
        let loaded = sarkhati_fire_engine::accounts::load_headers_file(path)?;
        let pairs = sarkhati_fire_engine::accounts::header_pairs(&loaded);
        eprintln!(
            "{}",
            sarkhati_fire_engine::accounts::header_log_line(Some(&loaded))
        );
        extra_headers.extend(pairs.iter().cloned());
        prepared.headers.extend(pairs);
    } else if account_prefix.is_some() {
        eprintln!(
            "{}",
            sarkhati_fire_engine::accounts::header_log_line(None)
        );
    }
    let cores = sarkhati_fire_engine::barrage::scheduler_core_count();
    if let Some(core) = pin_scheduler_core {
        if core >= cores {
            return Err(format!(
                "--pin-scheduler-core {core} is outside 0..{cores} ({cores} cores)"
            ));
        }
    }
    if let Some(core) = io_core {
        if core >= cores {
            return Err(format!("--io-core {core} is outside 0..{cores} ({cores} cores)"));
        }
        if pin_scheduler_core == Some(core) {
            return Err(format!(
                "--io-core {core} is the scheduler's core; give the runtime a different one"
            ));
        }
    }
    let pump_mode = sarkhati_fire_engine::barrage::PumpMode::parse(&pump)?;
    let io_set = if let Some(spec) = io_cpus.as_deref() {
        let cpus = sarkhati_fire_engine::barrage::parse_cpu_list(spec, cores)?;
        if let Some(pin) = pin_scheduler_core {
            if cpus.contains(&pin) {
                return Err(format!(
                    "--io-cpus includes {pin}, the scheduler's core; give the runtime a different set"
                ));
            }
        }
        Some(cpus)
    } else {
        io_core.map(|core| vec![core])
    };
    let io_cpus_label = match &io_set {
        Some(cpus) => sarkhati_fire_engine::barrage::format_cpu_list(cpus),
        None => "off".into(),
    };
    let io_core_label = match io_core {
        Some(core) => core.to_string(),
        None => match &io_cpus {
            Some(spec) => spec.clone(),
            None => "off".into(),
        },
    };
    eprintln!(
        "scheduler_cores={cores} pin_scheduler_core={} io_core={io_core_label} io_cpus={io_cpus_label}",
        match pin_scheduler_core {
            Some(core) => core.to_string(),
            None => "off".into(),
        },
    );
    if pin_scheduler_core.is_some() && io_set.is_none() {
        // Without a dedicated io cpu the scheduler sleeps between shots; on this
        // guest an idle cpu has woken 3–7 ms late and dropped shots (LATE_LIMIT 1 ms).
        eprintln!(
            "WARN pin-scheduler-core without --io-core: scheduler will sleep between shots; missed shots are likely"
        );
    }
    // Pin this thread before the runtime exists. Workers are launched from it
    // (and from on_thread_start, which also covers the blocking pool), so they
    // inherit the IO set. The scheduler thread pins itself off that set later.
    let rt = match io_set {
        Some(cpus) => {
            sarkhati_fire_engine::barrage::pin_current_thread_cpus(&cpus)?;
            // Only when the scheduler is pinned somewhere else does it have a cpu to itself.
            sarkhati_fire_engine::barrage::scheduler_owns_cpu(pin_scheduler_core.is_some());
            let hook = cpus.clone();
            tokio::runtime::Builder::new_multi_thread()
                .worker_threads(1)
                .enable_all()
                .on_thread_start(move || {
                    if let Err(err) =
                        sarkhati_fire_engine::barrage::pin_current_thread_cpus(&hook)
                    {
                        let label = if hook.len() == 1 { "io core" } else { "io cpus" };
                        eprintln!("WARN {label}: {err}");
                    }
                })
                .build()
        }
        None => tokio::runtime::Runtime::new(),
    }
    .map_err(|e| e.to_string())?;
    let value = if offhours_probe {
        rt.block_on(run_offhours_probe(OffhoursConfig {
            base_url,
            warm_path,
            bearer: Some(token),
            extra_headers,
            conns,
            keepalive_ms,
            roots: Roots::Native,
            prepared,
            spacing_ms,
            probe_duration_ms,
            max_shots,
            skip_window_check: false,
            gate_only,
            split: split.clone(),
            allow_late,
            max_consecutive_unknown,
            pin_scheduler_core,
            min_live_conns,
            spare_conns,
            max_inflight,
            stall_ms,
            forced_offset,
        }))?
    } else {
        let (warm_ahead_ms, ntp_ahead_ms, ready_ahead_ms, ntp_samples, ntp_spacing_ms) =
            if dry_run {
                dry_run_leads(
                    warm_ahead_ms,
                    ntp_ahead_ms,
                    ready_ahead_ms,
                    samples,
                    ntp_spacing_ms,
                )
            } else {
                (
                    warm_ahead_ms,
                    ntp_ahead_ms,
                    ready_ahead_ms,
                    samples.max(1) as usize,
                    ntp_spacing_ms,
                )
            };
        let spacing_ms = if dry_run && spacing_ms == 1 { 10 } else { spacing_ms };
        let start = tehran_hms_to_server_ms(&burst_start, 0.0, None).map_err(|e| e.to_string())?;
        let end = tehran_hms_to_server_ms(&burst_end, 0.0, None).map_err(|e| e.to_string())?;
        eprintln!(
            "burst_start {burst_start} = {start} ({})",
            format_tehran_millis(start)
        );
        eprintln!(
            "burst_end {burst_end} = {end} ({})",
            format_tehran_millis(end)
        );
        let adaptive = if adaptive_mode == AdaptiveMode::Off {
            None
        } else {
            let gate_ms = tehran_hms_to_server_ms(&gate, 0.0, None).map_err(|e| e.to_string())?;
            let prefix = account_prefix
                .filter(|p| !p.trim().is_empty())
                .unwrap_or_else(|| account_prefix_from_token_cache(&token_cache));
            let last = last_grid_index(start, end, spacing_ms, max_shots);
            let key_shot = match key_index {
                Some(k) => Some(validate_key_index(k, last)?),
                None => last,
            };
            Some(AdaptiveOpts {
                mode: adaptive_mode,
                gate_ms,
                peer_dir,
                account_prefix: prefix,
                key_shot,
                target_ms,
                model: adaptive_model,
                coeffs: calibrated,
                jump_j: jump.as_ref().map(|(j, _)| *j),
                params_sha256: jump.as_ref().map(|(_, sha)| sha.clone()),
                prior_w: prior.as_ref().map(|p| p.w_star_hat),
                prior_sha256: prior.as_ref().map(|p| p.sha256.clone()),
                prior_interval80: prior.as_ref().map(|p| p.interval80.clone()),
                shot_clock: None,
            })
        };
        let cfg = BarrageConfig {
            base_url,
            warm_path,
            bearer: Some(token),
            extra_headers,
            conns,
            keepalive_ms,
            roots: Roots::Native,
            prepared,
            burst_start_ms: start,
            burst_end_ms: end,
            spacing_ms,
            max_shots,
            warm_ahead_ms,
            ntp_ahead_ms,
            ready_ahead_ms,
            ntp_samples,
            ntp_spacing_ms,
            skip_ntp: false,
            fixed_offset_ms: 0.0,
            split,
            allow_late,
            max_consecutive_unknown,
            detach_writes,
            pin_scheduler_core,
            min_live_conns,
            spare_conns,
            max_inflight,
            stall_ms,
            adaptive,
            forced_offset,
            read_delay_ms,
            late_rank: Some(sarkhati_fire_engine::barrage::LateRank {
                after_ms: rank_after_ms,
                early_report: report.clone(),
            }),
            late_limit: sarkhati_fire_engine::barrage::effective_late_limit(
                std::time::Duration::from_millis(late_limit_ms),
                spacing_ms,
            ),
            scheduler_fifo: scheduler_fifo.map(i32::from),
            pump: pump_mode,
            io_cpus: io_cpus_label,
        };
        match leg_fire {
            Some(fire) => rt.block_on(run_barrage_legs(cfg, fire))?,
            None => rt.block_on(run_barrage(cfg))?,
        }
    };
    let text = serde_json::to_string_pretty(&value).map_err(|e| e.to_string())?;
    println!("{text}");
    if let Some(path) = report {
        std::fs::write(&path, text).map_err(|e| format!("report {}: {e}", path.display()))?;
    }
    Ok(())
}

fn run_accounts(
    dir: PathBuf,
    root_env: PathBuf,
    stagger_ms: i64,
    cores_per_account: u8,
    offset_ms: Option<f64>,
    burst_start: String,
    burst_end: String,
    parent_args: Vec<String>,
) -> Result<(), String> {
    use sarkhati_fire_engine::accounts::{
        abort_reason, child_fire_args, format_summary, now_unix_ms, pair_cores, plan_ids,
        recommend_abort,
        shift_clock, spawn_logged, sync_account_envs, tehran_today, token_state, wait_all,
        watch_logs, Running, DEFAULT_READ_GAP_MS, HOST_TAG,
    };
    if let Some(ms) = offset_ms {
        if ms != 0.0 {
            return Err(format!(
                "--accounts-dir keeps the scheduling offset at 0; --offset-ms {ms} is refused"
            ));
        }
    }
    let today = tehran_today();
    let ids = sync_account_envs(&root_env, &dir)?;
    let (mut slots, mut cores_why) = plan_ids(&dir, ids, stagger_ms, DEFAULT_READ_GAP_MS, &today)?;
    if cores_per_account == 2 {
        cores_why = pair_cores(&mut slots)?;
    }
    eprintln!("cores {cores_why}");
    eprintln!("host={HOST_TAG} accounts={}", slots.len());
    let mut rows = Vec::new();
    let mut shifted = Vec::new();
    for slot in &slots {
        let (start, date) = shift_clock(&burst_start, slot.shift_ms)?;
        let (end, _) = shift_clock(&burst_end, slot.shift_ms)?;
        let row = sarkhati_fire_engine::accounts::Summary {
            id: slot.id.clone(),
            core: slot.core,
            io_core: slot.io_core,
            burst_start: start.clone(),
            date: date.clone(),
            offset_source: "forced".into(),
            shift_ms: slot.shift_ms,
            token: token_state(&slot.token_cache, now_unix_ms()).into(),
        };
        println!("{}", format_summary(&row));
        rows.push(row);
        shifted.push((start, end));
    }
    if let Some(why) = abort_reason(&rows, &today) {
        return Err(format!("abort before spawn: {why}"));
    }
    sarkhati_fire_engine::accounts::install_forwarder();
    let bin = std::env::current_exe().map_err(|e| format!("current exe: {e}"))?;
    let mut running = Vec::new();
    for (slot, (start, end)) in slots.iter().zip(shifted.iter()) {
        let mut argv = vec![bin.display().to_string(), "fire".into()];
        argv.extend(child_fire_args(&parent_args, slot, start, end));
        match spawn_logged(&slot.id, &argv, &slot.log_path, slot.core, slot.io_core) {
            Ok(child) => running.push(Running {
                id: slot.id.clone(),
                child,
                log_path: slot.log_path.clone(),
            }),
            Err(err) => {
                eprintln!("WARN spawn {}: {err}", slot.id);
            }
        }
    }
    let paths: Vec<_> = running
        .iter()
        .map(|r| (r.id.clone(), r.log_path.clone()))
        .collect();
    let burst_ms = sarkhati_fire_engine::tehran_hms_to_server_ms(&burst_start, 0.0, None)
        .map_err(|e| e.to_string())?;
    let now = now_unix_ms() as i64;
    let wait_ms = (burst_ms - 1_500 - now).max(1_000) as u64;
    let seen = watch_logs(&paths, std::time::Duration::from_millis(wait_ms));
    for (id, clock, burst) in &seen {
        println!("-- {id}");
        match clock {
            Some(line) => println!("  child {line}"),
            None => println!("  child CLOCK offset barrage: missing"),
        }
        match burst {
            Some(line) => println!("  child {line}"),
            None => println!("  child burst_start missing"),
        }
        if recommend_abort(clock.as_deref()) {
            println!("ABORT-RECOMMENDED {id}");
        }
    }
    let codes = wait_all(running);
    sarkhati_fire_engine::accounts::restore_default_signals();
    let failed: Vec<_> = codes.iter().filter(|(_, c)| *c != 0).cloned().collect();
    if failed.is_empty() {
        Ok(())
    } else {
        Err(format!(
            "account children exited non-zero: {}",
            failed
                .iter()
                .map(|(id, c)| format!("{id}={c}"))
                .collect::<Vec<_>>()
                .join(" ")
        ))
    }
}

fn main() -> ExitCode {
    let cli = Cli::parse();
    let result = match cli.cmd {
        Cmd::Login {
            env_file,
            token_only,
            save,
            token_cache,
            accounts_dir,
        } => match accounts_dir {
            Some(dir) => {
                cmd_login_accounts(dir, env_file.unwrap_or_else(|| PathBuf::from(".env")))
            }
            None => cmd_login(env_file, token_only, save, token_cache),
        },
        Cmd::Sync {
            accounts_dir,
            env_file,
        } => cmd_sync(
            accounts_dir,
            env_file.unwrap_or_else(|| PathBuf::from(".env")),
        ),
        Cmd::Probe {
            token_cache,
            login,
            env_file,
            samples,
            base_url,
            pause_ms,
            offset_ms,
        } => cmd_probe(
            token_cache,
            login,
            env_file,
            samples,
            base_url,
            pause_ms,
            offset_ms,
        ),
        Cmd::Fire {
            symbol,
            isin,
            price,
            qty,
            gate,
            token_cache,
            login,
            env_file,
            pre_queue_ms,
            cadence_ahead_ms,
            cadence_interval_ms,
            dry_run,
            confirm,
            force,
            base_url,
            probe_samples,
            legacy_fire,
            conns,
            burst_start,
            burst_end,
            spacing_ms,
            max_shots,
            warm_ahead_ms,
            ntp_ahead_ms,
            ready_ahead_ms,
            keepalive_ms,
            samples,
            ntp_spacing_ms,
            warm_path,
            offhours_probe,
            probe_duration_ms,
            report,
            reserve_pct,
            orders,
            qty_each,
            max_sits,
            gate_only,
            print_size,
            allow_late,
            max_consecutive_unknown,
            detach_writes,
            pin_scheduler_core,
            io_core,
            late_limit_ms,
            scheduler_fifo,
            io_cpus,
            pump,
            min_live_conns,
            spare_conns,
            max_inflight,
            stall_ms,
            adaptive,
            adaptive_target_ms,
            adaptive_model,
            adaptive_params,
            adaptive_prior,
            peer_dir,
            account_prefix,
            key_index,
            offset_ms,
            accounts_dir,
            headers_file,
            key_stagger_ms,
            cores_per_account,
            read_delay_ms,
            rank_after_ms,
            leg,
            leg_mode,
            min_order_rials,
            leg_hold_inflight,
            leg_hold_max_ms,
        } => {
            if let Some(dir) = accounts_dir {
                run_accounts(
                    dir,
                    env_file.unwrap_or_else(|| PathBuf::from(".env")),
                    key_stagger_ms,
                    cores_per_account,
                    offset_ms,
                    burst_start,
                    burst_end,
                    std::env::args().collect(),
                )
            } else if legacy_fire {
                if !leg.is_empty() {
                    Err("--leg is not supported with --legacy-fire".into())
                } else {
                if adaptive.is_some() || peer_dir.is_some() || key_index.is_some() {
                    eprintln!("note: --adaptive/--peer-dir/--key-index apply to the barrage; --legacy-fire ignores them");
                }
                cmd_fire(
                    symbol,
                    isin,
                    price,
                    qty,
                    gate,
                    token_cache,
                    login,
                    env_file,
                    pre_queue_ms,
                    cadence_ahead_ms,
                    cadence_interval_ms,
                    dry_run,
                    confirm,
                    force,
                    base_url,
                    probe_samples,
                    offset_ms,
                )
                }
            } else {
                cmd_barrage(
                    symbol,
                    isin,
                    price,
                    qty,
                    token_cache,
                    dry_run,
                    confirm,
                    base_url,
                    conns,
                    burst_start,
                    burst_end,
                    spacing_ms,
                    max_shots,
                    warm_ahead_ms,
                    ntp_ahead_ms,
                    ready_ahead_ms,
                    keepalive_ms,
                    samples,
                    ntp_spacing_ms,
                    warm_path,
                    offhours_probe,
                    probe_duration_ms,
                    report,
                    reserve_pct,
                    orders,
                    qty_each,
                    max_sits,
                    gate_only,
                    print_size,
                    allow_late,
                    max_consecutive_unknown,
                    detach_writes,
                    pin_scheduler_core,
                    io_core,
                    late_limit_ms,
                    scheduler_fifo,
                    io_cpus,
                    pump,
                    min_live_conns,
                    spare_conns,
                    max_inflight,
                    stall_ms,
                    adaptive,
                    adaptive_target_ms,
                    adaptive_model,
                    adaptive_params,
                    adaptive_prior,
                    peer_dir,
                    account_prefix,
                    key_index,
                    gate,
                    env_file,
                    offset_ms,
                    headers_file,
                    read_delay_ms,
                    rank_after_ms,
                    leg,
                    leg_mode,
                    min_order_rials,
                    leg_hold_inflight,
                    leg_hold_max_ms,
                )
            }
        }
        Cmd::Buy {
            token_cache,
            login,
            env_file,
            symbol,
            isin,
            price,
            qty,
            delay_s,
            confirm,
            base_url,
        } => cmd_buy(
            token_cache,
            login,
            env_file,
            symbol,
            isin,
            price,
            qty,
            delay_s,
            confirm,
            base_url,
        ),
        Cmd::Account {
            token_cache,
            login,
            env_file,
            base_url,
        } => cmd_account(token_cache, login, env_file, base_url),
        Cmd::OrderHistory {
            token_cache,
            base_url,
            page,
            page_size,
            sort_dir,
            out,
        } => cmd_order_history(token_cache, base_url, page, page_size, sort_dir, out),
        Cmd::Chrony => {
            print_chrony_status(&refresh_chrony_clock());
            Ok(())
        }
        Cmd::Sense {
            base_url,
            token_cache,
            paths,
            spacing_ms,
            duration_s,
            start_unix_ms,
            conns,
            max_in_flight,
            bodies,
            out,
        } => cmd_sense(
            base_url,
            token_cache,
            paths,
            spacing_ms,
            duration_s,
            start_unix_ms,
            conns,
            max_in_flight,
            bodies,
            out,
        ),
        Cmd::WarmProbe {
            base_url,
            warm_path,
            clock_path,
            token_cache,
            conns,
            duration_s,
            interval_ms,
            keepalive_ms,
            idle_test,
            burst,
            spacing_us,
            burst_ms,
            ntp,
            samples,
            spacing_ms,
            report,
        } => cmd_warm_probe(
            base_url,
            warm_path,
            clock_path,
            token_cache,
            conns,
            duration_s,
            interval_ms,
            keepalive_ms,
            idle_test,
            burst,
            spacing_us,
            burst_ms,
            ntp,
            samples,
            spacing_ms,
            report,
        ),
    };
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("{e}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{resolve_names, Cli};
    use clap::Parser;

    fn parse(args: &[&str]) -> Result<Cli, clap::Error> {
        Cli::try_parse_from(args)
    }

    #[test]
    fn names_default_only_for_loopback_dry_run() {
        let (symbol, isin) = resolve_names(None, None, true, true).unwrap();
        assert_eq!(symbol, "فخوز");
        assert_eq!(isin, "IRO1FKHZ0001");
        let err = resolve_names(None, None, false, true).unwrap_err();
        assert!(err.contains("--isin and --symbol"));
        let err = resolve_names(None, None, true, false).unwrap_err();
        assert!(err.contains("--isin and --symbol"));
        let err = resolve_names(Some("فخوز".into()), None, false, false).unwrap_err();
        assert!(err.contains("--isin and --symbol"));
        let (symbol, isin) = resolve_names(
            Some("منجیل".into()),
            Some("IRO3MNJZ0001".into()),
            false,
            false,
        )
        .unwrap();
        assert_eq!(symbol, "منجیل");
        assert_eq!(isin, "IRO3MNJZ0001");
    }

    #[test]
    fn io_cpus_conflicts_with_io_core() {
        let err = parse(&[
            "sarkhati-fire-engine",
            "fire",
            "--io-core",
            "1",
            "--io-cpus",
            "2,3",
        ])
        .err()
        .expect("both io flags");
        let msg = err.to_string();
        assert!(
            msg.contains("cannot be used") || msg.contains("conflict"),
            "{msg}"
        );
    }

    #[test]
    fn late_limit_and_fifo_and_pump_ranges() {
        assert!(parse(&["sarkhati-fire-engine", "fire", "--late-limit-ms", "0"]).is_err());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--late-limit-ms", "101"]).is_err());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--late-limit-ms", "1"]).is_ok());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--late-limit-ms", "100"]).is_ok());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--scheduler-fifo", "0"]).is_err());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--scheduler-fifo", "100"]).is_err());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--scheduler-fifo", "1"]).is_ok());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--scheduler-fifo", "99"]).is_ok());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--pump", "spin"]).is_ok());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--pump", "block"]).is_ok());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--pump", "busy"]).is_err());
        assert!(parse(&["sarkhati-fire-engine", "fire", "--io-cpus", "0,1"]).is_ok());
    }
}

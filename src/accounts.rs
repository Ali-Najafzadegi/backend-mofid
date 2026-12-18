//! Several accounts on one host. Each account is its own process, pool, and core.
//! The parent does not open a connection. `--offset-ms 0` is always passed, so
//! scheduling uses the chrony clock with no measured compensation.

use crate::clock::{format_tehran_millis, tehran_hms_to_server_ms};
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use chrono::Utc;
use chrono_tz::Asia::Tehran;
use serde_json::Value;
use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicI32, AtomicUsize, Ordering};
use std::time::{Duration, Instant};

pub const DEFAULT_STAGGER_MS: i64 = 40;
pub const DEFAULT_READ_GAP_MS: u64 = 3_000;
pub const HOST_TAG: &str = "server2-asiatech";
/// Most account processes one parent starts. The signal forwarder keeps a fixed table.
pub const MAX_ACCOUNTS: usize = 32;

#[derive(Clone, Debug, Default)]
pub struct AccountHeaders {
    pub user_agent: Option<String>,
    pub send_user_agent: bool,
    pub accept_language: Option<String>,
    pub x_device_id: Option<String>,
    pub send_device_id: bool,
    pub extra: Vec<(String, String)>,
    pub send_extra: bool,
}

/// Headers actually added to a request. Accept-Language is never sent.
/// User-Agent and X-Device-Id stay off unless their send flags are true.
pub fn header_pairs(h: &AccountHeaders) -> Vec<(String, String)> {
    let mut out = Vec::new();
    if h.send_user_agent {
        if let Some(ua) = h.user_agent.as_ref().filter(|s| !s.is_empty()) {
            out.push(("User-Agent".into(), ua.clone()));
        }
    }
    if h.send_device_id {
        if let Some(id) = h.x_device_id.as_ref().filter(|s| !s.is_empty()) {
            out.push(("X-Device-Id".into(), id.clone()));
        }
    }
    if h.send_extra {
        out.extend(h.extra.iter().cloned());
    }
    let _ = h.accept_language.as_ref();
    out
}

pub fn load_headers_file(path: &Path) -> Result<AccountHeaders, String> {
    let text = fs::read_to_string(path)
        .map_err(|e| format!("headers {}: {e}", path.display()))?;
    let v: Value = serde_json::from_str(&text)
        .map_err(|e| format!("headers {}: {e}", path.display()))?;
    let str_field = |k: &str| {
        v.get(k)
            .and_then(|x| x.as_str())
            .map(|s| s.to_string())
            .filter(|s| !s.is_empty())
    };
    let flag = |k: &str| v.get(k).and_then(|x| x.as_bool()).unwrap_or(false);
    let mut extra = Vec::new();
    if let Some(map) = v.get("extra").and_then(|x| x.as_object()) {
        for (k, val) in map {
            if let Some(s) = val.as_str() {
                extra.push((k.clone(), s.to_string()));
            }
        }
    }
    Ok(AccountHeaders {
        user_agent: str_field("user_agent"),
        send_user_agent: flag("send_user_agent"),
        accept_language: str_field("accept_language"),
        x_device_id: str_field("x_device_id"),
        send_device_id: flag("send_device_id"),
        extra,
        send_extra: flag("send_extra"),
    })
}

pub fn header_log_line(h: Option<&AccountHeaders>) -> String {
    let pairs = h.map(header_pairs).unwrap_or_default();
    let find = |name: &str| {
        pairs
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.as_str())
            .unwrap_or("-")
    };
    format!(
        "account_headers user_agent={} x_device_id={} sent={}",
        find("User-Agent"),
        find("X-Device-Id"),
        pairs.len()
    )
}

#[derive(Clone, Debug)]
pub struct AccountSlot {
    pub id: String,
    pub index: usize,
    /// The shot scheduler spins on this cpu.
    pub core: usize,
    /// The runtime (sockets, TLS, responses) runs on this cpu. `None` shares `core`.
    pub io_core: Option<usize>,
    pub shift_ms: i64,
    pub read_delay_ms: u64,
    pub env_file: PathBuf,
    pub headers_file: Option<PathBuf>,
    pub token_cache: PathBuf,
    pub log_path: PathBuf,
    pub report_path: PathBuf,
}

pub fn tehran_today() -> String {
    Utc::now().with_timezone(&Tehran).format("%Y-%m-%d").to_string()
}

/// Two cpus per account: the scheduler on an even cpu and the runtime on the next one.
/// 2+3, 4+5, … 22+23 for eleven accounts on 24 cpus. cpu 0 and cpu 1 are never used.
/// Errors when the host does not have that many pairs.
pub fn choose_core_pairs(n: usize) -> Result<(Vec<(usize, usize)>, String), String> {
    let usable = usable_cpus();
    let pairs: Vec<(usize, usize)> = usable
        .iter()
        .copied()
        .filter(|c| c % 2 == 0 && usable.contains(&(c + 1)))
        .map(|c| (c, c + 1))
        .take(n)
        .collect();
    if pairs.len() < n {
        return Err(format!(
            "need {n} cpu pairs for two cpus per account, this host has {} (cpu0 and cpu1 are left out)",
            pairs.len()
        ));
    }
    let reason = format!(
        "two cpus per account, scheduler+network; skipped cpu0 and cpu1; picked {}",
        pairs
            .iter()
            .map(|(c, io)| format!("{c}+{io}"))
            .collect::<Vec<_>>()
            .join("/")
    );
    Ok((pairs, reason))
}

/// Give every slot a second cpu for its runtime. The scheduler keeps the cpu it has.
pub fn pair_cores(slots: &mut [AccountSlot]) -> Result<String, String> {
    let (pairs, reason) = choose_core_pairs(slots.len())?;
    for (slot, (core, io_core)) in slots.iter_mut().zip(pairs) {
        slot.core = core;
        slot.io_core = Some(io_core);
    }
    Ok(reason)
}

/// Guest CPUs whose sibling list is exactly themselves, skipping cpu 0.
fn usable_cpus() -> Vec<usize> {
    let mut physical = Vec::new();
    let mut cpu = 0usize;
    loop {
        let path = format!("/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list");
        let text = match fs::read_to_string(&path) {
            Ok(t) => t,
            Err(_) => break,
        };
        let siblings: Vec<usize> = text
            .trim()
            .split(|c: char| c == ',' || c == '-')
            .filter_map(|s| s.trim().parse().ok())
            .collect();
        let alone = siblings.len() == 1 && siblings.first() == Some(&cpu);
        if cpu != 0 && (alone || siblings.is_empty()) {
            physical.push(cpu);
        }
        cpu += 1;
        if cpu > 256 {
            break;
        }
    }
    if physical.is_empty() {
        physical = (1..cpu).collect();
    }
    physical
}

/// Even cpus first: 2, 4, 6 for three accounts, 2 through 22 for eleven on 24 cpus.
pub fn choose_cores(n: usize) -> Result<(Vec<usize>, String), String> {
    let physical = usable_cpus();
    // Prefer a free cpu between picks when the guest has no SMT pairs.
    let mut picked = Vec::new();
    for c in physical.iter().copied().filter(|c| c % 2 == 0) {
        if picked.len() == n {
            break;
        }
        picked.push(c);
    }
    for c in &physical {
        if picked.len() == n {
            break;
        }
        if !picked.contains(c) {
            picked.push(*c);
        }
    }
    if picked.len() < n {
        return Err(format!(
            "need {n} cores besides cpu0, found {}",
            picked.len()
        ));
    }
    let reason = format!(
        "guest thread_siblings_list is one cpu each; skipped cpu0; picked distinct cpus {}",
        picked
            .iter()
            .map(|c| c.to_string())
            .collect::<Vec<_>>()
            .join("/")
    );
    Ok((picked, reason))
}

fn key_offset(dir: &Path, index: usize, stagger_ms: i64) -> Result<i64, String> {
    let path = dir.join("account.json");
    if !path.is_file() {
        return Ok(index as i64 * stagger_ms);
    }
    let text = fs::read_to_string(&path).map_err(|e| format!("{}: {e}", path.display()))?;
    let v: Value = serde_json::from_str(&text).map_err(|e| format!("{}: {e}", path.display()))?;
    match v.get("key_offset_ms").and_then(|x| x.as_i64()) {
        Some(ms) => Ok(ms),
        None => Ok(index as i64 * stagger_ms),
    }
}

/// A1 uses `BROKER_USER` / `BROKER_PASS`. Every other account uses
/// `BROKER_USER_<id>` / `BROKER_PASS_<id>` in the same root env file.
pub fn credential_keys(id: &str) -> (String, String) {
    if id == "A1" {
        ("BROKER_USER".into(), "BROKER_PASS".into())
    } else {
        (format!("BROKER_USER_{id}"), format!("BROKER_PASS_{id}"))
    }
}

/// `A2` sorts before `A10`: the letters, then the trailing number as a number.
fn account_order(id: &str) -> (String, u64, String) {
    let digits = id.chars().rev().take_while(|c| c.is_ascii_digit()).count();
    let (head, tail) = id.split_at(id.len() - digits);
    (head.to_string(), tail.parse().unwrap_or(0), id.to_string())
}

/// Accounts in the root env file, in firing order (A1, A2, … A10, A11).
/// Returns `(configured, blank)`. A1 is `BROKER_USER` / `BROKER_PASS`. Every other id is the
/// suffix of a `BROKER_USER_<id>` or `BROKER_PASS_<id>` key. Both values empty means the
/// slot is unused. One empty value, or one national id on two accounts, is an error.
pub fn configured_accounts(root: &Path) -> Result<(Vec<String>, Vec<String>), String> {
    let text = fs::read_to_string(root).map_err(|e| format!("{}: {e}", root.display()))?;
    let mut ids = vec!["A1".to_string()];
    for line in text.lines() {
        let trimmed = line.trim().trim_start_matches("export ").trim();
        let key = trimmed.split_once('=').map(|(k, _)| k.trim()).unwrap_or("");
        let Some(id) = key
            .strip_prefix("BROKER_USER_")
            .or_else(|| key.strip_prefix("BROKER_PASS_"))
        else {
            continue;
        };
        if id.is_empty() || !id.chars().all(|c| c.is_ascii_alphanumeric()) {
            return Err(format!("{}: bad account id in {key}", root.display()));
        }
        if !ids.iter().any(|known| known == id) {
            ids.push(id.to_string());
        }
    }
    ids.sort_by_key(|id| account_order(id));
    let mut configured = Vec::new();
    let mut blank = Vec::new();
    let mut users: Vec<(String, String)> = Vec::new();
    for id in ids {
        let (user_key, pass_key) = credential_keys(&id);
        let user = crate::login::env_file_var(root, &user_key)
            .map_err(|e| e.to_string())?
            .unwrap_or_default();
        let pass = crate::login::env_file_var(root, &pass_key)
            .map_err(|e| e.to_string())?
            .unwrap_or_default();
        match (user.is_empty(), pass.is_empty()) {
            (true, true) => blank.push(id),
            (false, false) => {
                if let Some((other, _)) = users.iter().find(|(_, u)| *u == user) {
                    return Err(format!(
                        "{other} and {id} have the same national id in {}",
                        root.display()
                    ));
                }
                users.push((id.clone(), user));
                configured.push(id);
            }
            _ => {
                return Err(format!(
                    "{id}: {user_key} and {pass_key} must both be set in {}",
                    root.display()
                ))
            }
        }
    }
    if configured.is_empty() {
        return Err(format!("no account has credentials in {}", root.display()));
    }
    Ok((configured, blank))
}

/// Rewrite `<dir>/<id>/.env` for every configured account. Returns their ids in firing order.
/// When an account's national id differs from the last write, its `token-cache` belongs to
/// the previous person and is removed. That account cannot fire until it logs in again.
pub fn sync_account_envs(root: &Path, dir: &Path) -> Result<Vec<String>, String> {
    let (ids, blank) = configured_accounts(root)?;
    for id in &blank {
        eprintln!("note: {id} has no credentials in {}; not started", root.display());
    }
    for id in &ids {
        let home = dir.join(id);
        let dest = home.join(".env");
        let before = if dest.is_file() {
            crate::login::env_file_var(&dest, "BROKER_USER").ok().flatten()
        } else {
            None
        };
        write_isolated_env(root, &dest, id)?;
        let after = crate::login::env_file_var(&dest, "BROKER_USER").ok().flatten();
        let cache = home.join("token-cache");
        if before.is_some() && before != after && cache.exists() {
            fs::remove_file(&cache).map_err(|e| format!("{}: {e}", cache.display()))?;
            eprintln!(
                "note: {id} national id changed; removed {}. Log in again.",
                cache.display()
            );
        }
    }
    if let Ok(entries) = fs::read_dir(dir) {
        let mut stale: Vec<String> = entries
            .filter_map(|e| e.ok())
            .filter(|e| e.path().is_dir())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|n| !n.starts_with('.') && !ids.contains(n))
            .collect();
        stale.sort_by_key(|id| account_order(id));
        for name in stale {
            eprintln!(
                "note: {} ignored; {name} has no credentials in {}",
                dir.join(&name).display(),
                root.display()
            );
        }
    }
    Ok(ids)
}

/// Account holder's name from the saved session's access token. Never the token itself.
pub fn holder_name(token_cache: &Path) -> Option<String> {
    let text = fs::read_to_string(token_cache).ok()?;
    let v: Value = serde_json::from_str(&text).ok()?;
    let token = v.get("access_token")?.as_str()?;
    let payload = token.split('.').nth(1)?;
    let bytes = URL_SAFE_NO_PAD.decode(payload.trim_end_matches('=')).ok()?;
    let claims: Value = serde_json::from_slice(&bytes).ok()?;
    let name = claims
        .get("display_name")?
        .as_str()?
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    (!name.is_empty()).then_some(name)
}

/// Write `<dir>/<id>/.env` with that account's national id and password only.
/// Shared settings are copied. Other accounts' secrets are not.
pub fn write_isolated_env(root: &Path, dest: &Path, id: &str) -> Result<(), String> {
    let (user_key, pass_key) = credential_keys(id);
    let user = crate::login::env_file_var(root, &user_key)
        .map_err(|e| e.to_string())?
        .unwrap_or_default();
    let pass = crate::login::env_file_var(root, &pass_key)
        .map_err(|e| e.to_string())?
        .unwrap_or_default();
    if user.is_empty() || pass.is_empty() {
        return Err(format!(
            "{id}: {user_key} and {pass_key} must both be set in {}",
            root.display()
        ));
    }
    let text = fs::read_to_string(root).map_err(|e| format!("{}: {e}", root.display()))?;
    let mut out = format!(
        "# {id}: generated from {}. Edit that file; this one is rewritten on every run.\n",
        root.display()
    );
    for line in text.lines() {
        let trimmed = line.trim().trim_start_matches("export ").trim();
        let key = trimmed.split_once('=').map(|(k, _)| k.trim()).unwrap_or("");
        if key == "BROKER_USER"
            || key == "BROKER_PASS"
            || key.starts_with("BROKER_USER_")
            || key.starts_with("BROKER_PASS_")
        {
            continue;
        }
        out.push_str(line);
        out.push('\n');
    }
    out.push_str(&format!("BROKER_USER={user}\nBROKER_PASS={pass}\n"));
    if let Some(parent) = dest.parent() {
        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    fs::write(dest, out).map_err(|e| format!("{}: {e}", dest.display()))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(dest, fs::Permissions::from_mode(0o600));
    }
    Ok(())
}

pub fn plan_accounts(
    dir: &Path,
    stagger_ms: i64,
    read_gap_ms: u64,
    day: &str,
) -> Result<(Vec<AccountSlot>, String), String> {
    let mut ids: Vec<String> = fs::read_dir(dir)
        .map_err(|e| format!("accounts-dir {}: {e}", dir.display()))?
        .filter_map(|e| e.ok())
        .filter(|e| e.path().is_dir())
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .filter(|n| !n.starts_with('.'))
        .collect();
    ids.sort_by_key(|id| account_order(id));
    if ids.is_empty() {
        return Err(format!("accounts-dir {} has no account directories", dir.display()));
    }
    plan_ids(dir, ids, stagger_ms, read_gap_ms, day)
}

/// Slots for exactly `ids`, in the order given. Index `i` gets the `i`-th core,
/// `i * stagger_ms` on its key shot, and `i * read_gap_ms` on its warm read.
pub fn plan_ids(
    dir: &Path,
    ids: Vec<String>,
    stagger_ms: i64,
    read_gap_ms: u64,
    day: &str,
) -> Result<(Vec<AccountSlot>, String), String> {
    if ids.len() > MAX_ACCOUNTS {
        return Err(format!(
            "{} accounts is more than the limit of {MAX_ACCOUNTS}",
            ids.len()
        ));
    }
    let (cores, reason) = choose_cores(ids.len())?;
    let mut slots = Vec::new();
    for (index, id) in ids.into_iter().enumerate() {
        let home = dir.join(&id);
        let env_file = home.join(".env");
        if !env_file.is_file() {
            return Err(format!("{} is missing .env", home.display()));
        }
        let headers = home.join("headers.json");
        let shift_ms = key_offset(&home, index, stagger_ms)?;
        slots.push(AccountSlot {
            id: id.clone(),
            index,
            core: cores[index],
            io_core: None,
            shift_ms,
            read_delay_ms: index as u64 * read_gap_ms,
            env_file,
            headers_file: headers.is_file().then_some(headers),
            token_cache: home.join("token-cache"),
            log_path: PathBuf::from("logs").join(&id).join(format!("fire-{day}.log")),
            report_path: PathBuf::from("reports").join(&id).join(format!("fire-{day}.json")),
        });
    }
    Ok((slots, reason))
}

pub fn shift_clock(hms: &str, shift_ms: i64) -> Result<(String, String), String> {
    let ms = tehran_hms_to_server_ms(hms, 0.0, None).map_err(|e| e.to_string())?;
    let label = format_tehran_millis(ms + shift_ms);
    let (date, tod) = label
        .split_once(' ')
        .ok_or_else(|| format!("bad shifted clock {label}"))?;
    Ok((tod.to_string(), date.to_string()))
}

/// Shot `i` around key index `key` at spacing `spacing_ms`, plus the account shift.
pub fn shot_at(k_ms: i64, spacing_ms: i64, key_index: u64, shot: u64, shift_ms: i64) -> i64 {
    k_ms + (shot as i64 - key_index as i64) * spacing_ms + shift_ms
}

#[derive(Clone, Debug)]
pub struct Summary {
    pub id: String,
    pub core: usize,
    pub io_core: Option<usize>,
    pub burst_start: String,
    pub date: String,
    pub offset_source: String,
    pub shift_ms: i64,
    pub token: String,
}

pub fn format_summary(s: &Summary) -> String {
    format!(
        "{} core={} io_core={} burst_start={} date={} offset_source={} shift_ms={} token={}",
        s.id,
        s.core,
        s.io_core.map(|c| c.to_string()).unwrap_or_else(|| "-".into()),
        s.burst_start,
        s.date,
        s.offset_source,
        s.shift_ms,
        s.token
    )
}

pub fn token_state(path: &Path, now_ms: u64) -> &'static str {
    let Ok(text) = fs::read_to_string(path) else {
        return "fail";
    };
    let Ok(v) = serde_json::from_str::<Value>(&text) else {
        return "fail";
    };
    let token = v
        .get("access_token")
        .and_then(|x| x.as_str())
        .unwrap_or("");
    let exp = v.get("expires_at").and_then(|x| x.as_u64()).unwrap_or(0);
    if token.len() >= 20 && exp > now_ms + 60_000 {
        "ok"
    } else {
        "fail"
    }
}

/// `measured` or a date that is not `today` aborts before any child starts.
pub fn abort_reason(rows: &[Summary], today: &str) -> Option<String> {
    for row in rows {
        if row.offset_source != "forced" {
            return Some(format!("{} offset_source={}", row.id, row.offset_source));
        }
        if row.date != today {
            return Some(format!("{} date={} today={today}", row.id, row.date));
        }
    }
    None
}

const STRIP: &[&str] = &[
    "--accounts-dir",
    "--key-stagger-ms",
    "--offset-ms",
    "--token-cache",
    "--env-file",
    "--pin-scheduler-core",
    "--io-core",
    "--cores-per-account",
    "--report",
    "--headers-file",
    "--burst-start",
    "--burst-end",
    "--read-delay-ms",
    "--account-prefix",
];

fn takes_value(flag: &str) -> bool {
    flag != "--login"
}

pub fn strip_parent_args(args: &[String]) -> Vec<String> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < args.len() {
        let arg = &args[i];
        let name = arg.split('=').next().unwrap_or(arg);
        if name == "--login" {
            i += 1;
            continue;
        }
        if STRIP.contains(&name) {
            if !arg.contains('=') && takes_value(name) {
                i += 2;
            } else {
                i += 1;
            }
            continue;
        }
        out.push(arg.clone());
        i += 1;
    }
    out
}

pub fn child_fire_args(
    parent_args: &[String],
    slot: &AccountSlot,
    burst_start: &str,
    burst_end: &str,
) -> Vec<String> {
    let mut args = strip_parent_args(parent_args);
    // Drop argv0 if the caller passed the full argv.
    if args.first().map(|s| s.ends_with("sarkhati-fire-engine") || !s.starts_with('-')).unwrap_or(false)
        && args.get(1).map(|s| s == "fire").unwrap_or(false)
    {
        args = args[2..].to_vec();
    } else if args.first().map(|s| s == "fire").unwrap_or(false) {
        args.remove(0);
    }
    args.push("--env-file".into());
    args.push(slot.env_file.display().to_string());
    args.push("--token-cache".into());
    args.push(slot.token_cache.display().to_string());
    args.push("--pin-scheduler-core".into());
    args.push(slot.core.to_string());
    if let Some(io_core) = slot.io_core {
        args.push("--io-core".into());
        args.push(io_core.to_string());
    }
    args.push("--offset-ms".into());
    args.push("0".into());
    args.push("--burst-start".into());
    args.push(burst_start.into());
    args.push("--burst-end".into());
    args.push(burst_end.into());
    args.push("--read-delay-ms".into());
    args.push(slot.read_delay_ms.to_string());
    args.push("--report".into());
    args.push(slot.report_path.display().to_string());
    args.push("--account-prefix".into());
    args.push(slot.id.clone());
    if let Some(headers) = &slot.headers_file {
        args.push("--headers-file".into());
        args.push(headers.display().to_string());
    }
    args
}

pub fn clock_source(line: &str) -> Option<&str> {
    let rest = line.split("source=").nth(1)?;
    rest.split(|c: char| c == ' ' || c == '\t').next()
}

pub fn interesting_lines(text: &str) -> (Option<String>, Option<String>) {
    let mut clock = None;
    let mut burst = None;
    for line in text.lines() {
        if line.contains("CLOCK offset barrage:") {
            clock = Some(line.to_string());
        }
        if line.starts_with("burst_start ") {
            burst = Some(line.to_string());
        }
    }
    (clock, burst)
}

pub fn recommend_abort(clock_line: Option<&str>) -> bool {
    match clock_line.and_then(clock_source) {
        Some("forced") => false,
        _ => true,
    }
}

static PIDS: [AtomicI32; MAX_ACCOUNTS] = [const { AtomicI32::new(0) }; MAX_ACCOUNTS];
static NPIDS: AtomicUsize = AtomicUsize::new(0);

pub fn clear_children() {
    NPIDS.store(0, Ordering::Relaxed);
    for slot in &PIDS {
        slot.store(0, Ordering::Relaxed);
    }
}

pub fn remember_child(pid: u32) {
    let i = NPIDS.load(Ordering::Relaxed);
    if i < PIDS.len() {
        PIDS[i].store(pid as i32, Ordering::Relaxed);
        NPIDS.store(i + 1, Ordering::Relaxed);
    }
}

extern "C" fn forward_signal(sig: i32) {
    let n = NPIDS.load(Ordering::Relaxed).min(PIDS.len());
    for slot in PIDS.iter().take(n) {
        let pid = slot.load(Ordering::Relaxed);
        if pid > 0 {
            unsafe {
                libc::kill(pid, sig);
            }
        }
    }
}

pub fn install_forwarder() {
    unsafe {
        libc::signal(libc::SIGINT, forward_signal as usize);
        libc::signal(libc::SIGTERM, forward_signal as usize);
    }
}

pub fn restore_default_signals() {
    unsafe {
        libc::signal(libc::SIGINT, libc::SIG_DFL);
        libc::signal(libc::SIGTERM, libc::SIG_DFL);
    }
    clear_children();
}

pub struct Running {
    pub id: String,
    pub child: Child,
    pub log_path: PathBuf,
}

/// `taskset -c core[,io_core]` around the child. Its stdout and stderr go to `log_path`.
pub fn spawn_logged(
    id: &str,
    argv: &[String],
    log_path: &Path,
    core: usize,
    io_core: Option<usize>,
) -> Result<Child, String> {
    if let Some(parent) = log_path.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("log dir: {e}"))?;
    }
    if let Some(report) = argv.windows(2).find(|w| w[0] == "--report") {
        if let Some(parent) = Path::new(&report[1]).parent() {
            fs::create_dir_all(parent).map_err(|e| format!("report dir: {e}"))?;
        }
    }
    let mut log = File::create(log_path).map_err(|e| format!("log {}: {e}", log_path.display()))?;
    let cpus = match io_core {
        Some(io_core) => format!("{core},{io_core}"),
        None => core.to_string(),
    };
    let _ = writeln!(log, "core={cpus} argv={}", argv.join(" "));
    let err = log.try_clone().map_err(|e| format!("log clone: {e}"))?;
    let mut cmd = if Path::new("/usr/bin/taskset").is_file() {
        let mut c = Command::new("taskset");
        c.arg("-c").arg(&cpus);
        c
    } else {
        Command::new(&argv[0])
    };
    if Path::new("/usr/bin/taskset").is_file() {
        cmd.args(argv);
    } else if argv.len() > 1 {
        cmd.args(&argv[1..]);
    }
    let child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::from(log))
        .stderr(Stdio::from(err))
        .spawn()
        .map_err(|e| format!("spawn {id}: {e}"))?;
    remember_child(child.id());
    Ok(child)
}

/// Wait for every child. A failure does not signal the others.
pub fn wait_all(mut running: Vec<Running>) -> Vec<(String, i32)> {
    let mut out = Vec::new();
    for item in &mut running {
        let code = match item.child.wait() {
            Ok(status) => status.code().unwrap_or(128),
            Err(_) => 128,
        };
        out.push((item.id.clone(), code));
    }
    out
}

pub fn watch_logs(paths: &[(String, PathBuf)], timeout: Duration) -> Vec<(String, Option<String>, Option<String>)> {
    let deadline = Instant::now() + timeout;
    let mut left: Vec<(String, PathBuf)> = paths.to_vec();
    let mut done = Vec::new();
    while Instant::now() < deadline && !left.is_empty() {
        let mut still = Vec::new();
        for (id, path) in left {
            let text = fs::read_to_string(&path).unwrap_or_default();
            let (clock, burst) = interesting_lines(&text);
            if clock.is_some() && burst.is_some() {
                done.push((id, clock, burst));
            } else {
                still.push((id, path));
            }
        }
        left = still;
        if !left.is_empty() {
            std::thread::sleep(Duration::from_millis(30));
        }
    }
    for (id, path) in left {
        let text = fs::read_to_string(&path).unwrap_or_default();
        let (clock, burst) = interesting_lines(&text);
        done.push((id, clock, burst));
    }
    done
}

pub fn now_unix_ms() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// Read a log that another thread may still be writing.
#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::process::ExitStatusExt;

    /// Tests that start children share the pid table and the signal handler.
    static CHILDREN: std::sync::Mutex<()> = std::sync::Mutex::new(());

    fn children_lock() -> std::sync::MutexGuard<'static, ()> {
        CHILDREN.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn user_of(n: usize) -> String {
        format!("10000000{n:02}")
    }

    fn pass_of(n: usize) -> String {
        format!("pw-{n:02}-x")
    }

    /// A1 as `BROKER_USER`, A2..An as `BROKER_USER_<id>`, plus one shared setting.
    fn root_env_text(n: usize) -> String {
        let mut text = format!("BROKER_USER={}\nBROKER_PASS={}\n", user_of(1), pass_of(1));
        for i in 2..=n {
            text.push_str(&format!(
                "BROKER_USER_A{i}={}\nBROKER_PASS_A{i}={}\n",
                user_of(i),
                pass_of(i)
            ));
        }
        text.push_str("OIDC_CLIENT_ID=easy_pkce\n");
        text
    }

    #[test]
    fn eleven_accounts_fire_in_numeric_order() {
        let mut mixed: Vec<String> = ["A10", "A2", "A11", "A1", "A3"]
            .into_iter()
            .map(String::from)
            .collect();
        mixed.sort_by_key(|id| account_order(id));
        assert_eq!(mixed, vec!["A1", "A2", "A3", "A10", "A11"]);

        let dir = tempfile::tempdir().unwrap();
        for n in 1..=11 {
            let home = dir.path().join(format!("A{n}"));
            fs::create_dir_all(&home).unwrap();
            fs::write(home.join(".env"), "BROKER_USER=u\nBROKER_PASS=p\n").unwrap();
        }
        let want: Vec<String> = (1..=11).map(|n| format!("A{n}")).collect();
        match plan_accounts(dir.path(), 40, 3_000, "2026-11-10") {
            Ok((slots, _)) => {
                assert_eq!(slots.iter().map(|s| s.id.clone()).collect::<Vec<_>>(), want);
                for (i, slot) in slots.iter().enumerate() {
                    assert_eq!(slot.shift_ms, i as i64 * 40, "{}", slot.id);
                    assert_eq!(slot.read_delay_ms, i as u64 * 3_000, "{}", slot.id);
                    assert_ne!(slot.core, 0, "{}", slot.id);
                    assert!(slot.token_cache.ends_with(format!("{}/token-cache", slot.id)));
                }
                let mut cores: Vec<usize> = slots.iter().map(|s| s.core).collect();
                cores.sort();
                cores.dedup();
                assert_eq!(cores.len(), 11, "two accounts share a core");
                assert!(slots.iter().all(|s| s.io_core.is_none()));
                // --cores-per-account 2: the same scheduler cpus, each with the next cpu.
                let mut paired = slots.clone();
                match pair_cores(&mut paired) {
                    Ok(reason) => {
                        assert!(reason.contains("2+3/4+5"), "{reason}");
                        let mut all: Vec<usize> = paired
                            .iter()
                            .flat_map(|s| [s.core, s.io_core.expect("second cpu")])
                            .collect();
                        for (one, two) in slots.iter().zip(&paired) {
                            assert_eq!(one.core, two.core, "{}", one.id);
                            assert_eq!(two.io_core, Some(two.core + 1), "{}", two.id);
                        }
                        all.sort();
                        all.dedup();
                        assert_eq!(all.len(), 22, "a cpu is used twice");
                        assert!(!all.contains(&0) && !all.contains(&1));
                    }
                    Err(err) => assert!(err.contains("need 11 cpu pairs"), "{err}"),
                }
            }
            // A host with fewer than 12 cpus cannot give each account its own core.
            Err(err) => assert!(err.contains("need 11 cores"), "{err}"),
        }
        let too_many: Vec<String> = (1..=MAX_ACCOUNTS + 1).map(|n| format!("A{n}")).collect();
        let err = plan_ids(dir.path(), too_many, 40, 3_000, "2026-11-10").unwrap_err();
        assert!(err.contains("more than the limit"), "{err}");
    }

    #[test]
    fn eleven_accounts_split_from_one_root_env() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join(".env");
        fs::write(&root, root_env_text(11)).unwrap();
        let accts = dir.path().join("accts");
        let ids = sync_account_envs(&root, &accts).unwrap();
        let want: Vec<String> = (1..=11).map(|n| format!("A{n}")).collect();
        assert_eq!(ids, want);
        for n in 1..=11 {
            let text = fs::read_to_string(accts.join(format!("A{n}")).join(".env")).unwrap();
            assert!(text.contains(&format!("BROKER_USER={}\n", user_of(n))), "A{n}");
            assert!(text.contains(&format!("BROKER_PASS={}\n", pass_of(n))), "A{n}");
            assert!(text.contains("OIDC_CLIENT_ID=easy_pkce"), "A{n}");
            assert!(!text.contains("BROKER_USER_"), "A{n}");
            assert!(!text.contains("BROKER_PASS_"), "A{n}");
            for other in (1..=11).filter(|m| *m != n) {
                assert!(!text.contains(&user_of(other)), "A{n} holds A{other}'s id");
                assert!(!text.contains(&pass_of(other)), "A{n} holds A{other}'s password");
            }
        }
        let (slots, _) = match plan_ids(&accts, ids, 40, 3_000, "2026-11-10") {
            Ok(planned) => planned,
            Err(err) => {
                assert!(err.contains("need 11 cores"), "{err}");
                return;
            }
        };
        assert_eq!(slots.len(), 11);
        assert_eq!(slots[10].id, "A11");
        assert_eq!(slots[10].shift_ms, 400);
        assert_eq!(slots[10].read_delay_ms, 30_000);
    }

    #[test]
    fn blank_slot_is_not_started_and_bad_slots_are_errors() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join(".env");
        let accts = dir.path().join("accts");
        fs::write(
            &root,
            "BROKER_USER=111\nBROKER_PASS=p1\nBROKER_USER_A2=\nBROKER_PASS_A2=\n\
             BROKER_USER_A3=333\nBROKER_PASS_A3=p3\n# BROKER_USER_A4=444\n# BROKER_PASS_A4=p4\n",
        )
        .unwrap();
        let (configured, blank) = configured_accounts(&root).unwrap();
        assert_eq!(configured, vec!["A1", "A3"]);
        assert_eq!(blank, vec!["A2"]);
        assert_eq!(sync_account_envs(&root, &accts).unwrap(), vec!["A1", "A3"]);
        assert!(!accts.join("A2").exists());
        assert!(!accts.join("A4").exists());

        fs::write(
            &root,
            "BROKER_USER=111\nBROKER_PASS=p1\nBROKER_USER_A2=222\nBROKER_PASS_A2=\n",
        )
        .unwrap();
        let err = configured_accounts(&root).unwrap_err();
        assert!(err.contains("BROKER_PASS_A2"), "{err}");
        assert!(!err.contains("222") && !err.contains("p1"), "{err}");

        fs::write(
            &root,
            "BROKER_USER=111\nBROKER_PASS=p1\nBROKER_USER_A2=222\nBROKER_PASS_A2=p2\n\
             BROKER_USER_A3=111\nBROKER_PASS_A3=p3\n",
        )
        .unwrap();
        let err = configured_accounts(&root).unwrap_err();
        assert!(err.contains("A1 and A3 have the same national id"), "{err}");
        assert!(!err.contains("111"), "{err}");

        fs::write(&root, "BROKER_USER=111\nBROKER_PASS=p1\nBROKER_USER_../x=9\n").unwrap();
        assert!(configured_accounts(&root).unwrap_err().contains("bad account id"));

        fs::write(&root, "OIDC_CLIENT_ID=easy_pkce\n").unwrap();
        assert!(configured_accounts(&root)
            .unwrap_err()
            .contains("no account has credentials"));
    }

    #[test]
    fn changed_national_id_drops_that_accounts_old_session_only() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join(".env");
        let accts = dir.path().join("accts");
        let env = |a2_user: &str, a1_pass: &str| {
            format!(
                "BROKER_USER=111\nBROKER_PASS={a1_pass}\nBROKER_USER_A2={a2_user}\nBROKER_PASS_A2=p2\n"
            )
        };
        fs::write(&root, env("222", "p1")).unwrap();
        sync_account_envs(&root, &accts).unwrap();
        let a1 = accts.join("A1").join("token-cache");
        let a2 = accts.join("A2").join("token-cache");
        fs::write(&a1, "{}").unwrap();
        fs::write(&a2, "{}").unwrap();

        sync_account_envs(&root, &accts).unwrap();
        assert!(a1.exists() && a2.exists(), "an unchanged run must keep both sessions");

        fs::write(&root, env("999", "p1")).unwrap();
        sync_account_envs(&root, &accts).unwrap();
        assert!(a1.exists(), "A1 did not change");
        assert!(!a2.exists(), "A2 kept the previous person's session");

        fs::write(&a2, "{}").unwrap();
        fs::write(&root, env("999", "new-pass")).unwrap();
        sync_account_envs(&root, &accts).unwrap();
        assert!(a1.exists() && a2.exists(), "a new password keeps the same person's session");

        // A directory left from an account that is no longer in the root env is not planned.
        let stale = accts.join("A7");
        fs::create_dir_all(&stale).unwrap();
        fs::write(stale.join(".env"), "BROKER_USER=777\nBROKER_PASS=p7\n").unwrap();
        assert_eq!(sync_account_envs(&root, &accts).unwrap(), vec!["A1", "A2"]);
    }

    #[test]
    fn holder_name_comes_from_the_token_claims() {
        let dir = tempfile::tempdir().unwrap();
        let cache = dir.path().join("token-cache");
        assert_eq!(holder_name(&cache), None);
        fs::write(&cache, r#"{"access_token":"not-a-jwt"}"#).unwrap();
        assert_eq!(holder_name(&cache), None);
        let claims = r#"{"display_name":"Test User","national_id":"0000000000"}"#;
        let token = format!("e30.{}.sig", URL_SAFE_NO_PAD.encode(claims));
        fs::write(&cache, format!(r#"{{"access_token":"{token}","expires_at":1}}"#)).unwrap();
        assert_eq!(holder_name(&cache).as_deref(), Some("Test User"));
    }

    #[test]
    fn root_env_splits_a2_and_a3_without_mixing_passwords() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().join(".env");
        fs::write(
            &root,
            "BROKER_USER=111\nBROKER_PASS=secret-a1\nBROKER_USER_A2=222\nBROKER_PASS_A2=secret-a2\nBROKER_USER_A3=333\nBROKER_PASS_A3=secret-a3\nOIDC_CLIENT_ID=easy_pkce\n",
        )
        .unwrap();
        let a2 = dir.path().join("A2.env");
        write_isolated_env(&root, &a2, "A2").unwrap();
        let text = fs::read_to_string(&a2).unwrap();
        assert!(text.contains("BROKER_USER=222\n"));
        assert!(text.contains("BROKER_PASS=secret-a2\n"));
        assert!(!text.contains("secret-a1"));
        assert!(!text.contains("secret-a3"));
        assert!(!text.contains("BROKER_USER_A3"));
        assert!(text.contains("OIDC_CLIENT_ID=easy_pkce"));
        let err = write_isolated_env(&root, &dir.path().join("missing.env"), "A9").unwrap_err();
        assert!(err.contains("BROKER_USER_A9"));
        assert!(!err.contains("secret"));
    }

    #[test]
    fn headers_stay_off_including_accept_language_and_extra() {
        let bare = AccountHeaders {
            user_agent: Some("Browser/1".into()),
            accept_language: Some("fa-IR".into()),
            x_device_id: Some("dev-1".into()),
            extra: vec![("X-Custom".into(), "1".into())],
            ..AccountHeaders::default()
        };
        assert!(header_pairs(&bare).is_empty(), "defaults must send nothing");
        assert!(header_log_line(Some(&bare)).contains("user_agent=-"));
        assert!(header_log_line(Some(&bare)).contains("x_device_id=-"));
        let mut on = bare.clone();
        on.send_user_agent = true;
        on.send_device_id = true;
        let pairs = header_pairs(&on);
        assert_eq!(pairs.len(), 2);
        assert!(pairs.iter().any(|(k, v)| k == "User-Agent" && v == "Browser/1"));
        assert!(pairs.iter().any(|(k, v)| k == "X-Device-Id" && v == "dev-1"));
        assert!(pairs.iter().all(|(k, _)| k != "Accept-Language"));
    }

    #[test]
    fn missing_headers_file_is_not_required_for_the_default_path() {
        let missing = Path::new("/tmp/sarkhati-no-such-headers.json");
        assert!(!missing.exists());
        assert!(header_pairs(&AccountHeaders::default()).is_empty());
    }

    #[test]
    fn three_headers_files_can_differ_but_default_flags_send_none() {
        let dir = tempfile::tempdir().unwrap();
        for (name, ua, dev) in [("A1", "UA-1", "dev-a"), ("A2", "UA-2", "dev-b"), ("A3", "UA-3", "dev-c")]
        {
            let home = dir.path().join(name);
            fs::create_dir_all(&home).unwrap();
            fs::write(home.join(".env"), "BROKER_USER=u\nBROKER_PASS=p\n").unwrap();
            fs::write(
                home.join("headers.json"),
                format!(
                    r#"{{"user_agent":"{ua}","accept_language":"fa-IR","x_device_id":"{dev}","extra":{{"X-One":"1"}}}}"#
                ),
            )
            .unwrap();
        }
        let (slots, _) = plan_accounts(dir.path(), 40, 3_000, "2026-10-20").unwrap();
        assert_eq!(slots.len(), 3);
        let mut uas = Vec::new();
        let mut devs = Vec::new();
        for slot in &slots {
            let loaded = load_headers_file(slot.headers_file.as_ref().unwrap()).unwrap();
            assert!(header_pairs(&loaded).is_empty());
            uas.push(loaded.user_agent.clone());
            devs.push(loaded.x_device_id.clone());
        }
        assert_eq!(
            uas,
            vec![Some("UA-1".into()), Some("UA-2".into()), Some("UA-3".into())]
        );
        assert_eq!(
            devs,
            vec![Some("dev-a".into()), Some("dev-b".into()), Some("dev-c".into())]
        );
    }

    #[test]
    fn staggered_keys_spacing_340() {
        let spacing = 340i64;
        let k = 1_000_000i64;
        let key = 2u64;
        for (index, shift) in [(0usize, 0i64), (1, 40), (2, 80)] {
            let times: Vec<i64> = (0..4).map(|shot| shot_at(k, spacing, key, shot, shift)).collect();
            assert_eq!(
                times,
                vec![k - 680 + shift, k - 340 + shift, k + shift, k + 340 + shift],
                "account {index}"
            );
        }
        let dir = tempfile::tempdir().unwrap();
        for (name, explicit) in [("A1", None), ("A2", Some(90)), ("A3", None)] {
            let home = dir.path().join(name);
            fs::create_dir_all(&home).unwrap();
            fs::write(home.join(".env"), "X=1\n").unwrap();
            if let Some(ms) = explicit {
                fs::write(home.join("account.json"), format!(r#"{{"key_offset_ms":{ms}}}"#)).unwrap();
            }
        }
        let (slots, reason) = plan_accounts(dir.path(), 40, 3_000, "2026-10-20").unwrap();
        assert!(reason.contains("skipped cpu0"), "{reason}");
        assert_eq!(slots[0].shift_ms, 0);
        assert_eq!(slots[1].shift_ms, 90);
        assert_eq!(slots[2].shift_ms, 80);
        assert_eq!(
            slots.iter().map(|s| s.read_delay_ms).collect::<Vec<_>>(),
            vec![0, 3_000, 6_000]
        );
        assert_eq!(
            slots.iter().map(|s| s.core).collect::<Vec<_>>(),
            vec![2, 4, 6]
        );
        assert!(slots.iter().all(|s| s.core != 0));
    }

    #[test]
    fn summary_aborts_on_measured_or_bad_date() {
        let ok = Summary {
            id: "A1".into(),
            core: 2,
            io_core: Some(3),
            burst_start: "08:44:58.320".into(),
            date: "2026-10-20".into(),
            offset_source: "forced".into(),
            shift_ms: 0,
            token: "ok".into(),
        };
        assert!(abort_reason(&[ok.clone()], "2026-10-20").is_none());
        let mut measured = ok.clone();
        measured.offset_source = "measured".into();
        assert!(abort_reason(&[measured], "2026-10-20")
            .unwrap()
            .contains("measured"));
        let mut wrong = ok.clone();
        wrong.date = "2026-10-19".into();
        assert!(abort_reason(&[wrong], "2026-10-20").unwrap().contains("date="));
        let line = format_summary(&ok);
        assert!(line.contains("offset_source=forced"));
        assert!(line.starts_with("A1 core=2 io_core=3 burst_start="), "{line}");
        assert!(line.contains("token=ok"));
        let mut single = ok.clone();
        single.io_core = None;
        assert!(format_summary(&single).starts_with("A1 core=2 io_core=- burst_start="));
    }

    #[test]
    fn child_args_force_offset_zero_and_distinct_paths() {
        let slot = AccountSlot {
            id: "A2".into(),
            index: 1,
            core: 4,
            io_core: Some(5),
            shift_ms: 40,
            read_delay_ms: 3_000,
            env_file: PathBuf::from("/tmp/accts/A2/.env"),
            headers_file: None,
            token_cache: PathBuf::from("/tmp/accts/A2/token-cache"),
            log_path: PathBuf::from("logs/A2/fire-2026-10-20.log"),
            report_path: PathBuf::from("reports/A2/fire-2026-10-20.json"),
        };
        let parent = [
            "sarkhati-fire-engine",
            "fire",
            "--accounts-dir",
            "/tmp/accts",
            "--offset-ms",
            "5",
            "--burst-start",
            "08:44:58.320",
            "--burst-end",
            "08:44:59.400",
            "--spacing-ms",
            "340",
            "--isin",
            "IRO1TEST0001",
            "--symbol",
            "x",
            "--dry-run",
            "--login",
        ]
        .into_iter()
        .map(String::from)
        .collect::<Vec<_>>();
        let args = child_fire_args(&parent, &slot, "08:44:58.360", "08:44:59.440");
        assert!(args.windows(2).any(|w| w[0] == "--offset-ms" && w[1] == "0"));
        assert!(!args.iter().any(|a| a == "--accounts-dir" || a == "--login"));
        // The parent's --offset-ms 5 is gone; the only offset left is the forced 0.
        assert_eq!(args.iter().filter(|a| *a == "--offset-ms").count(), 1);
        assert!(!args.windows(2).any(|w| w[0] == "--offset-ms" && w[1] == "5"));
        assert!(args.windows(2).any(|w| w[0] == "--pin-scheduler-core" && w[1] == "4"));
        assert!(args.windows(2).any(|w| w[0] == "--io-core" && w[1] == "5"));
        let mut one_cpu = slot.clone();
        one_cpu.io_core = None;
        let args_one = child_fire_args(&parent, &one_cpu, "08:44:58.360", "08:44:59.440");
        assert!(!args_one.iter().any(|a| a == "--io-core"));
        assert!(args.windows(2).any(|w| w[0] == "--read-delay-ms" && w[1] == "3000"));
        assert!(args.windows(2).any(|w| w[0] == "--token-cache" && w[1].contains("A2")));
        assert!(args.windows(2).any(|w| w[0] == "--env-file" && w[1].contains("A2")));
        assert!(args.windows(2).any(|w| w[0] == "--spacing-ms" && w[1] == "340"));
    }

    #[test]
    fn clock_line_abort_unless_source_forced() {
        let text = "\
burst_start 08:44:58.320 = 1 (2026-10-20 08:44:58.320)\n\
CLOCK offset barrage: raw=-10.282ms -> final=+0.000ms source=forced reason=forced_cli (limit ±50ms)\n";
        let (clock, burst) = interesting_lines(text);
        assert!(burst.unwrap().contains("08:44:58.320"));
        assert!(!recommend_abort(clock.as_deref()));
        assert!(recommend_abort(Some(
            "CLOCK offset barrage: raw=-10.000ms -> final=-10.000ms source=measured reason=x"
        )));
        assert!(recommend_abort(None));
    }

    #[test]
    fn one_child_fails_others_still_fire() {
        let _children = children_lock();
        let dir = tempfile::tempdir().unwrap();
        let mut running = Vec::new();
        for (id, prog) in [("A1", "/bin/true"), ("A2", "/bin/false"), ("A3", "/bin/true")] {
            let log = dir.path().join(format!("{id}.log"));
            let child = spawn_logged(id, &[prog.into()], &log, 2, None).unwrap();
            running.push(Running {
                id: id.into(),
                child,
                log_path: log,
            });
        }
        let codes = wait_all(running);
        assert_eq!(codes[0], ("A1".into(), 0), "{codes:?}");
        assert_ne!(codes[1].1, 0, "{codes:?}");
        assert_eq!(codes[2], ("A3".into(), 0), "{codes:?}");
        clear_children();
    }

    #[test]
    fn child_429_does_not_stop_siblings() {
        let _children = children_lock();
        let dir = tempfile::tempdir().unwrap();
        let mut running = Vec::new();
        let scripts = [
            ("A1", "sleep 0.3; exit 0"),
            ("A2", "echo stop_reason=http_429; exit 1"),
            ("A3", "sleep 0.3; exit 0"),
        ];
        for (id, script) in scripts {
            let log = dir.path().join(format!("{id}.log"));
            let child = spawn_logged(
                id,
                &["/bin/sh".into(), "-c".into(), script.into()],
                &log,
                4,
                Some(5),
            )
            .unwrap();
            running.push(Running {
                id: id.into(),
                child,
                log_path: log,
            });
        }
        let codes = wait_all(running);
        assert_eq!(codes[0].1, 0, "A1 was stopped by A2: {codes:?}");
        assert_eq!(codes[1].1, 1, "{codes:?}");
        assert_eq!(codes[2].1, 0, "A3 was stopped by A2: {codes:?}");
        clear_children();
    }

    #[test]
    fn sigint_propagates_to_all_children() {
        let _children = children_lock();
        clear_children();
        install_forwarder();
        let mut kids = Vec::new();
        for _ in 0..11 {
            let child = Command::new("sleep").arg("30").spawn().unwrap();
            remember_child(child.id());
            kids.push(child);
        }
        unsafe {
            libc::raise(libc::SIGINT);
        }
        for mut child in kids {
            let status = child.wait().unwrap();
            assert_eq!(status.signal(), Some(libc::SIGINT), "{status:?}");
        }
        restore_default_signals();
    }
}

pub fn read_log_lossy(path: &Path) -> String {
    let mut f = match File::open(path) {
        Ok(f) => f,
        Err(_) => return String::new(),
    };
    let mut buf = String::new();
    let _ = f.read_to_string(&mut buf);
    buf
}

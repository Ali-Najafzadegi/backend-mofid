# sarkhati-fire-engine (isolated)

Phase 0–4 of the Rust fire motor. **The live engine remains
`collector/preopen_fire_engine.py`.** This crate does not replace it.

Do not edit `collector/`, `tools/`, or `AGENTS.md` from this tree.
Do not read `.env` or `data/sessions/` in tests.

| Phase | Status |
|---|---|
| 0 skeleton | this folder |
| 1 clock / offset / wait | `src/clock.rs` |
| 2 WAF transport | `src/transport.rs` + libcurl-impersonate **v1.5.2** (`chrome`→`chrome146`) |
| 3 mock_oms POST | `src/buy.rs` + `src/burst.rs` + `src/fire.rs` |
| 4 native PKCE login + Probe C + session file | `src/login.rs` + `src/auth.rs` + `src/probe.rs` + `src/main.rs` |
| 5–6 cutover | not started |

`FIRE_EARLY_MS` stays **0**. W1/W2/W3 stay `[0, 350, 700]`. Probe C `one_way_ms`
is tagged `do_not_apply` — Mofid `diff` already bundles one-way.

Default session file is **`$HOME/.local/state/sarkhati/session.json`** (mode `0600`, not under `/tmp`).
Buy/fire POST body matches verified `payloads/order/10-submit-order.json`
(`symbolIsin`, `validityType=0`, `commission`, `totalValue`, `orderFrom=34`,
Origin `d.easytrader.ir`). Never print the token or cookie values.

Credentials: `BROKER_USER` / `BROKER_PASS` from the environment or `--env-file`
(default: repo `.env`). The cookie jar is a tempfile on the curl handle so
`curl_easy_reset` does not drop IdentityServer cookies.

```bash
cd /home/kali/Desktop/sarkhati/fire-engine

# PKCE + userinfo + same-login + startsession
cargo run --release -- login
# same as: --save $HOME/.local/state/sarkhati/session.json

# snapshot (uses the rust session by default)
cargo run --release -- account
```

`probe` tries a BCC PID sidecar (`lab/bcc-observe/offset_probe.py`, no
`--token` on argv) then falls back to curl timings. `fire_offset_ms` is
mofid `diff` (report-only). It does **not** feed `FIRE_EARLY_MS`.
`SARKHATI_BCC=0` skips the sidecar.

Default probe URL is `GET /easy/api/account/server-time/{client_ms}` (not
`/health`). `valid` is `srtt < 30ms` (`RESYNC_SKIP_RTT_MS`).

CLI fire/buy defaults: `--symbol فخوز` / `--isin IRO1FKHZ0001` /
`--token-cache` defaults to that session file. `--price` and `--qty` are required
for `fire`. `buy` defaults price/qty to 1 (will hit OMS 8006 unless you set a
real notional).

## Commands

```bash
cd /home/kali/Desktop/sarkhati/fire-engine
cargo test --release
python3 -m unittest discover -s ref/python -p 'test_*.py'

# Probe C (live OMS GET clock — only when you explicitly want it)
cargo run --release -- probe --samples 30

# dry-run PRE_OPEN (no GET, no POST). Price = live highAllowedPrice.
cargo run --release -- fire \
  --price 3140 \
  --qty 3256 \
  --gate 08:45:00 \
  --pre-queue-ms 5000 \
  --dry-run

# live sequential W1/W2/W3 (only when you explicitly want it)
cargo run --release -- fire \
  --price 3140 \
  --qty 3256 \
  --gate 08:45:00 \
  --pre-queue-ms 5000 \
  --confirm

# one-shot POST /core/api/v2/order (no W2/W3; BCC observe). Needs --confirm.
cargo run --release -- buy --price 3140 --qty 3256 --confirm
```

`--pre-queue-ms` CLI default is **5000** (range 2200–10000; `0` disables).
Library `validate_pre_queue_ms(0)` stays disabled. That extra submit is
*before* W1; the three windows are unchanged.

`--dry-run` wins if both `--dry-run` and `--confirm` are set.
`--login` on probe/fire/buy/account runs native PKCE instead of the session file.

## Several accounts on one host

```bash
# one session file per account (--save default is unchanged when --token-cache is absent)
sarkhati-fire-engine login --env-file acct-a.env --token-cache /tmp/sess-a.json
sarkhati-fire-engine login --env-file acct-b.env --token-cache /tmp/sess-b.json

# adaptive SHADOW: observe, log, report. Never moves a shot.
sarkhati-fire-engine fire --confirm --isin … --symbol … \
  --token-cache /tmp/sess-a.json --adaptive shadow --peer-dir /tmp/sarkhati-peers
```

Shot roles: `--key-index <N>` is the key shot (default: the last grid index).
Shots before it are probes and feed the fit; shots after it are safety shots and
are never moved by adaptive in any mode. The plan is 4 shots at 500 ms with
`--key-index 2` (safety shot at index 3). The report carries `adaptive_key_shot`,
`adaptive_probe_shots`, `adaptive_safety_shots`.

Shadow model, per probe response: `d = resp − send`, `w_est = d − 14`. `w(t)` is a least
squares line over all probe points (`t` = send time in ms relative to `--gate`,
default 08:45:00), slope clamped to `[0, 1.5]`. `s*` solves
`s + w(s) = T_OPEN_MS + AIM_MS` (env, defaults 70 and 10). Each refit logs
`ADAPT s_star=<ms> known_at=<ms> n_points=<n>`; the report carries
`adaptive_s_star`, `adaptive_known_at`, `adaptive_n_points`.

`--peer-dir <dir>` writes `<dir>/<account-prefix>-<shot>.json`
(`{send_rel_ms, resp_rel_ms, d}`) by rename-into-place after each probe response
and reads every file in the directory written today (all accounts on the host)
into the fit. `--account-prefix` defaults to the `--token-cache` file stem. All
of this runs on a separate `fire-adapt` thread; the scheduler and the response
pump only push onto a channel.

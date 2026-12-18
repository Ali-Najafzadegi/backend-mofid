# Plan A — Multi-symbol slots (account × symbol)

Status: **MVP implemented** (launcher/config only; barrage untouched).  
Research basis: launcher/`fire-plan.conf` architecture (Nov 2026); host `nproc=24`.

## Implemented MVP

What works now:

- **Plan grammar** (both in the same file style):
  - Legacy: `A1  08:44:59.096` with global `isin` / `symbol`
  - Slot: `A1-MYKT  A1  IRO5MYKT0001  مایکت  500  08:44:59.096`  
    (`slot_id account isin symbol qty start [end]`)
- **`scripts/fire-tmux.sh`**: parses both; one process per slot; passes `--isin` `--symbol` `--qty-each` (slot lines); `--account-prefix` = `slot_id`; credentials from `account`; reports/logs under `reports/<slot_id>/` and `logs/<slot_id>/`; `sat_today` / `check` / `status` / `one` / `stop` are slot-aware; CPU pack uses **slot count** (ordinal cores when any slot line is present; legacy `A{n}` packing unchanged for pure legacy plans).
- **`scripts/fire-time.py`**: reads/writes start times on slot lines; oms-clock probes unique accounts; report dirs like `A1-MYKT` fold into account `A1` for history.
- **Example**: `fire-plan.multi-symbol.example.conf` — dry-run with  
  `scripts/fire-tmux.sh -f fire-plan.multi-symbol.example.conf check`
- **Backward compatible**: today’s `fire-plan.conf` (global isin + `A1 08:44:59.xxx`) still loads; comments only added there.
- **Not changed**: `src/barrage.rs` / engine multi-ISIN; `.env` / token-cache layout; live `fire-plan.conf` account matrix.

## Goals

- Let the operator buy **up to N symbols per account** at the open gate, by configuring a matrix of accounts × symbols × quantities themselves.
- Keep the proven **barrage fire path** unchanged: **one engine process per (account × symbol) slot**.
- **No rewrite of `src/barrage.rs` / multi-ISIN-in-one-process** for MVP.
- Preserve existing burst geometry (`orders`, `conns`, `spare`, `spacing`, `window`) as shared defaults; allow optional per-slot overrides later.
- Make reports, `sat_today`, status, and CPU packing **slot-aware**.
- Enforce a hard **CPU budget** so concurrent slots do not starve the 1 ms `LATE_LIMIT` scheduler.

## Non-goals

- Rewriting barrage to fire multiple ISINs from one process / one prepared body.
- Auto-allocating which symbols which accounts get (operator configures the matrix).
- Changing `.env` / `sync` / token-cache layout (still **one session per account**).
- Guaranteeing `14 accounts × 3 symbols = 42` concurrent engines on this host (impossible under current packing).
- Changing broker semantics (`n_orders`, sit stop, spacing rules).
- Multi-wave “second symbol after first sit” as the primary design (optional later ops pattern only).

## Current baseline (why slots)

| Layer | Today |
|---|---|
| `fire-plan.conf` | **One global** `isin` / `symbol`; lines `A1..A14` + start time |
| `fire-tmux.sh` | One tmux window + **one** `fire` process per account ID |
| Engine | CLI holds one ISIN; all shots reuse one prepared body; `orders=1` → stop on first sit |
| Reports | `reports/A{n}/fire-DATE.json`; `sat_today` greps that path |
| CPU | cpu0+1 reserved; exclusive pairs ≤11; at 14 already `shared_io`; hard cap ≈ **22** concurrent engines |

`orders > 1` means more sits of the **same** symbol — not multi-symbol.

## Recommended design

**Multi-slot plan lines → one barrage process per (account × symbol).**

- `account` → credentials + `token-cache` under `/root/accts/A{n}/`
- `slot_id` → unique process identity (`--account-prefix`, logs, reports, `sat_today`, `engine_pid`)
- Each slot passes its own `--isin`, `--symbol`, **`--qty-each`** (required), start/end

### Config shape

Unique **slot id**, **account**, **isin**, **symbol**, **qty** (required), **start** (optional end).

Shared burst defaults stay at the top of the plan. Global `isin`/`symbol` become **optional defaults** (or are dropped once all lines are slots).

#### Example — text plan (preferred MVP; minimal departure from `fire-plan.conf`)

```text
# Shared burst geometry
orders  = 1
conns   = 4
spare   = 1
spacing = 340
window  = 1120
# optional defaults if a slot omits isin/symbol (MVP may require every line explicit)
# isin    = IRO5MYKT0001
# symbol  = مایکت

# slot_id   account  isin           symbol   qty   start
A1-MYKT     A1       IRO5MYKT0001   مایکت    500   08:44:59.096
A1-XYZ      A1       IRO3XXXX0001   نماد۲    100   08:44:59.098
A2-MYKT     A2       IRO5MYKT0001   مایکت    500   08:44:59.099
A7-FOO      A7       IRO1YYYY0001   فلان     200   08:44:59.103
```

Semantics:

| Field | Rule |
|---|---|
| `slot_id` | Unique; used as `--account-prefix` (e.g. `A1-MYKT`); must match `^[A-Za-z0-9_-]+$` for tmux/session safety |
| `account` | Must match existing account folder `A[1-9][0-9]?`; token/env home |
| `isin` / `symbol` | Passed to engine CLI |
| `qty` | **Required** for multi-slot same-account; maps to `--qty-each` |
| `start` / optional `end` | Same as today; if no end → `start + window` |

Alternative syntax (same semantics): YAML/JSON matrix. Prefer one format for MVP; do not ship two parsers.

#### Backward compatibility

- Keep accepting legacy lines `A1  08:44:59.096` when global `isin`/`symbol` are set → synthesize slot_id=`A1`, account=`A1`, qty from optional global or refuse multi without qty.
- Or: require new format only behind `fire-plan-slots.conf` / `-f` until cutover.

### Launcher behavior

Per slot process argv (illustrative):

```bash
fire --isin … --symbol … --orders 1 --qty-each "$qty" \
  --conns … --spare-conns … --spacing-ms … \
  --env-file /root/accts/$account/.env \
  --token-cache /root/accts/$account/token-cache \
  --account-prefix "$slot_id" \
  --report "reports/$slot_id/fire-$day.json" \
  --burst-start … --burst-end … \
  --pin-scheduler-core … --io-core …
```

| Concern | Behavior |
|---|---|
| Reports / logs | `reports/<slot_id>/…`, `logs/<slot_id>/…` (e.g. `A1-MYKT`) |
| `sat_today` | Per **slot** report path, not per account |
| `engine_pid` | Match `--account-prefix $slot_id` |
| CPU pack | Pack over **slot count** `N`, not distinct accounts |
| `read_delay` | Stagger by slot index (or by account index) to avoid BP-read stampede |
| Status / check | Show slot_id, account, symbol, qty, cores, start, sat note |

### CPU budget (24-core host)

Constants (from `fire-tmux.sh`):

- `SYS_CPUS = 2` (tmux/watch on cpu0+1)
- Host: `cpus = nproc --all` (24 here)

Formulas:

```text
max_pairs     = (cpus - SYS_CPUS) / 2          # exclusive sched+io pairs → 11 on 24-core
need_shared   = SYS_CPUS + N                  # exclusive sched per slot + leftover IO pool
hard_cap_N    = cpus - SYS_CPUS - 1           # need leftover ≥1 IO core → N ≤ 21 … document as ≤~22
# Practical ops budget on this host:
max_concurrent_slots ≈ 22
# Prefer exclusive pairs when possible:
prefer_N ≤ max_pairs (= 11)
```

Packing modes (unchanged logic, new `N` = slot count):

1. **`pair`** if `N ≤ max_pairs`: sched=`2k`, io=`2k+1` style (adapt indexing for slot ordinal, not `A{n}` number alone).
2. **`shared_io`** if `max_pairs < N` and `SYS_CPUS + N < cpus`: exclusive scheduler cores `2..(N+1)`, shared IO on leftover high cores.
3. **Refuse start** if `SYS_CPUS + N ≥ cpus`.

Capacity examples (operator responsibility):

| Matrix | Concurrent slots | Feasible on 24-core? |
|---|---|---|
| 14 × 1 | 14 | Yes (`shared_io`, today’s mode) |
| 7 × 3 | 21 | Borderline yes (≤~22) |
| 11 × 2 | 22 | At hard cap |
| 14 × 2 | 28 | **No** |
| 14 × 3 | 42 | **No** |

Also scale broker load: `connections ≈ N × (conns + spare)`. Consider lowering `conns` when `N` grows.

### Buying power / qty

- Parallel slots sharing one account both would auto-size from full BP → **7002 MoneyBalance** on losers.
- Therefore **qty is mandatory** whenever an account appears in more than one slot (MVP: require qty on every slot line).
- Operator splits BP across symbols themselves (`--qty-each`).

### Who configures what

User edits the plan and chooses:

- which accounts participate,
- which symbols each account gets,
- quantity per slot,
- start times (or lets `fire-time.py` write starts).

No auto-assignment of symbols to accounts.

## File touch list

| Path | Change |
|---|---|
| `fire-plan.conf` (or new `fire-plan-slots.conf`) | Per-slot lines: slot id, account, isin, symbol, qty, start |
| `scripts/fire-tmux.sh` | Parse slots; argv with `--qty-each`; prefix/report/log/`sat_today`/pid/CPU by slot; status columns |
| `scripts/fire-time.py` | Ladder/write starts for slots (or shared start per account across its slots); update account-line regex |
| Ops runbook / this plan | Document CPU formulas, qty mandatory, report paths |
| Analysis scripts that assume `reports/A{n}/` only | Slot-aware paths (phase 2 if needed) |
| `src/barrage.rs`, `src/main.rs`, `src/buy.rs` | **No change** for MVP |
| `.env`, `/root/accts/*/token-cache` | **No change** |
| Optional: `tests/test_fire_time.py` / shell parse tests | Unit-test new plan grammar |

## Phases

### MVP

1. Plan grammar: slot lines with required qty; unique `slot_id`.
2. `fire-tmux.sh`: parse → one process per slot; `--qty-each`; `--account-prefix` like `A1-MYKT`; reports under `reports/<slot_id>/`.
3. `sat_today` / `one` / `check` / `status` / `stop` slot-aware.
4. CPU pack over slot count; refuse over budget.
5. Document formulas + example matrices (e.g. 7×3).
6. Backward path: either legacy single-symbol plans still work, or explicit `-f` new file.

### Later

- Per-slot overrides: `conns`, `orders`, `spacing`, `window`.
- `fire-time.py` ladder strategies: one key time per account (all its symbols share start) vs independent ladder per slot.
- Shared-report index (`reports/index-DATE.json`) aggregating slots by account.
- Optional waves (second symbol file after first sits) for >22 symbols×accounts without engine rewrite.
- True multi-ISIN single process only if gate capacity must be 14×3 on one host.

## Risks

| Risk | Mitigation |
|---|---|
| CPU / LATE misses when N≫11 | Hard refuse; prefer N≤11 pairs; lower conns; cut accounts or symbols |
| BP double-spend → 7002 | Require `--qty-each`; document reserve split |
| Conn stampede on broker | `N × (conns+spare)` monitoring; reduce conns |
| Token/BP race (two processes, one account) | Qty fixed; optional stagger `read_delay`; accept residual race |
| Report tooling / fire-time assumes `A{n}` | Update parsers; keep slot_id stable |
| `sat_today` blocks wrong unit | Gate on slot report, not account |
| Legacy plan breakage | Compatibility mode or separate conf file |
| Slot id collision / bad chars | Validate uniqueness + charset at load |

## Test plan

1. **Parse unit:** legacy plan still loads; new slot plan loads; duplicate `slot_id` rejected; missing qty rejected; unknown account rejected.
2. **Dry check:** `fire-tmux.sh -f fire-plan-slots.conf check` shows N slots, pack mode, CPU map, no start.
3. **CPU refuse:** plan with N=23 (or `SYS+N≥cpus`) dies with clear message.
4. **Single slot smoke (lab/mock or off-hours):** one `A1-MYKT` with tiny qty; confirm report path, prefix, argv contains `--qty-each`.
5. **Same-account two slots (lab):** two qty-capped slots; ensure both processes start; no shared report clobber.
6. **`sat_today`:** after synthetic sit JSON in `reports/A1-MYKT/…`, restart blocked unless `--again`; other slot `A1-XYZ` still allowed.
7. **`fire-time.py`:** write starts for a small slot plan; round-trip times match.
8. **Regression:** today’s single-symbol 14-account plan still packs and checks as before (if compat kept).

## Open questions

1. Exact plan syntax: extended text lines vs YAML/JSON for MVP?
2. Report path: `reports/A1-MYKT/` vs `reports/A1/MYKT/`? (prefix style favors flat `A1-MYKT`.)
3. Should all slots of one account share the same start (one ladder key) or independent starts?
4. How should `read_delay_of` index slots that share an account?
5. Compat: keep dual grammar forever, or cut over on a named date?
6. Ops default matrix for mornings (e.g. max 7 accounts × 3 symbols) — document as policy or leave free?
7. Do analysis / MCP log tools need slot filters in the same MVP?

## Decision summary

Ship **launcher/config slots only**. One barrage process per `(account × symbol)`. Require qty. Cap concurrent slots ≤ ~22 on this 24-core host. Do not rewrite barrage for MVP.

# Plan B — Separate draft-fire motor

Status: **plan only** — do not implement until approved.  
Research basis: live draft CRUD verify (A14, Nov 2026); repo `src/account.rs` / `src/offset_t0.rs` / `src/buy.rs`.

## Goals

- Ship a **separate** draft → fire motor under `scripts/draft-fire/` (or `tools/draft-fire/`), **not** inside the Rust fire/barrage engine.
- Let the operator configure **accounts, symbols, qty, price**, create **multiple drafts per symbol** (e.g. 3–4), then fire them on a schedule.
- Support two send modes:
  1. **sequential barrage** — send drafts one-by-one at scheduled times;
  2. **group `batchCreate`** — one POST with many `draftIds` (guarded).
- Schedule either **per symbol-group `fire_at`** or **per-draft `fire_at`**.
- Produce reports with **rank, fire time, response**, sortable like existing fire reports.
- Safety defaults: **`dry_run = true`**; live/batch paths require **`--confirm`**; **never print tokens**; **redact customer ids**.

## Non-goals

- Patching `src/barrage.rs` / merging draft send into the morning tmux fire session for MVP.
- Calling live `batchCreate` or live order send during research / default runs.
- Guaranteeing open-gate latency parity with the h2 barrage engine (this motor is HTTP/API-oriented; optimize later).
- Auto price discovery / auto qty from buying power (operator sets price + qty explicitly for MVP).
- Replacing Plan A multi-symbol slots; this is an alternate / complementary path (drafts ahead, fire at gate).

## API status (research)

Host: `https://api-mts.orbis.easytrader.ir` (same as engine `MTS_BASE`).

| Method | Path | Status | Notes |
|---|---|---|---|
| GET | `/easy/api/draft` | **Confirmed** | `[]` or array of draft objects |
| POST | `/easy/api/draft` | **Confirmed** | body `{ "draft": { … } }` → `{ "id": "<26-char>" }` |
| DELETE | `/easy/api/draft/{id}` | **Confirmed** | 200 empty; nonsense id also 200 (idempotent) |
| DELETE | `/easy/api/draft/batch` + `{ "draftIds": […] }` | **Likely** | CORS + empty-body OK; shape from user capture |
| POST | `/core/api/order/batchCreate` | **GUESSED** | OPTIONS allows POST; **body/response not verified** — implement behind `--confirm`, default dry-run stub |
| POST | `/core/api/v2/order` | Confirmed (barrage) | Sequential candidate: body may set `order.id = draftId` (`offset_t0` pattern) — **draft→live via this path still guessed** |

### Confirmed create body (example)

```json
{
  "draft": {
    "validityType": 0,
    "symbolIsin": "IRO5MYKT0001",
    "symbolName": "مایکت",
    "price": 255800,
    "quantity": 2,
    "side": 0,
    "orderModelType": 2
  }
}
```

Response: `{ "id": "…" }`.

List items include customer identifier fields → **always redact** in logs/reports (never echo raw).

### Safety rules (hard)

- Default `dry_run=true`: create/list/delete may run when explicitly requested; **send paths log intended HTTP only**.
- `batchCreate` and any live order POST require CLI `--confirm` **and** `dry_run=false`.
- Never log `Authorization`, cookies, access tokens, or full customer ids (mask to last 4 or hash).
- Bad ISIN may return WAF HTML — treat non-JSON as hard error.

## Package layout (recommended)

```text
scripts/draft-fire/          # prefer scripts/ to sit beside fire-tmux / fire-time
  README.md
  config.example.toml
  run.py                     # CLI: create | list | delete | arm | fire | report
  draft_client.py            # GET/POST/DELETE /easy/api/draft (+ batch delete)
  auth.py                    # load token-cache; never print secrets
  fire_modes.py              # sequential | batchCreate (stub until confirmed)
  schedule.py                # group vs per-draft fire_at (Tehran wall clock)
  report.py                  # JSON reports + sort/rank helpers
  redact.py                  # customer id / token scrubbers
  tests/                     # unit tests with recorded fixtures (no live broker in CI)
```

Alternative: `tools/draft-fire/` if we want zero coupling to morning fire scripts — same modules either way. **Decision for MVP: `scripts/draft-fire/`.**

Do **not** permanently modify `src/` for this motor. Optional later: thin reuse of transport helpers only if it reduces duplication without coupling release binaries.

## Features (operator-facing)

1. **Config:** which accounts, which symbols, qty, price (and side, validity, orderModelType).
2. **Create multiple drafts** — e.g. 3–4 drafts per symbol (ladder prices or identical copies — operator chooses).
3. **Modes:**
   - `sequential` — at each due time, send one draft (preferred MVP send path if `v2/order`+`draft id` verifies; else stub with clear error).
   - `batchCreate` — group POST `/core/api/order/batchCreate` with `draftIds`, `removeDraftAfterCreate`, `orderFrom: 34` — **stub + dry-run until body verified**.
4. **Schedule:**
   - Symbol-group: one `fire_at` for the whole group.
   - Per-draft: each draft row may override `fire_at`.
5. **Reports:** rank, fire time, response body class/status; sorting like fire reports (`sent_ms`, rank).
6. **Hygiene:** redact tokens and customer ids everywhere.

### Config example

```toml
host = "https://api-mts.orbis.easytrader.ir"
mode = "sequential"              # sequential | batchCreate
dry_run = true
confirm = false                  # must be true (CLI --confirm) for live send / batchCreate
remove_draft_after_create = true
order_from = 34
order_model_type = 2             # draft UI capture; barrage live often uses 1
side = 0                         # buy
validity_type = 0
report_dir = "reports/draft-fire"
timezone = "Asia/Tehran"

[[accounts]]
name = "A14"
token_cache = "/root/accts/A14/token-cache"
# optional: headers_file = "/root/accts/A14/headers.json"

[[groups]]
name = "mykt-open"
account = "A14"
schedule = "group"               # group | per_draft
fire_at = "08:45:00.000"         # Tehran; used when schedule=group
# spacing_ms = 0                 # optional delay between sequential sends in a group

[[groups.drafts]]
symbol_isin = "IRO5MYKT0001"
symbol_name = "مایکت"
price = 255800
quantity = 2
# fire_at = "08:45:00.050"       # only when schedule=per_draft

[[groups.drafts]]
symbol_isin = "IRO5MYKT0001"
symbol_name = "مایکت"
price = 255700
quantity = 2

[[groups.drafts]]
symbol_isin = "IRO5MYKT0001"
symbol_name = "مایکت"
price = 255600
quantity = 2

[[groups]]
name = "second-symbol"
account = "A14"
schedule = "per_draft"
[[groups.drafts]]
symbol_isin = "IRO3XXXX0001"
symbol_name = "نماد۲"
price = 1000
quantity = 10
fire_at = "08:45:00.100"
```

CLI sketch:

```bash
python3 scripts/draft-fire/run.py create  -c draft-fire.toml          # POST drafts; write id map
python3 scripts/draft-fire/run.py list    -c draft-fire.toml --account A14
python3 scripts/draft-fire/run.py delete  -c draft-fire.toml --ids …
python3 scripts/draft-fire/run.py arm     -c draft-fire.toml          # create-ahead + wait plan
python3 scripts/draft-fire/run.py fire    -c draft-fire.toml          # dry-run default
python3 scripts/draft-fire/run.py fire    -c draft-fire.toml --confirm  # live (still needs dry_run=false)
```

## Send mode details

### Sequential (MVP primary)

At each draft’s due time:

1. Build send request.
2. If research confirms draft activation via `POST /core/api/v2/order` with `order.id = <draftId>` (see `src/offset_t0.rs`), use that.
3. Else if only `batchCreate` works for draft→live, sequential mode becomes “batch of one” **or** stays stubbed until verified.
4. Record timing + response into report; optional delete leftover drafts.

Spacing: optional `spacing_ms` inside a group for sequential barrage cadence (not necessarily 340 ms — drafts are not the h2 grid).

### Group `batchCreate` (guarded)

Guessed body (user capture — **unverified**):

```json
{
  "draftIds": ["…", "…"],
  "removeDraftAfterCreate": true,
  "orderFrom": 34
}
```

Implementation plan:

- Code path exists but **default dry_run prints** method/path/redacted body.
- Live call only with `--confirm` and `dry_run=false`.
- Until one successful capture exists, treat response schema as unknown; parse defensively.

## Reports

Directory: `reports/draft-fire/<account>/<group>/draft-fire-DATE.json` (exact layout flexible).

Suggested shot record (align mentally with `reports/A*/fire-*.json`):

| Field | Meaning |
|---|---|
| `index` | Order in group |
| `account` | Slot name e.g. A14 |
| `symbol_isin` / `symbol_name` | Instrument |
| `draft_id` | Full in JSON file; **prefix-only in console logs** |
| `mode` | `sequential` / `batchCreate` |
| `scheduled_ms` / `sent_ms` / `response_ms` | Timing |
| `http_status` | Transport |
| `class` / broker message | Normalized like fire reports when possible |
| `order_id` | If returned |
| `rank` / volume ahead | If post-sit order lookup available (later) |

Sorting: by `sent_ms`, then rank if present — same spirit as fire report analysis.

## File touch list

| Path | Change |
|---|---|
| `scripts/draft-fire/**` (new) | Full package as above |
| `scripts/draft-fire/config.example.toml` | Documented sample |
| `scripts/draft-fire/README.md` | Ops: dry-run, confirm, redact |
| `reports/draft-fire/` | Output only (gitignore if needed) |
| `src/**` | **No change** for MVP |
| `scripts/fire-tmux.sh` / `fire-plan.conf` | **No change** (separate motor) |
| Optional later | systemd/tmux helper to arm before open; MCP log source for draft-fire reports |

## Phases

### MVP

1. `draft_client.py`: GET / POST / DELETE single draft; redaction helpers; token-cache load.
2. Config load + `create` / `list` / `delete` CLI.
3. Persist created id map (toml/json sidecar) for later fire.
4. `schedule.py`: group vs per-draft wall-clock wait (Tehran).
5. `fire_modes.sequential`: dry-run logging; live path stub or `v2/order`+draft id **only after one verified lab call**.
6. `fire_modes.batchCreate`: dry-run stub; refuse live without `--confirm`.
7. Basic JSON report writer (timings + http status + redacted payloads).
8. Unit tests with fixtures (no CI live broker).

### Later

- Verify and enable `batchCreate` with captured response schema.
- Confirm sequential draft→live via `v2/order` + `order.id`.
- Multi-account parallel workers (one process per account).
- Rank / order-book position enrichment after sit.
- Optional create-ahead watchdog + cancel-all.
- tmux session helper analogous to `fire-tmux.sh` (still separate binary/scripts).
- Price ladders helper (generate N drafts from mid ± steps).

## Risks

| Risk | Mitigation |
|---|---|
| `batchCreate` body wrong → money / rejects | dry_run default; `--confirm` gate; capture HAR before enable |
| Draft→live path unclear | Sequential stub until verified; document open questions |
| Customer id / token leaks | Central `redact.py`; review log tests |
| Drafts reserve BP or hit caps | Probe limits in lab; document; fail create clearly |
| Clock skew vs gate | Reuse oms-clock / fire-time offset notes; document that this motor uses wall clock unless offset wired |
| WAF HTML on bad ISIN | Non-JSON → hard fail; validate ISIN format lightly |
| Accidental live send | `dry_run` default true; dual key (`dry_run=false` + `--confirm`) |
| Divergence from barrage timing | Set expectations: draft motor ≠ h2 spin scheduler |

## Test plan

1. **Unit fixtures:** parse create response `{id}`; redact customer fields; refuse fire when `dry_run` or missing `--confirm`.
2. **Lab create/list/delete:** one account, qty=1, known ISIN; assert id returned; GET contains id; DELETE clears (manual/ops, not CI).
3. **Dry-run fire:** armed id map → `fire` prints intended sequential or batchCreate payloads, writes report with `dry_run: true`, **zero** order POSTs (packet or mock).
4. **Confirm gate:** `batchCreate` without `--confirm` exits non-zero; with confirm but `dry_run=true` still no network send.
5. **Schedule:** fake clocks / injected `now` — group fires all at one stamp; per-draft respects overrides.
6. **Report sort:** sample JSON sorts by `sent_ms`.
7. **Secret scan:** test logs must not contain `Bearer `, raw token, or unredacted customer id.
8. **Live sequential / batchCreate:** only when operator explicitly schedules a confirmation session; capture response into `docs/` or fixtures; then unlock code paths.

## Open questions

1. Exact **`batchCreate` request/response** (per-id success/fail? ranks? envelope fields?) — need HAR or one confirmed call.
2. Is draft→live **only** via `batchCreate`, or also `POST /core/api/v2/order` with `order.id = draftId`?
3. Meaning of **`orderModelType` 1 (barrage) vs 2 (draft UI)** when converting draft → order.
4. Do drafts **reserve buying power**? Caps on count / notional / symbol type?
5. Does `DELETE /easy/api/draft/batch` return per-id results or always empty 200?
6. Prefer **create-ahead** (lower open latency) vs **create-at-fire** (fresher price) as default ops mode?
7. Multi-account: one process vs one worker per account for MVP?
8. Should draft-fire reports be visible to `tools/mcp-logs` in v1?

## Decision summary

Build a **standalone** `scripts/draft-fire/` package. Confirmed draft CRUD on `/easy/api/draft`. Treat `batchCreate` as **guessed** — code behind `--confirm`, dry-run default true. Sequential send via `v2/order`+draft id if verified, else stub. Operator owns accounts × symbols × qty × price × schedule. Redact secrets always. Keep Rust fire engine untouched.

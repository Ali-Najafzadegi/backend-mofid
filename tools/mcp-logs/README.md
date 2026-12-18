# sarkhati-logs MCP

Read-only tabular log MCP for Cursor. It exposes fire reports, OMS history joins, clock measurements, and fire-log grep as MCP tools. **No engine changes** — it never touches `src/`, fire binaries, or write paths under `logs/` / `reports/` (except optional exports under a dedicated export dir). It never pulls from the broker and never echoes `.env` secrets.

## Install (venv)

Do **not** install into system Python or the project root. Use the local venv:

```bash
cd /root/sarkhati-final-chanse/tools/mcp-logs
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Quick sanity check:

```bash
.venv/bin/python -c "from mcp.server.fastmcp import FastMCP; print('ok')"
```

## Register in Cursor (`.cursor/mcp.json`)

At the repo root, create or merge into `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "sarkhati-logs": {
      "command": "/root/sarkhati-final-chanse/tools/mcp-logs/.venv/bin/python",
      "args": ["/root/sarkhati-final-chanse/tools/mcp-logs/server.py"],
      "env": {
        "FIRE_ROOT": "/root/sarkhati-final-chanse"
      }
    }
  }
}
```

If other MCP servers are already listed, keep them and only add/update the `sarkhati-logs` entry. Restart or reload MCP in Cursor after editing.

## Tools (brief)

| Tool | Purpose |
|------|---------|
| `list_sources` | Dates with reports / oms-history / fire logs / clock |
| `fire_summary` | One summary row per account; one row per leg when that report has several legs |
| `fire_shots` | Flattened `shots[]` from fire reports (legs that share an index stay apart) |
| `oms_shots` | Join oms-history with report shots near gate (read-only) |
| `oms_gate` | Per day/ISIN: latest rejected / earliest accepted near gate |
| `oms_clock` | `oms-clock.json` and/or `oms-clock-{date}.log` |
| `fire_log_grep` | Grep `logs/A*/fire-{date}.log` (secrets redacted) |
| `shot_params` | Per-shot timing, broker-clock gate, and rank rows |
| `day_params` | Per-day open bracket, wait, probe slope, and rank bins; per ISIN when a day has several legs |
| `param_glossary` | Name, unit, and definition of every shot/day column |

`shot_params` / `day_params` default to production mornings: burst start from 08:40:00 through 08:50:00 Tehran. Pass `production_only=false` to include other runs. `.prev-*` files are ignored. `A<N>-AB` is account `A<N>` with the directory kept in `slot`. Broker send time is local epoch plus that run's `raw_offset_ms` (the offset `scripts/fire-time.py` adds), relative to 08:45:00.000.

### Multi-leg reports

A single-symbol report (no `legs` array, no per-shot `leg`) is unchanged apart from added columns. On those rows `leg` is **null**, not 0. `isin` / `symbol` come from the shot, else `size`, else the log argv `--isin` / `--symbol`.

A report with `legs` puts `leg`, `isin`, and `symbol` on every shot and sit. Shots and sits are joined by `(index, leg)`, then `(order id, leg)`. Two legs that share a rung index are two rows. Class `held` is a rung that was skipped for that leg (nothing sent) and is counted in `n_held`. Unknown extra keys are ignored.

`fire_summary` stays one row per account when the report has zero or one leg. Several legs produce one row per leg, including a dropped leg with no shots, with that leg's `outcome`, `qty`, and `dropped_reason`. `day_params` stays one row per date until a report that day has more than one leg ISIN; then it is one row per ISIN, and `outcome` / `qty` / `dropped_reason` are filled when the row is a single account's single leg. A dropped leg that sent no shot is visible in `fire_summary`, not as a `shot_params` row.

`fire_summary`, `fire_shots`, `oms_shots`, `shot_params`, `day_params`, and `fire_log_grep` take optional `isin` and `symbol`. `oms_gate` takes optional `isin`. Omitting them returns every instrument, which is what single-symbol days already did.

Formats: `markdown` (default), `csv`, `jsonl`. Large results may write an export file and return a path instead of inlining everything.

## `FIRE_ROOT`

Set `FIRE_ROOT` to the repo root (as in `mcp.json` above). The server resolves `logs/`, `reports/`, and related paths under this root. If unset, it falls back to a default relative to the package.

## OMS pull stays CLI

**MCP does not pull the broker.** To refresh OMS history, keep using:

```bash
scripts/oms-history.py pull
```

## Ignoring `.venv`

The local virtualenv is excluded via `.git/info/exclude` as `tools/mcp-logs/.venv/` (local-only ignore; shared `.gitignore` left unchanged).

## Remote HTTP (streamable-http)

**Laptop / off-server clients:** see the full Persian+English guide → [`REMOTE.md`](./REMOTE.md) (token via SSH, health curls, MCP session flow, Cursor URL + Bearer, troubleshooting).

Local Cursor keeps using **stdio** via `.cursor/mcp.json` (unchanged). For remote HTTP clients:

| Env | Default | Notes |
|-----|---------|--------|
| `MCP_TRANSPORT` | `stdio` | `streamable-http` (preferred) or `sse` |
| `MCP_HOST` | `127.0.0.1` | use `0.0.0.0` for remote |
| `MCP_PORT` | `8765` | high port; confirm free |
| `MCP_AUTH_TOKEN` | _(required for HTTP)_ | refuse to start if empty |
| `FIRE_ROOT` | repo root | unchanged |

**Token file:** `tools/mcp-logs/.mcp_token` (chmod 600, git-excluded). Created automatically by `run-http.sh` if missing. Do not commit it.

```bash
cd /root/sarkhati-final-chanse/tools/mcp-logs
./run-http.sh
# listens http://0.0.0.0:8765  MCP path /mcp  health /health
```

Auth on every request:

- `Authorization: Bearer <token>` **or**
- `x-api-key: <token>`

```bash
TOKEN=$(tr -d '[:space:]' <tools/mcp-logs/.mcp_token)
curl -sS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8765/health
# without token → 401
```

MCP endpoint: `http://<host>:8765/mcp` (streamable-http). Clients must send the same auth header.

**Firewall:** this process does **not** open ufw/iptables. Allow TCP `8765` yourself if you need remote access (`ufw allow 8765/tcp`). Prefer binding `0.0.0.0` only with a strong token set.

Optional systemd unit (not enabled by default): `tools/mcp-logs/sarkhati-logs-mcp.service` — see comments in that file. Avoid enabling across the morning fire window unless you have checked it is safe.

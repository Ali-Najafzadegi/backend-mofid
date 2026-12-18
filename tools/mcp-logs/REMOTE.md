# Remote access — sarkhati-logs MCP

**FA / EN practical guide** for calling the HTTP MCP from a laptop (or any host outside this server).

Local Cursor on the server can keep using **stdio** (see `README.md`). This document is only for **remote HTTP** (`streamable-http`).

---

## Live endpoints / نقاط زنده

**Primary (Arvan CDN + domain):**

| What | Value |
|------|--------|
| Domain | `neuraa.ir` (CDN: ArvanCloud) |
| Transport | `streamable-http` |
| MCP URL | `https://neuraa.ir/mcp` (preferred) or `http://neuraa.ir/mcp` until Arvan SSL is Flexible |
| Health | `https://neuraa.ir/mcp-health` (or `http://…`) |
| Optional host | `https://mcp.neuraa.ir/mcp` after DNS `mcp` A→origin with CDN on |
| Auth | `Authorization: Bearer <token>` **or** `x-api-key: <token>` |
| Token file (on server) | `/root/sarkhati-final-chanse/tools/mcp-logs/.mcp_token` (`chmod 600`) |
| Origin bind | `127.0.0.1:8765` (not public; nginx proxies) |
| Start / systemd | `systemctl enable --now sarkhati-logs-mcp` (`tools/mcp-logs/sarkhati-logs-mcp.service`) |
| nginx | `/etc/nginx/sites-available/neura` (`/mcp`, `/mcp-health`) + `neuraa-mcp` (`mcp.neuraa.ir`) |

**Arvan panel (required for HTTPS without 502):** SSL mode **Flexible** (visitor HTTPS → origin HTTP :80). Cache **bypass** for `/mcp*` (and whole `mcp.neuraa.ir` if used). Origin IP `94.182.91.168` port **80**.

**Fallback (legacy / direct):** `http://127.0.0.1:8765/mcp` on the server only. Do **not** open `:8765` on the firewall when CDN+nginx is used.

**Tools:** `list_sources`, `fire_summary`, `fire_shots`, `oms_shots`, `oms_gate`, `oms_clock`, `fire_log_grep`

> Never commit or paste the real token into docs/chat. Use `YOUR_TOKEN` below.

---

## Claude.ai connector / کانکتور Claude

Claude.ai custom connectors require **public HTTPS on port 443**.

**Recommended (stable):** `https://neuraa.ir/mcp` via Arvan CDN (see table above + Flexible SSL). Guide: [`CLAUDE_CONNECTOR.md`](./CLAUDE_CONNECTOR.md).

**Auth for Claude: No sign-in + Bearer header — never “Sign-in required” / OAuth** (this MCP has no OAuth).

**Fallback (ephemeral Cloudflare quick tunnel)** if CDN HTTPS is not ready:

| What | Value |
|------|--------|
| Start tunnel | `./run-cloudflare-tunnel.sh` |
| Reconnect watchdog | `./watch-cloudflare-tunnel.sh` |
| Live URL files | `.tunnel_url` / `.public_url` (chmod 600; change every restart) |
| Claude URL | `https://<tunnel-host>/mcp` |

Quick tunnel hostnames change on every restart. Prefer `neuraa.ir` once Arvan HTTPS returns 200.

---

## 1) Get the token / گرفتن توکن

On your laptop, SSH into the server and print the token locally (do not paste it into this file):

```bash
ssh root@94.182.91.168 'cat /root/sarkhati-final-chanse/tools/mcp-logs/.mcp_token'
```

Or after you are already on the server:

```bash
TOKEN=$(tr -d '[:space:]' </root/sarkhati-final-chanse/tools/mcp-logs/.mcp_token)
echo "token length: ${#TOKEN}"   # sanity only; do not echo the value into logs/docs
```

Export it in your shell for the curls below:

```bash
export TOKEN=YOUR_TOKEN
```

---

## 2) Health check / بررسی سلامت

Without auth → **401** (expected):

```bash
curl -sS -m 5 -w "\nhttp:%{http_code}\n" http://94.182.91.168:8765/health
# {"error":"unauthorized"}
# http:401
```

With Bearer:

```bash
curl -sS -m 5 -H "Authorization: Bearer YOUR_TOKEN" http://94.182.91.168:8765/health
# {"status":"ok","server":"sarkhati-logs"}
```

With `x-api-key`:

```bash
curl -sS -m 5 -H "x-api-key: YOUR_TOKEN" http://94.182.91.168:8765/health
# {"status":"ok","server":"sarkhati-logs"}
```

Same checks work on the server itself via loopback:

```bash
curl -sS -H "Authorization: Bearer YOUR_TOKEN" http://127.0.0.1:8765/health
```

**Verified (2026-11-24):** public IP and `127.0.0.1` both answered; no-auth → 401; with token → `{"status":"ok","server":"sarkhati-logs"}`.

---

## 3) MCP Streamable HTTP session (curl) / جلسه MCP

MCP over HTTP needs a short session handshake:

1. `POST` `initialize` → capture response header `mcp-session-id`
2. `POST` `notifications/initialized` (no `id`)
3. `tools/list` / `tools/call` with that session id on every later request

Required headers on every MCP POST:

- `Authorization: Bearer YOUR_TOKEN` (or `x-api-key`)
- `Content-Type: application/json`
- `Accept: application/json, text/event-stream`
- after init: `mcp-session-id: <id>`

Responses are often **SSE** (`text/event-stream`): look for lines `event: message` then `data: {...}`.

### 3a) Initialize + capture session id

**Localhost (on server):**

```bash
export TOKEN=YOUR_TOKEN

curl -sS -m 15 -D /tmp/mcp-init-h.txt -o /tmp/mcp-init-b.txt \
  -X POST http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{
    "jsonrpc":"2.0",
    "id":1,
    "method":"initialize",
    "params":{
      "protocolVersion":"2024-11-05",
      "capabilities":{},
      "clientInfo":{"name":"laptop-curl","version":"1.0"}
    }
  }'

grep -i '^mcp-session-id:' /tmp/mcp-init-h.txt
# mcp-session-id: <hex...>

SID=$(awk 'tolower($1)=="mcp-session-id:"{print $2}' /tmp/mcp-init-h.txt | tr -d '\r')
echo "SID=$SID"
```

**Public IP (from laptop or server):** same body, URL `http://94.182.91.168:8765/mcp`.

Sanitized success snippet (truncated):

```text
HTTP/1.1 200 OK
content-type: text/event-stream
mcp-session-id: <session-hex>

event: message
data: {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2024-11-05",...,"serverInfo":{"name":"sarkhati-logs","version":"1.30.0"},...}}
```

### 3b) Send `notifications/initialized`

```bash
curl -sS -m 10 -o /dev/null -w "http:%{http_code}\n" \
  -X POST http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -H "mcp-session-id: $SID" \
  -d '{"jsonrpc":"2.0","method":"notifications/initialized"}'
# http:202
```

### 3c) `tools/list`

```bash
curl -sS -m 15 -o /tmp/mcp-list.txt \
  -X POST http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -H "mcp-session-id: $SID" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'

head -c 400 /tmp/mcp-list.txt; echo
```

Sanitized snippet:

```text
event: message
data: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"list_sources",...},{"name":"fire_summary",...},{"name":"oms_shots",...},...]}}
```

### 3d) `tools/call` — `oms_shots`

```bash
curl -sS -m 60 -o /tmp/mcp-oms.txt \
  -X POST http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -H "mcp-session-id: $SID" \
  -d '{
    "jsonrpc":"2.0",
    "id":3,
    "method":"tools/call",
    "params":{
      "name":"oms_shots",
      "arguments":{"date":"2026-11-24","format":"markdown"}
    }
  }'

head -c 500 /tmp/mcp-oms.txt; echo
```

Sanitized success snippet (truncated):

```text
event: message
data: {"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"meta: {\"n_rows\": 47, \"date\": \"2026-11-24\"}\n\n| acct | shot | sent | create | answer | wait | back | result | part |\n| --- | ... |\n| A1 | 0 | ... | rejected 11000 | ... |"}]}}
```

**Replace host with public IP** for the same three POSTs from a laptop:

```bash
BASE=http://94.182.91.168:8765
# ... same paths: $BASE/mcp  and health at $BASE/health
```

**Verified (2026-11-24):** full session worked on `127.0.0.1` and on `94.182.91.168` (public IP answered).

### One-liner cheat (copy/paste pattern)

```bash
# After: export TOKEN=YOUR_TOKEN
# 1) init → SID
# 2) initialized (202)
# 3) tools/list or tools/call with -H "mcp-session-id: $SID"
```

---

## 4) Register in Cursor on a laptop / ثبت در Cursor لپ‌تاپ

On the **laptop** (not the server), add a remote MCP entry. Prefer streamable HTTP:

```json
{
  "mcpServers": {
    "sarkhati-logs-remote": {
      "url": "http://94.182.91.168:8765/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_TOKEN"
      }
    }
  }
}
```

Notes:

- Put this in the laptop Cursor MCP config (user/global `mcp.json`, or project `.cursor/mcp.json` on the laptop clone).
- Restart / reload MCP after saving.
- If your Cursor build expects the older SSE transport instead, start the server with `MCP_TRANSPORT=sse` (see `run-http.sh` / `README.md`) and point the client at the SSE URL the server prints. Prefer **streamable-http** when available.
- Do not commit `YOUR_TOKEN` into git. Prefer env substitution if your Cursor version supports it.

Server-side stdio registration (for Cursor *on the server*) stays as documented in `README.md` and is separate from this remote URL setup.

---

## 5) Analysis workflow / جریان تحلیل

Typical order for a trading-day postmortem:

1. **`list_sources`** — which dates have reports / oms-history / fire logs / clock  
2. **`oms_shots`** — join OMS history with fire shots near gate (`date`, `format=markdown`)  
3. **`fire_summary`** — one summary row per account for that date  

Optional follow-ups: `oms_gate`, `oms_clock`, `fire_shots`, `fire_log_grep`.

Example `tools/call` bodies:

```json
{"name":"list_sources","arguments":{"format":"markdown"}}
```

```json
{"name":"oms_shots","arguments":{"date":"2026-11-24","format":"markdown"}}
```

```json
{"name":"fire_summary","arguments":{"date":"2026-11-24","format":"markdown"}}
```

MCP **never** pulls the broker. Refresh OMS history on the server with:

```bash
scripts/oms-history.py pull
```

---

## 6) Troubleshooting / عیب‌یابی

| Symptom | Likely cause | What to do |
|---------|--------------|------------|
| `401` / `{"error":"unauthorized"}` | Missing/wrong token | Re-read `.mcp_token`; use `Bearer` or `x-api-key`; no extra spaces |
| Connection refused | Process down or wrong port | On server: `./run-http.sh` or check systemd; confirm `:8765` |
| Timeout from laptop, health OK on server | Firewall / security group | Allow TCP `8765` (`ufw allow 8765/tcp` etc.); confirm bind `0.0.0.0` |
| Server down | Crash / reboot / not started | `curl .../health` with token; restart via `run-http.sh` |
| MCP calls fail after health OK | Missing session | Must `initialize` → send `mcp-session-id` on later POSTs; send `notifications/initialized` |
| SSE vs streamable confusion | Wrong transport | Default remote is **streamable-http** at `/mcp`; SSE is optional alternate |
| stdio vs HTTP | Wrong client mode | Laptop → HTTP URL + Bearer; on-server Cursor → stdio `command`/`args` in `README.md` |

Start / optional service:

```bash
cd /root/sarkhati-final-chanse/tools/mcp-logs
./run-http.sh
# optional: see comments in sarkhati-logs-mcp.service (not auto-enabled)
```

---

## Confirmed working curl one-liners (placeholders)

```bash
# Health (expect ok JSON)
curl -sS -H "Authorization: Bearer YOUR_TOKEN" http://94.182.91.168:8765/health

# Health loopback on server
curl -sS -H "Authorization: Bearer YOUR_TOKEN" http://127.0.0.1:8765/health

# No auth (expect 401)
curl -sS -w "\n%{http_code}\n" http://94.182.91.168:8765/health
```

Full MCP session: use the multi-step flow in §3 (initialize → session id → initialized → `tools/list` / `tools/call`). Public IP **does** answer when the HTTP server is running and the port is reachable.

---

## برگه تقلب کوتاه / Short Persian cheat sheet

1. **توکن:** با SSH از فایل `.mcp_token` روی سرور بخوان؛ در docs ننویس.  
2. **سلامت:** `curl` به `/health` با `Authorization: Bearer YOUR_TOKEN` → باید `status: ok` باشد.  
3. **MCP:** اول `initialize`، هدر `mcp-session-id` را نگه دار، بعد `tools/list` / `tools/call`.  
4. **Cursor لپ‌تاپ:** URL = `http://94.182.91.168:8765/mcp` + هدر Bearer.  
5. **تحلیل:** `list_sources` → `oms_shots` → `fire_summary`؛ اگر 401/قطع شد توکن، فایروال، یا بالا بودن سرویس را چک کن.

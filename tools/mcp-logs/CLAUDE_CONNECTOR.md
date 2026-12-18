# Claude.ai custom connector — sarkhati-logs

**FA / EN** — connect Claude.ai to this MCP over public HTTPS (port 443).

Claude rejects plain `http://` and non-443 ports.

**Primary:** Arvan CDN on **`neuraa.ir`** → nginx → local MCP `127.0.0.1:8765`.  
**Fallback:** Cloudflare quick tunnel (ephemeral URL).

---

## Saved connector (Sign-in required) — click Connect

The organization already has `https://neuraa.ir/mcp`, so that URL cannot be added again. **Connect** on that page now starts OAuth on the same host.

1. Click **Connect**.
2. The browser opens `https://neuraa.ir/authorize`. Enter the MCP shared secret from `.mcp_token` and submit.
3. Claude receives the code and calls `/mcp` with the issued bearer. The static `.mcp_token` still works for curl.

Discovery is `/.well-known/oauth-protected-resource/mcp` and `/.well-known/oauth-authorization-server`. `/register` accepts only `https://claude.ai/api/mcp/auth_callback`. A wrong password does not redirect.

## Other path — No sign-in

A new connector can still use **No sign-in** plus header `authorization` = `Bearer <token>`. The saved `ali` connector cannot change that setting, and its URL cannot be registered twice. Use **Connect** and the password page for that one.

---

## Connector settings / تنظیمات کانکتور

| Field | Value |
|-------|--------|
| **Connector Name** | `sarkhati-logs` (or `ali`) |
| **URL** | `https://neuraa.ir/mcp` — **HTTPS only**, no `:8765` |
| **Authentication** | **No sign-in** (not OAuth) |
| **Request header name** | `authorization` |
| **Request header value** | `Bearer <token>` — include the word `Bearer` and a space |

Origin now listens on **:443** (self-signed) so Arvan **Full** works; **Flexible** still fine. If you still see **502**, switch SSL away from Full (strict). Optional: `https://mcp.neuraa.ir/mcp` after DNS.

Tunnel fallback (ephemeral; chmod 600):

```bash
cat /root/sarkhati-final-chanse/tools/mcp-logs/.public_url
# Claude URL = that value + /mcp
```

Token (never paste into this file or commit it):

```bash
cat /root/sarkhati-final-chanse/tools/mcp-logs/.mcp_token
```

Header value shape (placeholder only):

```text
Bearer YOUR_TOKEN
```

---

## Start / stop (server) / شروع و توقف

**Production (CDN):**

```bash
systemctl enable --now sarkhati-logs-mcp   # 127.0.0.1:8765
systemctl reload nginx                     # /mcp → MCP
# Arvan: Flexible SSL + cache bypass — see ARVAN.md
```

**Tunnel fallback (only if CDN HTTPS not ready):**

```bash
cd /root/sarkhati-final-chanse/tools/mcp-logs
./run-cloudflare-tunnel.sh
# Stop: kill "$(cat .cloudflared-tunnel.pid)"
```

---

## Important notes / نکات مهم

1. **Ephemeral URL** — each quick-tunnel restart gets a **new** `*.trycloudflare.com` host. Re-copy URL into Claude after restart. For a durable hostname: real domain + Cloudflare **named** tunnel (needs `~/.cloudflared` login cert) or nginx + Let’s Encrypt later.
2. **Do not put the real token in this markdown.** Always read `.mcp_token` on the server.
3. Local MCP and nginx on port 80 (neura) are unchanged; the tunnel only forwards to `127.0.0.1:8765`.
4. Tunnel defaults: `--protocol http2 --region us` (QUIC/UDP blocked here). Quick tunnels often report `ha-connections:1` even when `4` is requested.
5. **FRA vs US:** curls from this IR host often hit Cloudflare **FRA** and get **530 / 1033 / retry-after**, while `cloudflared` is registered to **US** (`iad`/`ord`). That does **not** always mean Claude (US path) is down. Prefer:
   - Bearer `/health` → 200 from this host when it works, **or**
   - `cloudflared` metrics `tunnel_total_requests` / `response_by_code{status_code="200"}` after a probe.
6. Avoid rapid tunnel restarts — Cloudflare may return `retry-after` / 502/530 for several minutes. Watchdog enforces a minimum restart gap (default 180s).
7. **ngrok:** not configured on this host (needs `NGROK_AUTHTOKEN` / account). Named Cloudflare tunnel: no `~/.cloudflared/*.json` present — skipped.
8. Health check:

```bash
curl -sS -H "Authorization: Bearer YOUR_TOKEN" "$(cat .public_url)/health"
# expect {"status":"ok","server":"sarkhati-logs"}
```

Without token → **401** (when the tunnel edge can reach origin). Edge 530/1033 = tunnel routing problem, not auth.

---

## برگه کوتاه فارسی

1. کانکتور ذخیره‌شده `ali` را حذف نکن. آدرس همان `https://neuraa.ir/mcp` است.
2. **Connect** را بزن. صفحه `https://neuraa.ir/authorize` باز می‌شود.
3. رمز همان محتویات `.mcp_token` است. بعد از Allow، Claude برمی‌گردد.
4. توکن را در این فایل ننویس.

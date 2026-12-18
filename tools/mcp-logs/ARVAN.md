# Arvan CDN + neuraa.ir for MCP

Origin: `94.182.91.168` — nginx `:80` and `:443` (self-signed) → MCP `127.0.0.1:8765`.

## SSL modes

- **Full** (HTTPS to origin): works with the self-signed cert on origin `:443`.
- **Flexible** (HTTP to origin): also fine; traffic stays on `:80`.

Avoid **Full (strict)** until a public CA cert is on nginx.

## Panel checklist

1. **SSL:** Full or Flexible — not “off”, not Full (strict) with self-signed.
2. **Cache:** bypass `/mcp` and `/mcp-health` (and whole `mcp.neuraa.ir` if used).
3. **Optional DNS:** `mcp` A → `94.182.91.168`, CDN proxy ON.

## Smoke

```bash
TOKEN=$(tr -d '[:space:]' </root/sarkhati-final-chanse/tools/mcp-logs/.mcp_token)
curl -sS -H "Authorization: Bearer $TOKEN" https://neuraa.ir/mcp-health
# → {"status":"ok","server":"sarkhati-logs"}
```

Claude / Cursor remote URL: `https://neuraa.ir/mcp` + Bearer header (see `CLAUDE_CONNECTOR.md`).

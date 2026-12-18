#!/usr/bin/env bash
# Run sarkhati-logs MCP over streamable-http (remote-capable).
# Stdio/Cursor local mode is unchanged — use server.py without MCP_TRANSPORT.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$DIR/../.." && pwd)"
VENV_PY="${DIR}/.venv/bin/python"
TOKEN_FILE="${DIR}/.mcp_token"
HOST="${MCP_HOST:-127.0.0.1}"
PORT="${MCP_PORT:-8765}"
TRANSPORT="${MCP_TRANSPORT:-streamable-http}"

if [[ ! -x "$VENV_PY" ]]; then
  echo "missing venv python: $VENV_PY (create with: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt)" >&2
  exit 1
fi

if [[ ! -f "$TOKEN_FILE" ]]; then
  # Strong shared secret; file mode 600; never commit (see .git/info/exclude).
  umask 077
  "$VENV_PY" -c 'import secrets; print(secrets.token_urlsafe(32))' >"$TOKEN_FILE"
  chmod 600 "$TOKEN_FILE"
  echo "generated token file: $TOKEN_FILE (chmod 600)" >&2
fi

TOKEN="$(tr -d '[:space:]' <"$TOKEN_FILE")"
if [[ -z "$TOKEN" ]]; then
  echo "empty token in $TOKEN_FILE" >&2
  exit 1
fi

export FIRE_ROOT="${FIRE_ROOT:-$REPO_ROOT}"
export MCP_AUTH_TOKEN="$TOKEN"
export MCP_HOST="$HOST"
export MCP_PORT="$PORT"
export MCP_TRANSPORT="$TRANSPORT"

MCP_PATH="/mcp"
if [[ "$TRANSPORT" == "sse" ]]; then
  MCP_PATH="/sse"
fi

echo "listen: http://${HOST}:${PORT}${MCP_PATH}  (transport=${TRANSPORT})"
echo "token file: ${TOKEN_FILE}"
echo "health: curl -sS -H \"Authorization: Bearer \$TOKEN\" http://127.0.0.1:${PORT}/health"
echo "example:  TOKEN=\$(tr -d '[:space:]' <${TOKEN_FILE}); curl -sS -o /dev/null -w '%{http_code}\\n' -H \"Authorization: Bearer \$TOKEN\" http://127.0.0.1:${PORT}/health"
echo "firewall: allow TCP ${PORT} (ufw allow ${PORT}/tcp) for remote clients — not opened by this script"
echo "binding ${HOST}:${PORT} — auth required on every request"

exec "$VENV_PY" "${DIR}/server.py"

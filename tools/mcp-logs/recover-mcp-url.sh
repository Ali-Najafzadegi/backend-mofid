#!/usr/bin/env bash
# Print a verified HTTPS MCP URL for Cursor.
#
# Default: handshake https://neuraa.ir/mcp (stable hostname). If that fails,
# reuse a healthy tunnel this script already owns, or open one and print it
# only after the same handshake.
#   ./recover-mcp-url.sh --fresh
# always opens a separate owned tunnel and prints it only when the hostname
# is new and the handshake succeeds. A healthy owned tunnel is left running.
# If the new one fails, the previous URL file stays and the exit status is
# nonzero. Failed candidates are stopped. At most one older owned tunnel is
# stopped, and only when a third healthy one would otherwise be kept.
#
# The shared bearer is sent only to 127.0.0.1, neuraa.ir, a tunnel this run
# just started, or a host already recorded as provisioned here. Other probe
# targets, including --check, get unauthenticated requests only.
# Auth header value is the contents of tools/mcp-logs/.mcp_token. Not printed.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${DIR}/.venv/bin/python"
SCRIPT="${DIR}/mcp_handshake.py"

if [[ ! -x "$PY" ]]; then
  echo "missing ${PY}" >&2
  exit 1
fi

if [[ $# -eq 0 ]]; then
  exec "$PY" "$SCRIPT" recover
fi

case "$1" in
  recover|self-test|probe|plan)
    exec "$PY" "$SCRIPT" "$@"
    ;;
  *)
    exec "$PY" "$SCRIPT" recover "$@"
    ;;
esac

#!/usr/bin/env bash
# Cloudflare quick tunnel → local MCP on 127.0.0.1:8765 (public HTTPS :443).
# Does not touch fire engine src/. Leaves nginx:80 alone.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
URL_FILE="${DIR}/.tunnel_url"
PUBLIC_URL_FILE="${DIR}/.public_url"
LOG_FILE="${DIR}/.cloudflared-tunnel.log"
PID_FILE="${DIR}/.cloudflared-tunnel.pid"
LOCAL_URL="${MCP_TUNNEL_LOCAL_URL:-http://127.0.0.1:8765}"
# QUIC/UDP often blocked on this host; http2 over TCP works.
# Default region=us: Claude.ai is US-side. FRA edge from this IR host often 530/1033
# when the connector is US-only — verify with Bearer /health (or metrics) after start.
# Set MCP_TUNNEL_REGION=global (or empty via MCP_TUNNEL_REGION=) to omit --region.
PROTOCOL="${MCP_TUNNEL_PROTOCOL:-http2}"
REGION="${MCP_TUNNEL_REGION:-us}"
HA_CONNECTIONS="${MCP_TUNNEL_HA_CONNECTIONS:-4}"
EDGE_IP_VERSION="${MCP_TUNNEL_EDGE_IP_VERSION:-4}"
FOREGROUND="${MCP_TUNNEL_FOREGROUND:-0}"
# Post-register public health probes (Bearer). 0 = skip (systemd foreground).
HEALTH_WAIT_SECS="${MCP_TUNNEL_HEALTH_WAIT_SECS:-90}"
TOKEN_FILE="${DIR}/.mcp_token"
DNS_SERVER="${MCP_TUNNEL_DNS:-1.1.1.1}"

if ! command -v cloudflared >/dev/null 2>&1; then
  echo "cloudflared not found. Install (Ubuntu):" >&2
  echo "  curl -sL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null" >&2
  echo "  echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared jammy main' | sudo tee /etc/apt/sources.list.d/cloudflared.list" >&2
  echo "  sudo apt-get update && sudo apt-get install -y cloudflared" >&2
  exit 1
fi

# Health probe — MCP should already be up (run-http.sh).
if ! curl -sf -m 3 -o /dev/null "${LOCAL_URL}/health" 2>/dev/null; then
  # 401 without token still means the server is up
  code="$(curl -s -m 3 -o /dev/null -w '%{http_code}' "${LOCAL_URL}/health" || true)"
  if [[ "$code" != "401" && "$code" != "200" ]]; then
    echo "MCP not reachable at ${LOCAL_URL}/health (http=${code:-none}). Start it first:" >&2
    echo "  ${DIR}/run-http.sh" >&2
    exit 1
  fi
fi

extract_url() {
  grep -oE 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com' "$LOG_FILE" 2>/dev/null | tail -n1 || true
}

write_url_files() {
  local url="$1"
  umask 077
  printf '%s\n' "$url" >"$URL_FILE"
  printf '%s\n' "$url" >"$PUBLIC_URL_FILE"
  chmod 600 "$URL_FILE" "$PUBLIC_URL_FILE"
}

build_cf_args() {
  CF_ARGS=(
    tunnel
    --protocol "$PROTOCOL"
    --ha-connections "$HA_CONNECTIONS"
    --edge-ip-version "$EDGE_IP_VERSION"
    --no-prechecks
    --url "$LOCAL_URL"
  )
  # ${VAR:-us} treats empty as unset; allow explicit global via "global" or "".
  case "${REGION}" in
    global|GLOBAL|none|NONE|"")
      echo "region: global (omitting --region)" >&2
      ;;
    *)
      CF_ARGS+=(--region "$REGION")
      ;;
  esac
}

public_health_code() {
  local base="$1" token="$2"
  local host ip code
  host="${base#https://}"
  host="${host%%/*}"
  ip="$(dig +short "$host" A @"$DNS_SERVER" 2>/dev/null | head -n1 || true)"
  if [[ -z "$ip" ]]; then
    code="$(curl -sS -m 10 -o /dev/null -w '%{http_code}' \
      -H "Authorization: Bearer ${token}" "${base}/health" 2>/dev/null || true)"
  else
    code="$(curl -sS -m 10 -o /dev/null -w '%{http_code}' \
      --resolve "${host}:443:${ip}" \
      -H "Authorization: Bearer ${token}" "${base}/health" 2>/dev/null || true)"
  fi
  [[ -n "$code" ]] || code=000
  printf '%s' "$code"
}

build_cf_args

if [[ "$FOREGROUND" == "1" ]]; then
  echo "starting cloudflared (foreground) → ${LOCAL_URL} (protocol=${PROTOCOL} region=${REGION:-global})"
  exec cloudflared "${CF_ARGS[@]}"
fi

# Stop previous tunnel from this script if still running
if [[ -f "$PID_FILE" ]]; then
  old_pid="$(tr -d '[:space:]' <"$PID_FILE" || true)"
  if [[ -n "${old_pid:-}" ]] && kill -0 "$old_pid" 2>/dev/null; then
    echo "stopping previous cloudflared pid=$old_pid"
    kill "$old_pid" 2>/dev/null || true
    sleep 2
    kill -9 "$old_pid" 2>/dev/null || true
  fi
  rm -f "$PID_FILE"
fi

: >"$LOG_FILE"
chmod 600 "$LOG_FILE"

nohup cloudflared "${CF_ARGS[@]}" >>"$LOG_FILE" 2>&1 &
echo $! >"$PID_FILE"
chmod 600 "$PID_FILE"
echo "cloudflared started pid=$(cat "$PID_FILE") protocol=${PROTOCOL} region=${REGION:-global} ha=${HA_CONNECTIONS} log=$LOG_FILE"

# Wait for trycloudflare URL, then for Registered connection (edge ready)
url=""
registered=0
for _ in $(seq 1 60); do
  if [[ -z "$url" ]]; then
    url="$(extract_url)"
  fi
  if grep -q 'Registered tunnel connection' "$LOG_FILE" 2>/dev/null; then
    registered=1
  fi
  if [[ -n "$url" && "$registered" -eq 1 ]]; then
    break
  fi
  sleep 0.5
done

if [[ -z "$url" ]]; then
  echo "failed to parse https://*.trycloudflare.com from $LOG_FILE" >&2
  echo "--- last log lines ---" >&2
  tail -n 40 "$LOG_FILE" >&2 || true
  exit 1
fi

if [[ "$registered" -ne 1 ]]; then
  echo "warning: URL printed but no 'Registered tunnel connection' yet; DNS may 1033 briefly" >&2
  tail -n 20 "$LOG_FILE" >&2 || true
fi

write_url_files "$url"
echo "tunnel URL: $url"
echo "saved: $URL_FILE and $PUBLIC_URL_FILE (chmod 600)"
echo "Claude connector: ${url}/mcp"

token=""
if [[ -f "$TOKEN_FILE" ]]; then
  token="$(tr -d '[:space:]' <"$TOKEN_FILE" || true)"
fi

if [[ "$HEALTH_WAIT_SECS" -gt 0 && -n "$token" ]]; then
  echo "probing public Bearer /health up to ${HEALTH_WAIT_SECS}s (dns=${DNS_SERVER})..."
  ok=0
  deadline=$((SECONDS + HEALTH_WAIT_SECS))
  while (( SECONDS < deadline )); do
    code="$(public_health_code "$url" "$token")"
    echo "  public /health http=${code}"
    if [[ "$code" == "200" ]]; then
      ok=1
      break
    fi
    # Respect Cloudflare retry-after / settle without hammering
    sleep 5
  done
  if [[ "$ok" -eq 1 ]]; then
    echo "SMOKE_OK public Bearer /health → 200"
  else
    echo "warning: public /health did not return 200 within ${HEALTH_WAIT_SECS}s" >&2
    echo "  From this IR host FRA often returns 530/1033 while the connector is on US (iad/ord)." >&2
    echo "  Check origin metrics: curl -sS http://127.0.0.1:\$(grep -oE '127\\.0\\.0\\.1:[0-9]+' $LOG_FILE | tail -1 | cut -d: -f2)/metrics | grep tunnel_total" >&2
    echo "  Or wait / re-run; avoid rapid restarts (Cloudflare retry-after)." >&2
  fi
fi

echo "health: curl -sS -H \"Authorization: Bearer \$(tr -d '[:space:]' <${DIR}/.mcp_token)\" ${url}/health"

#!/usr/bin/env bash
# Watchdog: keep Cloudflare quick tunnel alive for sarkhati-logs MCP.
#
# From this IR host, public curls often hit FRA and get 530/1033 even when the
# connector is healthy on US (iad/ord) and Claude can reach it. So we do NOT
# restart solely on public /health 530.
#
# Restart when:
#   - cloudflared process dead
#   - log shows Lost connection / unregister
#   - metrics ha_connections == 0 (or metrics unreachable while process "alive")
#
# Optional smoke: if public Bearer /health returns 200, log success (never required).
# Quick tunnels get a NEW hostname on every restart — update Claude after restart.
# Does not touch fire engine src/ or nginx:80.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
URL_FILE="${DIR}/.tunnel_url"
PUBLIC_URL_FILE="${DIR}/.public_url"
LOG_FILE="${DIR}/.cloudflared-tunnel.log"
PID_FILE="${DIR}/.cloudflared-tunnel.pid"
TOKEN_FILE="${DIR}/.mcp_token"
WATCH_LOG="${DIR}/.tunnel-watchdog.log"
INTERVAL="${MCP_TUNNEL_WATCH_INTERVAL:-45}"
FAIL_THRESHOLD="${MCP_TUNNEL_WATCH_FAILS:-3}"
MIN_RESTART_GAP="${MCP_TUNNEL_WATCH_MIN_GAP:-300}"
DNS_SERVER="${MCP_TUNNEL_DNS:-1.1.1.1}"

umask 077
touch "$WATCH_LOG"
chmod 600 "$WATCH_LOG"

log() {
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" | tee -a "$WATCH_LOG"
}

read_token() {
  [[ -f "$TOKEN_FILE" ]] || return 1
  tr -d '[:space:]' <"$TOKEN_FILE"
}

read_base() {
  if [[ -f "$PUBLIC_URL_FILE" ]]; then
    tr -d '[:space:]' <"$PUBLIC_URL_FILE"
  elif [[ -f "$URL_FILE" ]]; then
    tr -d '[:space:]' <"$URL_FILE"
  else
    echo ""
  fi
}

pid_alive() {
  [[ -f "$PID_FILE" ]] || return 1
  local p
  p="$(tr -d '[:space:]' <"$PID_FILE" || true)"
  [[ -n "$p" ]] && kill -0 "$p" 2>/dev/null
}

metrics_base_url() {
  local addr
  addr="$(grep -oE '127\.0\.0\.1:[0-9]+' "$LOG_FILE" 2>/dev/null | tail -n1 || true)"
  [[ -n "$addr" ]] || return 1
  printf 'http://%s/metrics' "$addr"
}

ha_connections() {
  local murl raw
  murl="$(metrics_base_url)" || { echo -1; return 0; }
  raw="$(curl -sS -m 3 "$murl" 2>/dev/null | awk '/^cloudflared_tunnel_ha_connections /{print $2; exit}' || true)"
  [[ -n "$raw" ]] || { echo -1; return 0; }
  printf '%s' "${raw%%.*}"
}

log_lost_connection() {
  [[ -f "$LOG_FILE" ]] || return 1
  tail -n 40 "$LOG_FILE" 2>/dev/null | grep -qiE 'Lost connection|Unregistered tunnel|connection terminated'
}

public_health_code() {
  local base="$1" token="$2"
  local host ip code
  [[ -n "$base" && -n "$token" ]] || { printf '%s' 000; return 0; }
  host="${base#https://}"
  host="${host%%/*}"
  ip="$(dig +short "$host" A @"$DNS_SERVER" 2>/dev/null | head -n1 || true)"
  if [[ -n "$ip" ]]; then
    code="$(curl -sS -m 10 -o /dev/null -w '%{http_code}' \
      --resolve "${host}:443:${ip}" \
      -H "Authorization: Bearer ${token}" "${base}/health" 2>/dev/null || true)"
  else
    code="$(curl -sS -m 10 -o /dev/null -w '%{http_code}' \
      -H "Authorization: Bearer ${token}" "${base}/health" 2>/dev/null || true)"
  fi
  [[ -n "$code" ]] || code=000
  printf '%s' "$code"
}

do_restart() {
  local now last gap
  now="$(date +%s)"
  last=0
  if [[ -f "${DIR}/.tunnel-watchdog.last_restart" ]]; then
    last="$(tr -d '[:space:]' <"${DIR}/.tunnel-watchdog.last_restart" || echo 0)"
  fi
  gap=$((now - last))
  if (( gap < MIN_RESTART_GAP )); then
    log "restart deferred (${gap}s < min gap ${MIN_RESTART_GAP}s)"
    return 0
  fi
  printf '%s\n' "$now" >"${DIR}/.tunnel-watchdog.last_restart"
  chmod 600 "${DIR}/.tunnel-watchdog.last_restart"
  log "restarting tunnel via run-cloudflare-tunnel.sh"
  if pid_alive; then
    kill "$(tr -d '[:space:]' <"$PID_FILE")" 2>/dev/null || true
    sleep 2
  fi
  MCP_TUNNEL_HEALTH_WAIT_SECS="${MCP_TUNNEL_HEALTH_WAIT_SECS:-45}" \
    "${DIR}/run-cloudflare-tunnel.sh" || log "run-cloudflare-tunnel.sh failed (exit $?)"
  log "new url=$(read_base) — update Claude connector URL if hostname changed"
}

log "watchdog start interval=${INTERVAL}s fails=${FAIL_THRESHOLD} min_gap=${MIN_RESTART_GAP}s (FRA 530 ignored; use metrics/process)"

if ! pid_alive; then
  log "no tunnel process; starting"
  do_restart
fi

fails=0
while true; do
  sleep "$INTERVAL"
  token="$(read_token || true)"
  base="$(read_base)"
  ha="$(ha_connections)"

  if ! pid_alive; then
    log "cloudflared dead"
    fails=$((fails + FAIL_THRESHOLD))
  elif log_lost_connection; then
    log "log shows Lost connection / unregister"
    fails=$((fails + 1))
  elif [[ "$ha" == "0" || "$ha" == "-1" ]]; then
    log "metrics ha_connections=${ha} (unhealthy)"
    fails=$((fails + 1))
  else
    # Healthy connector — optional public smoke (FRA may still 530)
    fails=0
    if [[ -n "$token" && -n "$base" ]]; then
      code="$(public_health_code "$base" "$token")"
      if [[ "$code" == "200" ]]; then
        log "optional public /health 200 (FRA path ok) ha=${ha} url=${base}"
      else
        log "connector ok ha=${ha}; public /health http=${code} (FRA 530/1033 often OK for Claude US)"
      fi
    else
      log "connector ok ha=${ha}"
    fi
  fi

  if (( fails >= FAIL_THRESHOLD )); then
    log "threshold reached; restarting"
    do_restart
    fails=0
  fi
done

#!/usr/bin/env bash
# Morning live fire: login → session check → account/buying-power → fire.
# Usage (from repo root or anywhere):
#   LIVE_CONFIRM=1 scripts/live-fire.sh
# Optional overrides:
#   ISIN=IRO3NGRE0001 SYMBOL=فنقره ORDERS=4 CONNS=16 SPARE_CONNS=4
#   BURST_START=08:44:59.400 BURST_END=08:45:02 SPACING_MS=1
#   ENV_FILE=.env TOKEN_CACHE=/tmp/sarkhati-session.json
#   NICE_N=-10 MIN_BUYING_POWER=1
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

BIN="${BIN:-$ROOT/target/release/sarkhati-fire-engine}"
ENV_FILE="${ENV_FILE:-$ROOT/.env}"
TOKEN_CACHE="${TOKEN_CACHE:-/tmp/sarkhati-session.json}"
ISIN="${ISIN:-IRO3NGRE0001}"
SYMBOL="${SYMBOL:-فنقره}"
ORDERS="${ORDERS:-4}"
CONNS="${CONNS:-16}"
SPARE_CONNS="${SPARE_CONNS:-4}"
SPACING_MS="${SPACING_MS:-1}"
BURST_START="${BURST_START:-08:44:59.400}"
BURST_END="${BURST_END:-08:45:02}"
NICE_N="${NICE_N:--10}"
MIN_BUYING_POWER="${MIN_BUYING_POWER:-1}"
DAY="$(TZ=Asia/Tehran date +%F)"
REPORT="${REPORT:-$ROOT/reports/fire-${DAY}.json}"
LOG="${LOG:-$ROOT/logs/fire-${DAY}.log}"
ACCOUNT_LOG="${ACCOUNT_LOG:-$ROOT/logs/account-${DAY}.log}"
LOGIN_LOG="${LOGIN_LOG:-$ROOT/logs/login-${DAY}.log}"

mkdir -p "$ROOT/logs" "$ROOT/reports"

tehran_now() { TZ=Asia/Tehran date '+%Y-%m-%d %H:%M:%S'; }
die() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "OK: $*"; }

echo "════════════════════════════════════════"
echo " live-fire  $(tehran_now) Tehran"
echo " root=$ROOT"
echo " isin=$ISIN symbol=$SYMBOL orders=$ORDERS"
echo " burst $BURST_START → $BURST_END  spacing=${SPACING_MS}ms"
echo " conns=$CONNS spare=$SPARE_CONNS nice=$NICE_N"
echo "════════════════════════════════════════"

# Deploy freeze is 07:30–08:50 (no rebuild/rsync). Live fire itself targets ~08:45.
hm="$(TZ=Asia/Tehran date +%H%M)"
if [[ 10#$hm -ge 10#0730 && 10#$hm -lt 10#0850 ]]; then
  echo "NOTE: Tehran ${hm} is inside deploy freeze 07:30–08:50 — do not rebuild; fire binary must already exist."
fi

[[ -x "$BIN" ]] || die "missing binary: $BIN (cargo build --release first)"
[[ -f "$ENV_FILE" ]] || die "missing env file: $ENV_FILE (needs BROKER_USER / BROKER_PASS)"

# ── 1) login ──────────────────────────────────────────────
echo
echo "── 1) login ──"
if ! "$BIN" login --env-file "$ENV_FILE" --save "$TOKEN_CACHE" 2>&1 | tee "$LOGIN_LOG"; then
  die "login command failed (see $LOGIN_LOG)"
fi
grep -q 'token_ok=true' "$LOGIN_LOG" || die "login output missing token_ok=true"
grep -q "session saved →" "$LOGIN_LOG" || die "login did not save a session"
[[ -f "$TOKEN_CACHE" ]] || die "token cache missing after login: $TOKEN_CACHE"
# session file must have a non-empty access_token (never print it)
python3 - "$TOKEN_CACHE" <<'PY' || die "session JSON invalid or access_token empty"
import json, sys
path = sys.argv[1]
with open(path) as f:
    data = json.load(f)
token = data.get("access_token") or data.get("accessToken") or ""
if not isinstance(token, str) or len(token) < 20:
    raise SystemExit("bad access_token")
exp = data.get("expires_at") or data.get("expiresAt") or 0
print(f"session_ok path={path} token_len={len(token)} expires_at={exp}")
PY
ok "login done → $TOKEN_CACHE"

# ── 2) account + buying power ─────────────────────────────
echo
echo "── 2) account / buying power ──"
if ! "$BIN" account --token-cache "$TOKEN_CACHE" --env-file "$ENV_FILE" 2>&1 | tee "$ACCOUNT_LOG"; then
  die "account command failed (see $ACCOUNT_LOG)"
fi
grep -q 'account fetch OK' "$ACCOUNT_LOG" || die "account fetch not OK"
grep -q 'session source=' "$ACCOUNT_LOG" || die "session line missing from account"
# Parse T0 buying power (rial). fmt_rial may include commas/spaces.
BP_T0="$(
  python3 - "$ACCOUNT_LOG" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8", errors="replace").read().splitlines()
t0 = None
for i, line in enumerate(text):
    if "buying power" in line.lower() and "rial" in line.lower():
        for j in range(i + 1, min(i + 8, len(text))):
            m = re.search(r"T0\s+([0-9][0-9,]*)", text[j])
            if m:
                t0 = int(m.group(1).replace(",", ""))
                break
        break
if t0 is None:
    # fallback: any "T0 <number>" near the top money block
    for line in text:
        m = re.search(r"^\s*T0\s+([0-9][0-9,]*)\s*$", line)
        if m:
            t0 = int(m.group(1).replace(",", ""))
            break
if t0 is None:
    raise SystemExit("T0 not found")
print(t0)
PY
)" || die "could not parse buying-power T0 from account log"
ok "buying_power T0 = ${BP_T0} rial"
if (( BP_T0 < MIN_BUYING_POWER )); then
  die "buying power T0=${BP_T0} < MIN_BUYING_POWER=${MIN_BUYING_POWER}"
fi

# ── 3) login still valid for fire (token cache present + account worked) ──
echo
echo "── 3) session re-check ──"
[[ -f "$TOKEN_CACHE" ]] || die "token cache disappeared"
hours_left="$(
  grep -oE 'token_hours_left=[0-9.]+' "$ACCOUNT_LOG" | head -1 | cut -d= -f2 || true
)"
if [[ -n "${hours_left}" ]]; then
  python3 -c "import sys; h=float('$hours_left'); sys.exit(0 if h>0.05 else 1)" \
    || die "token_hours_left=${hours_left} too low — login again"
  ok "token_hours_left=${hours_left}"
else
  ok "token_hours_left not printed; account fetch already proved the session"
fi

# ── 4) size preview (no order) ────────────────────────────
echo
echo "── 4) size preview (no POST) ──"
"$BIN" fire --print-size \
  --isin "$ISIN" --symbol "$SYMBOL" \
  --orders "$ORDERS" \
  --token-cache "$TOKEN_CACHE" \
  --env-file "$ENV_FILE" \
  2>&1 | tee "$ROOT/logs/size-${DAY}.log" || die "print-size failed"

# ── 5) live fire ──────────────────────────────────────────
echo
echo "── 5) LIVE FIRE ──"
if [[ "${LIVE_CONFIRM:-}" != "1" ]]; then
  die "refusing live fire. Re-run with LIVE_CONFIRM=1 after reading the plan above."
fi

echo "firing at $(tehran_now) Tehran → report=$REPORT log=$LOG"
set +e
nice -n "$NICE_N" "$BIN" fire \
  --isin "$ISIN" --symbol "$SYMBOL" --confirm \
  --orders "$ORDERS" \
  --spacing-ms "$SPACING_MS" --conns "$CONNS" --spare-conns "$SPARE_CONNS" \
  --burst-start "$BURST_START" --burst-end "$BURST_END" \
  --token-cache "$TOKEN_CACHE" \
  --env-file "$ENV_FILE" \
  --report "$REPORT" \
  2>&1 | tee "$LOG"
rc=${PIPESTATUS[0]}
set -e

echo
if [[ $rc -ne 0 ]]; then
  die "fire exited $rc (see $LOG)"
fi
ok "fire finished exit=0"
ok "report → $REPORT"
ok "log → $LOG"
exit 0

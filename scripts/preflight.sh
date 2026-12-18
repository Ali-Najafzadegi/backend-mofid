#!/usr/bin/env bash
# Morning read-only preflight. No order POST.
set -u
cd "$(dirname "$0")/.."
ISIN="${1:-}"
SYMBOL="${SYMBOL:-فخوز1}"
if [[ -z "$ISIN" ]]; then
  echo "usage: scripts/preflight.sh ISIN" >&2
  exit 2
fi
mkdir -p logs reports
fail=0
echo "Tehran $(TZ=Asia/Tehran date '+%Y-%m-%d %H:%M:%S')"
hm=$(TZ=Asia/Tehran date +%H%M)
if [[ 10#$hm -ge 10#0830 && 10#$hm -lt 10#1400 ]]; then
  echo "STOP Tehran is ${hm}; no further live reads"
  echo "FAIL"
  exit 1
fi
cargo test --offline --test server_env -- --test-threads=1 || fail=1
if [[ "$fail" -eq 0 ]]; then
  LIVE_READONLY=1 ISIN="$ISIN" SYMBOL="$SYMBOL" \
    cargo test --offline --test server_env live_readonly_preflight -- --ignored --test-threads=1 \
    || fail=1
fi
if [[ "$fail" -eq 0 ]]; then
  ./target/release/sarkhati-fire-engine fire --print-size \
    --isin "$ISIN" --symbol "$SYMBOL" || fail=1
fi
if [[ "$fail" -eq 0 ]]; then
  chronyc tracking || fail=1
fi
if [[ "$fail" -eq 0 ]]; then
  echo "PASS"
  exit 0
fi
echo "FAIL"
exit 1

#!/usr/bin/env bash
# Offline verification of the clock-offset fix. Safe on every server.
# No network. Does not run `fire --confirm`.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PASS=0
FAIL=0
step() {
  local name="$1" status="$2"
  if [[ "$status" == "PASS" ]]; then
    echo "PASS  $name"
    PASS=$((PASS + 1))
  else
    echo "FAIL  $name"
    FAIL=$((FAIL + 1))
  fi
}

echo "=== verify_offset_fix ==="
echo "hostname: $(hostname)"
echo "nproc:    $(nproc)"
echo "git log:  $(git log -1 --oneline)"
echo "git status --short:"
git status --short || true
echo

# 1) Source symbols present
SYMBOLS_OK=1
for pat in \
  'CLOCK_SANITY_MAX_MS: f64 = 50.0' \
  'apply_sanitize_offset' \
  'OffsetSource' \
  'SARKHATI_OFFSET_MS' \
  'sent_local_ms' \
  'engine_build'
do
  if ! grep -R --include='*.rs' -n -F "$pat" src/ build.rs >/dev/null 2>&1; then
    echo "  missing symbol: $pat"
    SYMBOLS_OK=0
  fi
done
if [[ "$SYMBOLS_OK" -eq 1 ]]; then
  step "source symbols present" PASS
else
  step "source symbols present" FAIL
fi

# 2) Release build
if cargo build --release --offline; then
  step "cargo build --release" PASS
else
  step "cargo build --release" FAIL
fi

BIN="$ROOT/target/release/sarkhati-fire-engine"
SHA="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"

# 3) --version matches commit; binary newer than src/
VERSION_OK=1
if [[ ! -x "$BIN" ]]; then
  VERSION_OK=0
  echo "  binary missing: $BIN"
else
  VER_OUT="$("$BIN" --version 2>&1 || true)"
  echo "  --version: $VER_OUT"
  if ! grep -q "$SHA" <<<"$VER_OUT"; then
    echo "  version does not contain commit SHA $SHA"
    VERSION_OK=0
  fi
  BIN_MTIME=$(stat -c %Y "$BIN")
  while IFS= read -r -d '' f; do
    SRC_MTIME=$(stat -c %Y "$f")
    if (( SRC_MTIME > BIN_MTIME )); then
      echo "  stale binary vs $f"
      VERSION_OK=0
      break
    fi
  done < <(find src -type f -print0)
fi
if [[ "$VERSION_OK" -eq 1 ]]; then
  step "--version SHA + binary newer than src/" PASS
else
  step "--version SHA + binary newer than src/" FAIL
fi

# 4) offset_fix_ tests only
if cargo test --offline offset_fix_ -- --test-threads=1; then
  step "cargo test offset_fix_" PASS
else
  step "cargo test offset_fix_" FAIL
fi

# 5) Offline CLI checks
CLI_OK=1
for sub in fire probe; do
  HELP="$("$BIN" "$sub" --help 2>&1 || true)"
  if ! grep -q -- '--offset-ms' <<<"$HELP"; then
    echo "  $sub --help missing --offset-ms"
    CLI_OK=0
  fi
done
NEG_ERR="$("$BIN" fire --offset-ms -12.5 --symbol x --isin IRO1TEST0001 2>&1 || true)"
if grep -qiE 'invalid value|not a valid|parse' <<<"$NEG_ERR"; then
  # clap rejected the negative number — not allowed.
  echo "  --offset-ms -12.5 was rejected by the parser"
  CLI_OK=0
fi
ABC_STATUS=0
"$BIN" fire --offset-ms abc --symbol x --isin IRO1TEST0001 --dry-run --base-url http://127.0.0.1:9 >/tmp/offset_abc.out 2>&1 || ABC_STATUS=$?
if [[ "$ABC_STATUS" -eq 0 ]]; then
  echo "  --offset-ms abc unexpectedly succeeded"
  CLI_OK=0
fi
if ! grep -qiE 'invalid|offset-ms|parse' /tmp/offset_abc.out; then
  echo "  --offset-ms abc unclear error:"
  cat /tmp/offset_abc.out
  CLI_OK=0
fi
if [[ "$CLI_OK" -eq 1 ]]; then
  step "offline CLI --offset-ms checks" PASS
else
  step "offline CLI --offset-ms checks" FAIL
fi

# 6) SARKHATI_OFFSET_MS from .env
if [[ -f .env ]]; then
  VAL="$(grep -E '^[[:space:]]*(export[[:space:]]+)?SARKHATI_OFFSET_MS=' .env | tail -n1 | sed -E 's/^[^=]+=//; s/^["'\'']//; s/["'\'']$//' || true)"
  if [[ -n "${VAL:-}" ]]; then
    echo "SARKHATI_OFFSET_MS from .env: $VAL"
  else
    echo "SARKHATI_OFFSET_MS from .env: not set"
  fi
else
  echo "SARKHATI_OFFSET_MS from .env: not set (.env missing)"
fi
step "report SARKHATI_OFFSET_MS from .env" PASS

echo
echo "=== summary: $PASS passed, $FAIL failed ==="
if [[ "$FAIL" -gt 0 ]]; then
  echo "OVERALL FAIL"
  exit 1
fi
echo "OVERALL PASS"
exit 0

#!/usr/bin/env bash
# Operator wrapper for the separate draft-fire motor.
# Resolves the repo root from this file (scripts/draft-fire -> repo).
# Sources draft-fire.env only. Never sources the repo .env.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

if [[ -f "$ROOT/draft-fire.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/draft-fire.env"
  set +a
elif [[ -f "$ROOT/scripts/draft-fire/draft-fire.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/scripts/draft-fire/draft-fire.env"
  set +a
fi

CONFIG=${DRAFT_FIRE_CONFIG:-$ROOT/draft-fire.toml}
ACCOUNT=${DRAFT_FIRE_ACCOUNT:-lab}

usage() {
  cat <<'EOF'
استفاده: ./scripts/draft-fire/draft-fire.sh <فرمان>

۱. فایل scripts/draft-fire/config.example.toml را به draft-fire.toml کپی کنید و symbols، prices، qty، fire_at و token_cache را ویرایش کنید.
۲. یک توکن JSON تازه در همان مسیر بگذارید. توکن را در .env نگذارید.
۳. ./scripts/draft-fire/draft-fire.sh check
۴. ./scripts/draft-fire/draft-fire.sh test
۵. فرمان‌های خشک: create، list، arm، send-batch، send-one، report. این فرمان‌ها نباید سفارش ثبت کنند.
۶. سفارش واقعی به dry_run=false در toml به‌علاوه --live --confirm و DRAFT_FIRE_LAB=LAB-BATCH-1 (دو پیش‌نویس qty=1، یک گروه) یا LAB-SEND-1 (یک پیش‌نویس qty=1) نیاز دارد. ارسال بازار موتور آتش صبح نیست.
۷. login یک کد ملی جدا در draft-accounts/<name>/.env می‌خواهد (DRAFT_NATIONAL_ID و DRAFT_PASS). نشست موتور صبح را نمی‌نویسد. لینک به /root/accts رد می‌شود.
EOF
}

# Refuse --live unless DRAFT_FIRE_LAB is exactly the expected lab tag.
refuse_unless_lab() {
  local expected="$1"
  shift
  local arg
  for arg in "$@"; do
    if [[ "$arg" == "--live" ]]; then
      if [[ "${DRAFT_FIRE_LAB:-}" != "$expected" ]]; then
        printf '%s\n' "رد شد: برای --live باید DRAFT_FIRE_LAB دقیقاً ${expected} باشد. سفارشی فرستاده نشد." >&2
        exit 2
      fi
      return 0
    fi
  done
}

if [[ $# -eq 0 ]]; then
  usage
  exit 0
fi

cmd="$1"
shift

case "$cmd" in
  help|-h|--help)
    usage
    exit 0
    ;;
  login)
    if [[ $# -eq 0 || -z "${1:-}" ]]; then
      printf '%s\n' "رد شد: login نام حساب می‌خواهد." >&2
      usage >&2
      exit 2
    fi
    exec python3 "$ROOT/scripts/draft-fire/login_account.py" --root "$ROOT" --name "$1"
    ;;
  check)
    python3 "$ROOT/scripts/draft-fire/env_check.py" \
      --token-file "${DRAFT_FIRE_TOKEN_FILE:-$ROOT/draft-accounts/lab/token-cache}" \
      --config "$CONFIG"
    ;;
  test)
    cd /tmp && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s "$ROOT/scripts/draft-fire/tests" -q
    ;;
  mock)
    exec python3 "$ROOT/scripts/draft-fire/oms_mock.py"
    ;;
  create)
    exec python3 "$ROOT/scripts/draft-fire/run.py" -c "$CONFIG" create
    ;;
  create-commit)
    exec python3 "$ROOT/scripts/draft-fire/run.py" -c "$CONFIG" create --commit-create
    ;;
  list)
    exec python3 "$ROOT/scripts/draft-fire/run.py" -c "$CONFIG" list --account "$ACCOUNT"
    ;;
  arm)
    exec python3 "$ROOT/scripts/draft-fire/run.py" -c "$CONFIG" arm
    ;;
  send-batch)
    refuse_unless_lab LAB-BATCH-1 "$@"
    exec python3 "$ROOT/scripts/draft-fire/run.py" -c "$CONFIG" send-batch "$@"
    ;;
  send-one)
    refuse_unless_lab LAB-SEND-1 "$@"
    exec python3 "$ROOT/scripts/draft-fire/run.py" -c "$CONFIG" send-sequential "$@"
    ;;
  report)
    exec python3 "$ROOT/scripts/draft-fire/run.py" -c "$CONFIG" report --account "$ACCOUNT"
    ;;
  *)
    printf '%s\n' "فرمان ناشناخته: ${cmd}" >&2
    usage >&2
    exit 2
    ;;
esac

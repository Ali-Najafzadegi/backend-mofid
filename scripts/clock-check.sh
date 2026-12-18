#!/bin/bash
# Clock check before a fire. Read-only: asks chrony, the NTP servers and the
# broker's server-time. Never touches the order endpoint, changes nothing on
# the system clock or in chrony.
#
#   scripts/clock-check.sh            # check; broker measured with the first account that has a session
#   scripts/clock-check.sh A4         # check; broker measured with A4's session
#   scripts/clock-check.sh --log      # append one line to logs/clock-YYYY-MM-DD.log (used by the timer)
#
# Checks (exit 0 = CLOCK OK, 1 = CLOCK NOT OK):
#   1  chrony Leap status Normal and |System time| < 1 ms
#   2  both followed servers have Reach 377 and differ by < 1 ms
#   3  last clock update less than 128 s ago
#   4  |broker offset| ≤ 15 ms, and within 2 ms of this morning's prior oms-clock
#   5  uptime above 1 day, otherwise a warning (does not fail the check)
#
# offset = OMS/server-time − local mid-point (same as engine CLOCK raw / oms-clock).
# (The engine's own --dry-run contacts nobody, so it cannot give this number.)
#
# Log line (--log), all values in milliseconds:
#   time              local time of the line
#   system_time       this server minus NTP time, as chrony sees it (+ = ahead)
#   last_offset       chrony's correction at its last update (+ = we were ahead)
#   followed_offsets  this server minus each followed server (+ = ahead)
#   raw               broker offset as above; null when it could not be measured
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
BIN=${FIRE_BIN:-$ROOT/target/release/sarkhati-fire-engine-11}
ACCTS=${FIRE_ACCTS:-/root/accts}
LOGDIR=${CLOCK_LOG_DIR:-$ROOT/logs}
FOLLOWED="85.15.1.26 82.99.218.30"
OFFSET_ABS_MAX=15
OFFSET_DRIFT_MAX=2

mode=check
acct=
for a in "$@"; do
    case "$a" in
        --log) mode=log ;;
        A[0-9]|A[0-9][0-9]) acct=$a ;;
        *) sed -n '2,8p' "$0"; exit 2 ;;
    esac
done

# stay off the cpus the engines are pinned to (2, 4, ... 22)
taskset -cp 0,1 $$ > /dev/null 2>&1 || true

# broker_raw <acct> <samples> <spacing ms> <warm seconds> <conns>  ->  "<raw ms> <round trip ms> <n>"
broker_raw() {
    local tok=$ACCTS/$1/token-cache rep rc=1
    [ -s "$tok" ] || return 2
    rep=$(mktemp /tmp/clock-check.XXXXXX)
    if timeout 60 "$BIN" warm-probe --warm-path '/easy/api/account/server-time/{client_ms}' --ntp \
            --samples "$2" --spacing-ms "$3" --duration-s "$4" --conns "$5" \
            --token-cache "$tok" --report "$rep" > /dev/null 2>&1; then
        python3 - "$rep" <<'PY' && rc=0
import json, statistics as st, sys
t = json.load(open(sys.argv[1]))['ntp']['samples_table']
if len(t) < 5:
    sys.exit(1)
# mid-point offset (engine / oms-clock convention), keep lowest-RTT 10%
rows = sorted(t, key=lambda x: x['rtt_ms'])
kept = rows[:max(5, int(len(rows) * 0.1 + 0.999))]
print('%.2f %.2f %d' % (st.median(x['offset_ms'] for x in kept),
                        kept[0]['rtt_ms'], len(t)))
PY
    fi
    rm -f "$rep"
    return $rc
}

accounts_with_session() {
    local n
    for n in 1 2 3 4 5 6 7 8 9 10 11; do
        [ -s "$ACCTS/A$n/token-cache" ] && echo "A$n"
    done
}

stamp=$(date '+%Y-%m-%dT%H:%M:%S.%3N%:z')
trk=$(chronyc -n -c tracking 2> /dev/null)
src=$(chronyc -n -c sources 2> /dev/null)

# ---------------------------------------------------------------- log mode
if [ "$mode" = log ]; then
    if [ -z "$acct" ]; then
        list=($(accounts_with_session))
        # a different account each minute, so no account is asked more than once in ten minutes
        [ ${#list[@]} -gt 0 ] && acct=${list[$(( (10#$(date +%H) * 60 + 10#$(date +%M)) % ${#list[@]} ))]}
    fi
    raw=; note=
    if [ -z "$acct" ]; then
        note="no session"
    elif r=$(broker_raw "$acct" 20 200 1 1); then
        raw=${r%% *}
    else
        note="broker probe failed with $acct"
    fi
    mkdir -p "$LOGDIR"
    python3 - "$trk" "$src" "$raw" "$acct" "$note" "$FOLLOWED" "$stamp" >> "$LOGDIR/clock-$(date +%F).log" <<'PY'
import json, sys
trk, src, raw, acct, note, followed, stamp = sys.argv[1:8]
line = {'time': stamp,
        'system_time': None, 'last_offset': None, 'followed_offsets': {}, 'raw': None}
f = trk.split(',')
if len(f) >= 14:
    line['system_time'] = round(-float(f[4]) * 1000, 4)
    line['last_offset'] = round(float(f[5]) * 1000, 4)
    if f[13] != 'Normal':
        note = (note + '; ' if note else '') + 'leap ' + f[13]
else:
    note = (note + '; ' if note else '') + 'chrony did not answer'
for row in src.splitlines():
    p = row.split(',')
    if len(p) >= 10 and p[2] in followed.split():
        line['followed_offsets'][p[2]] = round(float(p[7]) * 1000, 4)
if raw:
    line['raw'] = float(raw)
    line['raw_acct'] = acct
if note:
    line['note'] = note
print(json.dumps(line, ensure_ascii=False))
PY
    exit 0
fi

# -------------------------------------------------------------- check mode
bad=0
warn=0
say() { printf '  %-8s %s\n' "$1" "$2"; }

echo "== chrony  $(date '+%H:%M:%S')"
chronyc -n tracking 2>&1 | grep -E 'Reference ID|Ref time|System time|Last offset|RMS offset|Leap status' | sed 's/^/  /'
chronyc -n sources 2>&1 | grep -E '^\^' | sed 's/^/  /'

echo "== NTP servers (this server minus each)"
python3 - 85.15.1.26 82.99.218.30 194.225.150.25 62.60.129.188 <<'PY'
import socket, struct, sys, time
D = 2208988800
def once(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(1.0)
    try:
        t1 = time.time()
        s.sendto(b'\x23' + 47 * b'\0', (ip, 123))
        d, _ = s.recvfrom(128)
        t4 = time.time()
    finally:
        s.close()
    f = struct.unpack('!12I', d[:48])
    t2 = f[8] - D + f[9] / 2**32
    t3 = f[10] - D + f[11] / 2**32
    return (t4 - t1) - (t3 - t2), ((t1 + t4) - (t2 + t3)) / 2
for ip in sys.argv[1:]:
    best = None
    for _ in range(5):
        try:
            r = once(ip)
        except OSError:
            continue
        if best is None or r[0] < best[0]:
            best = r
        time.sleep(0.05)
    note = '' if ip in ('85.15.1.26', '82.99.218.30') else '   (not followed, for information)'
    if best is None:
        print('  %-16s no answer%s' % (ip, note))
    else:
        print('  %-16s %+8.2f ms   rtt %.2f ms%s' % (ip, best[1] * 1000, best[0] * 1000, note))
PY

echo "== broker (Mofid server-time over a warm connection)"
[ -n "$acct" ] || acct=$(accounts_with_session | head -1)
raw=
if [ -z "$acct" ] || [ ! -s "$ACCTS/$acct/token-cache" ]; then
    echo "  no session (log in first)"
elif r=$(broker_raw "$acct" 80 120 3 2); then
    set -- $r
    raw=$1
    echo "  $acct: raw $(printf '%+.2f' "$raw") ms (n=$3, round trip $2 ms)"
else
    echo "  broker probe failed with $acct (session expired? log in again)"
fi

echo "== checks"
# 1
IFS=, read -r _ ref _ reftime corr _ _ _ _ _ _ _ _ leap <<< "$trk"
sys_ms=$(awk -v c="${corr:-}" 'BEGIN { if (c == "") print "nan"; else printf "%.3f", (c < 0 ? -c : c) * 1000 }')
if [ "${leap:-}" = Normal ] && awk -v v="$sys_ms" 'BEGIN { exit !(v != "nan" && v < 1.0) }'; then
    say ok "1  Leap Normal, system time ${sys_ms} ms from NTP (limit 1 ms)"
else
    say PROBLEM "1  Leap '${leap:-no answer from chrony}', system time ${sys_ms} ms from NTP (needs Normal and under 1 ms)"; bad=1
fi
case " $FOLLOWED " in
    *" ${ref:-none} "*) ;;
    *) say PROBLEM "1  chrony is following '${ref:-nothing}', not one of: $FOLLOWED"; bad=1 ;;
esac
# 2
two=$(awk -F, -v want="$FOLLOWED" '
    BEGIN { n = split(want, w, " "); for (i = 1; i <= n; i++) { reach[w[i]] = "missing"; off[w[i]] = "" } }
    ($3 in reach) { reach[$3] = $6; off[$3] = $8 * 1000 }
    END {
        ok = 1; txt = ""
        for (i = 1; i <= n; i++) { txt = txt w[i] " Reach=" reach[w[i]] "  "; if (reach[w[i]] != "377") ok = 0 }
        if (off[w[1]] == "" || off[w[2]] == "") { printf "0|%sdifference unknown\n", txt; exit }
        d = off[w[1]] - off[w[2]]; if (d < 0) d = -d
        if (d >= 1.0) ok = 0
        printf "%d|%sdifference %.3f ms\n", ok, txt, d
    }' <<< "$src")
if [ "${two%%|*}" = 1 ]; then
    say ok "2  ${two#*|} (needs 377 and under 1 ms)"
else
    say PROBLEM "2  ${two#*|} (needs 377 and under 1 ms)"; bad=1
fi
# 3
age=$(awk -v t="${reftime:-0}" -v now="$(date +%s.%N)" 'BEGIN { printf "%.0f", now - t }')
if [ -n "${reftime:-}" ] && [ "$age" -lt 128 ] && [ "$age" -ge -1 ]; then
    say ok "3  last clock update ${age} s ago (limit 128 s)"
else
    say PROBLEM "3  last clock update ${age} s ago (limit 128 s)"; bad=1
fi
# 4  |offset| ≤ 15 ms, and ≤ 2 ms from this morning's prior oms-clock measurement
prior=
if [ -f "$LOGDIR/oms-clock-$(date +%F).log" ]; then
    prior=$(python3 - "$LOGDIR/oms-clock-$(date +%F).log" <<'PY'
import json, sys
last = None
for line in open(sys.argv[1], encoding="utf-8", errors="replace"):
    line = line.strip()
    if not line:
        continue
    try:
        o = json.loads(line)
    except ValueError:
        continue
    if o.get("ok") and isinstance(o.get("offset_ms"), (int, float)):
        last = float(o["offset_ms"])
print("" if last is None else "%.4f" % last)
PY
)
fi
if [ -z "$raw" ]; then
    say PROBLEM "4  broker offset not measured"; bad=1
elif ! awk -v v="$raw" -v m="$OFFSET_ABS_MAX" 'BEGIN { v = (v < 0 ? -v : v); exit !(v <= m) }'; then
    say PROBLEM "4  offset $(printf '%+.2f' "$raw") ms, |offset| > ${OFFSET_ABS_MAX} ms"; bad=1
elif [ -n "$prior" ] && ! awk -v a="$raw" -v b="$prior" -v m="$OFFSET_DRIFT_MAX" 'BEGIN {
    d = a - b; if (d < 0) d = -d; exit !(d <= m)
}'; then
    say PROBLEM "4  offset $(printf '%+.2f' "$raw") ms drifts $(python3 -c "print(abs(float('$raw')-float('$prior')))") ms from morning prior $(printf '%+.2f' "$prior") (limit ${OFFSET_DRIFT_MAX} ms)"; bad=1
else
    if [ -n "$prior" ]; then
        say ok "4  offset $(printf '%+.2f' "$raw") ms (|offset|≤${OFFSET_ABS_MAX}, Δ morning prior $(python3 -c "print('%.2f' % abs(float('$raw')-float('$prior')))") ≤${OFFSET_DRIFT_MAX})"
    else
        say ok "4  offset $(printf '%+.2f' "$raw") ms (|offset|≤${OFFSET_ABS_MAX}; no prior oms-clock line yet today)"
    fi
fi
# 5
up=$(awk '{ printf "%.0f", $1 }' /proc/uptime)
up_txt=$(awk -v s="$up" 'BEGIN { printf "%dd %dh %dm", s / 86400, (s % 86400) / 3600, (s % 3600) / 60 }')
if [ "$up" -gt 86400 ]; then
    say ok "5  uptime $up_txt"
else
    say WARNING "5  ریبوت اخیر: uptime $up_txt (under 1 day)"; warn=1
fi

echo
if [ "$bad" != 0 ]; then
    echo "CLOCK NOT OK"
elif [ "$warn" != 0 ]; then
    echo "CLOCK OK (with a warning)"
else
    echo "CLOCK OK"
fi
exit "$bad"

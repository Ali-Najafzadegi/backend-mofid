#!/usr/bin/env bash
# One tmux window per account, each with its own burst time.
# Everything is read from one file: fire-plan.conf in the repo root.
#
#   scripts/fire-tmux.sh check        show the plan, start nothing
#   scripts/fire-tmux.sh start        open the tmux session: window 0 = status, then one window per account
#   scripts/fire-tmux.sh attach       go to the session
#   scripts/fire-tmux.sh status       one line per account
#   scripts/fire-tmux.sh one A3       run only that account here, in this terminal
#   scripts/fire-tmux.sh stop         close the session
#   scripts/fire-tmux.sh layout       print each slot's cpus, read delay, and engine argv; start nothing
#
# `-f <file>` before the command reads another plan file.
#
# Packing follows plan order (the line's position, starting at 1), not the account number.
# cpu0 and cpu1 stay system cpus. With N accounts and C = nproc --all:
#   pair   N <= (C-2)/2   scheduler 2k, exclusive io 2k+1, --io-core, no --pump (spin)
#   dense  bigger N, up to C-2
#          one exclusive scheduler cpu each (2 .. N+1)
#          shared IO on the leftover cpus, or on 0,1 plus any single leftover
#          --io-cpus and --pump block
# A dense morning needs scripts/fire-host-prep.sh apply first, and restore after.
# Settings: late_limit (default 25, --late-limit-ms), fifo (default 0 = off;
# 1..99 passes --scheduler-fifo). The engine honours fifo only when
# kernel.sched_rt_runtime_us is -1 (fire-host-prep.sh apply --fifo).
#
# One process per account, never per symbol. A line is:
#   A1  08:44:59.096  [end]
# Symbols, optional, one to three, highest priority first:
#   sym <ISIN> <symbol> <qty>
#   ISIN is IR plus 10 letters or digits. qty is a positive integer or max.
#   sym lines before the first account are the default list.
#   sym lines after an account replace that list for that account (indent optional).
# An account with no list of its own and no default list uses the global isin/symbol
# and the same --isin/--symbol argv as before. Slot lines such as A1-AB are refused.
# leg_mode = all | rotate (default all) is passed as --leg-mode on the sym-list path.
# leg_hold = off | on (default off). on passes --leg-hold-inflight after --leg-mode.
# leg_hold_max = <ms> (optional, 1..5000) is only valid with leg_hold = on and
# passes --leg-hold-max-ms. off = every rung is sent, a symbol may be bought
# twice when the broker answers slowly; on = a rung is skipped while the
# previous order of that symbol is unanswered.
# A plan that uses any sym list needs an engine whose `fire --help` lists --leg.
# leg_hold = on also needs --leg-hold-inflight.
# Set bin = target/release/sarkhati-fire-engine-13.
# check, status, and layout print each account's resolved symbols when the plan has any.
#
# FIRE_NPROC pretends the host has that many cpus (layout tests).
# FIRE_HELP_FILE is used instead of `<engine> fire --help` to see which flags the binary has.
# layout may run without the binary file when FIRE_HELP_FILE is set.
# FIRE_ROOT relocates the repo root. reports/ and logs/ are read under it.
# `one <account> [--again] --dry` prints the rerun decision and the engine argv,
# then exits. It does not fire, rename reports, create directories, or check
# credentials. It is print-only.
# A sym-list account reads today's reports and today's logs, the canonical file
# and every .prev-* of each. `one` already renames a non-empty report and log
# to .prev-HHMMSS before the engine writes the canonical file again. A sit line
# with isin= is a sit even when the report was never written. A sit line with
# no isin= refuses that account. Legacy accounts still look only at the
# canonical report for "outcome": "sit".
set -u

usage() {
    local line
    while IFS= read -r line; do
        [ "$line" = "set -u" ] && break
        case "$line" in
            '#!'*) continue ;;
            '#'*)
                line=${line#\#}
                line=${line# }
                printf '%s\n' "$line"
                ;;
        esac
    done < "$SELF"
}

SELF=$(readlink -f "$0")
ROOT=${FIRE_ROOT:-$(dirname "$(dirname "$SELF")")}
CONF=
if [ "${1:-}" = "-f" ]; then
    [ -n "${2:-}" ] || { echo "-f needs a file" >&2; exit 2; }
    CONF=$(readlink -f "$2")
    shift 2
fi
CONF_GIVEN=$CONF
CONF=${CONF:-$ROOT/fire-plan.conf}

WARM_AHEAD_MS=120000   # the engine opens its connections this long before the burst
READ_GAP_MS=3000       # slot N reads buying power (N-1) gaps after slot 1; capped so the last gap stays within 60 s
# cpu0+1 for tmux/watch and, in a full dense pack, the shared IO threads.
# Pair mode is today's layout and assumes these two system cpus: sched=2k, io=2k+1.
SYS_CPUS=2
HOST_PREP_STATE=/run/sarkhati-host-prep/applied
PACK_MODE=pair
IO_SET=
CPUS=0
HAS_SLOTS=0            # 1 when any multi-symbol slot line was parsed
LAYOUT_ONLY=0
CAPS_DONE=0
HAS_LATE=0
HAS_FIFO=0
HAS_IO_CPUS=0
HAS_PUMP=0
HAS_LEG=0
HAS_LEG_MODE=0
HAS_LEG_HOLD=0
PLAN_HAS_SYMS=0
NEEDS_LEGS=0
DEFAULT_LEGS=

declare -A SET=(
    [isin]="" [symbol]="" [orders]=1 [conns]=4 [spare]=1 [spacing]=340 [window]=1120
    [session]=acc [bin]=target/release/sarkhati-fire-engine-12 [accounts_dir]=/root/accts
    [env_file]=.env [extra]="" [late_limit]=25 [fifo]=0 [leg_mode]=all
    [leg_hold]=off [leg_hold_max]=""
)
declare -A OWN_LEGS=()
declare -A ACCT_LINE=()
declare -A START=() END=() ACCOUNT=() SLOT_ISIN=() SLOT_SYMBOL=() SLOT_QTY=()
IDS=()
ARGV=()
SKIP_ISINS=""

die() { echo "ERROR: $*" >&2; exit 1; }
tm() { tmux ${FIRE_TMUX_SOCKET:+-L "$FIRE_TMUX_SOCKET"} "$@"; }
today() { TZ=Asia/Tehran date +%F; }
now_ms() { to_ms "$(TZ=Asia/Tehran date +%H:%M:%S.%3N)"; }
abs() { case "$1" in /*) echo "$1" ;; *) echo "$ROOT/$1" ;; esac; }

# HH:MM:SS or HH:MM:SS.mmm -> HH:MM:SS.mmm, or nothing when it is not a time.
norm_time() {
    local t=$1
    [[ $t =~ ^([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,3})?$ ]] || return 1
    local frac=${t#*.}
    [ "$frac" = "$t" ] && frac=""
    while [ ${#frac} -lt 3 ]; do frac="${frac}0"; done
    echo "${t%%.*}.$frac"
}

to_ms() {
    local t=$1
    echo $(( 10#${t:0:2} * 3600000 + 10#${t:3:2} * 60000 + 10#${t:6:2} * 1000 + 10#${t:9:3} ))
}

from_ms() {
    local ms=$1
    printf '%02d:%02d:%02d.%03d\n' $((ms / 3600000)) $((ms / 60000 % 60)) $((ms / 1000 % 60)) $((ms % 1000))
}

# Positive integer (leading zeros allowed) or the literal max. 0 is rejected.
qty_ok() {
    local q=$1
    [ "$q" = max ] && return 0
    [[ $q =~ ^[0-9]+$ ]] || return 1
    [[ $q =~ [1-9] ]] || return 1
    return 0
}

die_leg() {
    local lineno=$1 who=$2 msg=$3 label
    if [ "$who" = default ]; then
        label="default symbol list"
    else
        label=$who
    fi
    die "$CONF line $lineno: $label: $msg"
}

# Append one validated leg. who is "default" or an account id.
accept_leg() {
    local who=$1 isin=$2 sym=$3 qty=$4 lineno=$5
    local blob="" count=0 rec got recnew
    if [ "$who" = default ]; then
        blob=$DEFAULT_LEGS
    else
        blob=${OWN_LEGS[$who]:-}
    fi
    if [ -n "$blob" ]; then
        while IFS= read -r rec; do
            [ -z "$rec" ] && continue
            count=$((count + 1))
            got=${rec%%$'\x1f'*}
            if [ "$got" = "$isin" ]; then
                die_leg "$lineno" "$who" "lists ISIN $isin twice"
            fi
        done <<< "$blob"
    fi
    if [ "$count" -ge 3 ]; then
        die_leg "$lineno" "$who" "has more than 3 symbols"
    fi
    recnew=$(printf '%s\x1f%s\x1f%s' "$isin" "$sym" "$qty")
    if [ -z "$blob" ]; then
        blob=$recnew
    else
        blob+=$'\n'"$recnew"
    fi
    if [ "$who" = default ]; then
        DEFAULT_LEGS=$blob
    else
        OWN_LEGS[$who]=$blob
    fi
    PLAN_HAS_SYMS=1
}

# Own sym lines, else the default list, else nothing (global isin/symbol).
resolved_blob() {
    local id=$1
    if [ -n "${OWN_LEGS[$id]:-}" ]; then
        printf '%s' "${OWN_LEGS[$id]}"
    elif [ -n "$DEFAULT_LEGS" ]; then
        printf '%s' "$DEFAULT_LEGS"
    fi
}

load_conf() {
    [ -f "$CONF" ] || die "plan file $CONF does not exist"
    local line n=0 key val id t acct isin sym qty cur_id="" who _k
    HAS_SLOTS=0
    PLAN_HAS_SYMS=0
    NEEDS_LEGS=0
    DEFAULT_LEGS=
    for _k in "${!OWN_LEGS[@]}"; do unset "OWN_LEGS[$_k]"; done
    for _k in "${!ACCT_LINE[@]}"; do unset "ACCT_LINE[$_k]"; done
    while IFS= read -r line || [ -n "$line" ]; do
        n=$((n + 1))
        line=${line%%#*}
        line=${line//$'\r'/}
        line="${line#"${line%%[![:space:]]*}"}"
        line="${line%"${line##*[![:space:]]}"}"
        [ -z "$line" ] && continue
        if [[ $line =~ ^([a-z_]+)[[:space:]]*=[[:space:]]*(.*)$ ]]; then
            key=${BASH_REMATCH[1]}
            val=${BASH_REMATCH[2]}
            [[ -v SET[$key] ]] || die "$CONF line $n: unknown setting '$key'"
            SET[$key]=$val
        # Multi-symbol slot: slot_id account isin symbol qty start [end]
        elif [[ $line =~ ^([A-Za-z0-9_-]+)[[:space:]]+(A[1-9][0-9]?)[[:space:]]+([^[:space:]]+)[[:space:]]+([^[:space:]]+)[[:space:]]+([0-9]+)[[:space:]]+([^[:space:]]+)([[:space:]]+([^[:space:]]+))?$ ]]; then
            # Copy rematch before any further =~ (which would clobber it under set -u).
            id=${BASH_REMATCH[1]}
            acct=${BASH_REMATCH[2]}
            isin=${BASH_REMATCH[3]}
            sym=${BASH_REMATCH[4]}
            qty=${BASH_REMATCH[5]}
            local start_raw=${BASH_REMATCH[6]} end_raw=${BASH_REMATCH[8]-}
            [[ -v START[$id] ]] && die "$CONF line $n: slot '$id' is listed twice"
            t=$(norm_time "$start_raw") || die "$CONF line $n: '$start_raw' is not a time like 08:44:59.200"
            START[$id]=$t
            ACCOUNT[$id]=$acct
            SLOT_ISIN[$id]=$isin
            SLOT_SYMBOL[$id]=$sym
            SLOT_QTY[$id]=$qty
            if [ -n "$end_raw" ]; then
                t=$(norm_time "$end_raw") || die "$CONF line $n: '$end_raw' is not a time like 08:45:00.320"
                END[$id]=$t
            fi
            IDS+=("$id")
            HAS_SLOTS=1
        # sym ISIN symbol qty. Before the first account: the default list.
        # After an account: that account's list, which replaces the default.
        elif [[ $line =~ ^sym[[:space:]]+([^[:space:]]+)[[:space:]]+([^[:space:]]+)[[:space:]]+([^[:space:]]+)$ ]]; then
            isin=${BASH_REMATCH[1]}
            sym=${BASH_REMATCH[2]}
            qty=${BASH_REMATCH[3]}
            who=default
            [ -n "$cur_id" ] && who=$cur_id
            [[ $isin =~ ^IR[A-Z0-9]{10}$ ]] || die_leg "$n" "$who" "bad ISIN '$isin' (want IR and 10 letters or digits)"
            [[ $sym == *:* ]] && die_leg "$n" "$who" "symbol '$sym' cannot contain ':'"
            qty_ok "$qty" || die_leg "$n" "$who" "bad qty '$qty' (want a positive integer or max)"
            accept_leg "$who" "$isin" "$sym" "$qty" "$n"
        elif [[ $line =~ ^sym($|[[:space:]]) ]]; then
            who=default
            [ -n "$cur_id" ] && who=$cur_id
            die_leg "$n" "$who" "sym line wants 'sym <ISIN> <symbol> <qty>' (qty is a positive integer or max), got '$line'"
        # Legacy: A1  start [end]  (global isin/symbol)
        elif [[ $line =~ ^(A[1-9][0-9]?)[[:space:]]+([^[:space:]]+)([[:space:]]+([^[:space:]]+))?$ ]]; then
            id=${BASH_REMATCH[1]}
            local start_raw=${BASH_REMATCH[2]} end_raw=${BASH_REMATCH[4]-}
            [[ -v START[$id] ]] && die "$CONF line $n: $id is listed twice"
            t=$(norm_time "$start_raw") || die "$CONF line $n: '$start_raw' is not a time like 08:44:59.200"
            START[$id]=$t
            ACCOUNT[$id]=$id
            if [ -n "$end_raw" ]; then
                t=$(norm_time "$end_raw") || die "$CONF line $n: '$end_raw' is not a time like 08:45:00.320"
                END[$id]=$t
            fi
            IDS+=("$id")
            ACCT_LINE[$id]=$n
            cur_id=$id
        else
            die "$CONF line $n: cannot read '$line' (want 'A1 start' or 'A1-MYKT A1 ISIN symbol qty start')"
        fi
    done < "$CONF"
    # One slot line repacks every account. The morning plan stays legacy lines only.
    if [ "$HAS_SLOTS" -eq 1 ]; then
        die "refusing slot lines such as A12-AB; the morning plan must be legacy lines like 'A1 08:44:59.096' only"
    fi
    [ ${#IDS[@]} -gt 0 ] || die "$CONF lists no account/slot"
    for key in orders conns spare spacing window late_limit fifo; do
        [[ ${SET[$key]} =~ ^[0-9]+$ ]] || die "$CONF: $key must be a number, got '${SET[$key]}'"
    done
    [ "${SET[conns]}" -ge 1 ] || die "$CONF: conns must be at least 1"
    [ "${SET[spacing]}" -ge 1 ] || die "$CONF: spacing must be at least 1"
    [ "${SET[late_limit]}" -ge 1 ] && [ "${SET[late_limit]}" -le 100 ] || die "$CONF: late_limit must be 1..100 (engine --late-limit-ms), got '${SET[late_limit]}'"
    [ "${SET[fifo]}" -le 99 ] || die "$CONF: fifo must be 0 (off) or 1..99 (--scheduler-fifo), got '${SET[fifo]}'"
    case "${SET[leg_mode]}" in
        all|rotate) ;;
        *) die "$CONF: leg_mode must be all or rotate, got '${SET[leg_mode]}'" ;;
    esac
    case "${SET[leg_hold]}" in
        off|on) ;;
        *) die "$CONF: leg_hold must be off or on, got '${SET[leg_hold]}'" ;;
    esac
    if [ -n "${SET[leg_hold_max]}" ]; then
        [[ ${SET[leg_hold_max]} =~ ^[1-9][0-9]*$ ]] || die "$CONF: leg_hold_max must be 1..5000, got '${SET[leg_hold_max]}'"
        local hold_max=$((10#${SET[leg_hold_max]}))
        [ "$hold_max" -ge 1 ] && [ "$hold_max" -le 5000 ] || die "$CONF: leg_hold_max must be 1..5000, got '${SET[leg_hold_max]}'"
        [ "${SET[leg_hold]}" = on ] || die "$CONF: leg_hold_max is only valid with leg_hold = on"
    fi
    # A pure legacy plan keeps the old empty-isin/symbol errors. A plan that
    # already has sym lines names the account that still resolved to nothing.
    if [ "$PLAN_HAS_SYMS" -eq 0 ]; then
        [ -n "${SET[isin]}" ] || die "$CONF: isin is empty (required for legacy account lines)"
        [ -n "${SET[symbol]}" ] || die "$CONF: symbol is empty (required for legacy account lines)"
    else
        for id in "${IDS[@]}"; do
            if [ -z "${OWN_LEGS[$id]:-}" ] && [ -z "$DEFAULT_LEGS" ]; then
                if [ -z "${SET[isin]}" ] || [ -z "${SET[symbol]}" ]; then
                    die "$CONF line ${ACCT_LINE[$id]}: $id has no symbol (no sym lines, no default list, and global isin/symbol is empty)"
                fi
            fi
        done
    fi
    [[ ${SET[session]} =~ ^[A-Za-z0-9_-]+$ ]] || die "$CONF: session name '${SET[session]}' must be letters and digits"
    BIN=$(abs "${SET[bin]}")
    ACCTS=$(abs "${SET[accounts_dir]}")
    ENVF=$(abs "${SET[env_file]}")
    # layout tests can describe a binary that is not built yet, via FIRE_HELP_FILE.
    if [ "${LAYOUT_ONLY:-0}" = 1 ] && [ -n "${FIRE_HELP_FILE:-}" ]; then
        :
    elif [ ! -x "$BIN" ]; then
        die "engine $BIN does not exist"
    fi
    local s e
    for id in "${IDS[@]}"; do
        s=$(to_ms "${START[$id]}")
        if [ -z "${END[$id]:-}" ]; then
            e=$((s + SET[window]))
            [ "$e" -lt 86400000 ] || die "$id: burst end runs past midnight"
            END[$id]=$(from_ms "$e")
        fi
        [ "$(to_ms "${END[$id]}")" -gt "$s" ] || die "$id: burst end ${END[$id]} is not after burst start ${START[$id]}"
        if [ -z "${OWN_LEGS[$id]:-}" ] && [ -z "$DEFAULT_LEGS" ]; then
            [ -n "${SLOT_ISIN[$id]:-${SET[isin]}}" ] || die "$id: isin is empty"
            [ -n "${SLOT_SYMBOL[$id]:-${SET[symbol]}}" ] || die "$id: symbol is empty"
        else
            NEEDS_LEGS=1
        fi
    done
    init_cpu_pack
}

num_of() { echo "${1#A}"; }

# 1-based position of this line in the plan. Scheduler cpu, IO, and read delay all use it.
pack_index_of() {
    local want=$1 i=0 sid
    for sid in "${IDS[@]}"; do
        i=$((i + 1))
        [ "$sid" = "$want" ] && { echo "$i"; return; }
    done
    die "internal: slot '$want' not in plan"
}

resolve_cpus() {
    if [ -n "${FIRE_NPROC:-}" ]; then
        [[ ${FIRE_NPROC} =~ ^[0-9]+$ ]] && [ "$FIRE_NPROC" -ge 1 ] || die "FIRE_NPROC must be a positive integer, got '${FIRE_NPROC}'"
        echo "$FIRE_NPROC"
    else
        nproc --all
    fi
}

# Exclusive pair while they fit; otherwise one scheduler cpu each and a shared IO set.
# pair (ordinal k): sched=2k, io=2k+1. dense: sched=SYS_CPUS+k-1, IO=leftover high cpus,
# or system cpus plus a single leftover when fewer than 2 cpus remain.
init_cpu_pack() {
    local n=${#IDS[@]} cpus max_pairs max_dense
    cpus=$(resolve_cpus)
    CPUS=$cpus
    max_pairs=$(( (cpus - SYS_CPUS) / 2 ))
    if [ "$n" -le "$max_pairs" ]; then
        PACK_MODE=pair
        IO_SET=
    else
        max_dense=$(( cpus - SYS_CPUS ))
        if [ "$n" -gt "$max_dense" ]; then
            die "$n accounts need $n cpus besides $SYS_CPUS system cpu(s); this host has $cpus (maximum $max_dense)"
        fi
        PACK_MODE=dense
        build_io_set "$n" "$cpus"
        [ -n "$IO_SET" ] || die "internal: dense IO set is empty (slots=$n cpus=$cpus)"
    fi
    validate_cpu_pack
}

build_io_set() {
    local n=$1 cpus=$2
    local first=$(( SYS_CPUS + n )) last=$(( cpus - 1 )) c i
    local -a left=()
    if [ "$first" -le "$last" ]; then
        for (( c = first; c <= last; c++ )); do
            left+=("$c")
        done
    fi
    if [ "${#left[@]}" -ge 2 ]; then
        local IFS=,
        IO_SET="${left[*]}"
        return
    fi
    IO_SET=0
    for (( i = 1; i < SYS_CPUS; i++ )); do
        IO_SET+=",$i"
    done
    if [ "${#left[@]}" -eq 1 ]; then
        IO_SET+=",${left[0]}"
    fi
}

# Every scheduler cpu is unique, on this host, not a system cpu, and not in the IO set.
validate_cpu_pack() {
    local -A seen=() io_member=()
    local id core io c
    if [ "$PACK_MODE" = dense ]; then
        local IFS=,
        local -a io_cpus=()
        read -ra io_cpus <<< "$IO_SET"
        for c in "${io_cpus[@]}"; do
            [[ $c =~ ^[0-9]+$ ]] || die "internal: IO cpu '$c' is not a number"
            [ "$c" -lt "$CPUS" ] || die "IO cpu $c is outside 0..$((CPUS - 1)) (host has $CPUS cpus)"
            [ -z "${io_member[$c]:-}" ] || die "IO cpu $c is listed twice in $IO_SET"
            io_member[$c]=1
        done
    fi
    for id in "${IDS[@]}"; do
        core=$(core_of "$id")
        [[ $core =~ ^[0-9]+$ ]] || die "internal: scheduler core for $id is not a number"
        if [ -n "${seen[$core]:-}" ]; then
            die "scheduler core $core is assigned to both ${seen[$core]} and $id"
        fi
        seen[$core]=$id
        if [ "$core" -ge "$CPUS" ]; then
            die "scheduler core $core for $id is outside 0..$((CPUS - 1)) (host has $CPUS cpus)"
        fi
        if [ "$core" -lt "$SYS_CPUS" ]; then
            die "scheduler core $core for $id is a system cpu (0..$((SYS_CPUS - 1)) are reserved)"
        fi
        if [ "$PACK_MODE" = pair ]; then
            io=$(io_core_of "$id")
            [[ $io =~ ^[0-9]+$ ]] || die "internal: IO cpu for $id is not a number"
            if [ "$io" -ge "$CPUS" ]; then
                die "IO cpu $io for $id is outside 0..$((CPUS - 1)) (host has $CPUS cpus)"
            fi
            if [ "$io" = "$core" ]; then
                die "scheduler core $core for $id is inside its IO set"
            fi
        elif [ -n "${io_member[$core]:-}" ]; then
            die "scheduler core $core for $id is inside the IO set ($IO_SET)"
        fi
    done
}

# Without --io-core / --io-cpus the scheduler sleeps between shots; on this guest an idle
# cpu wakes 3–7 ms late and the engine's 1 ms late limit drops the shot as missed.
core_of() {
    local n
    n=$(pack_index_of "$1")
    if [ "$PACK_MODE" = dense ]; then
        echo $(( SYS_CPUS + n - 1 ))
    else
        echo $(( n * 2 ))
    fi
}
# Pair: one exclusive io cpu. Dense: the shared IO list (same for every slot).
# The launch log's io_core= field carries that list in dense mode.
io_core_of() {
    local n
    n=$(pack_index_of "$1")
    if [ "$PACK_MODE" = dense ]; then
        echo "$IO_SET"
    else
        echo $(( n * 2 + 1 ))
    fi
}
taskset_cpus_of() {
    local core io
    core=$(core_of "$1")
    io=$(io_core_of "$1")
    if [ "$PACK_MODE" = dense ]; then
        echo "$core,$IO_SET"
    else
        echo "$core,$io"
    fi
}

# Last slot's delay stays <= 60 s, so a read that starts at T-120 s still finishes before the burst.
read_gap_of_plan() {
    local n=${#IDS[@]} cap
    if [ "$n" -le 1 ]; then
        echo "$READ_GAP_MS"
        return
    fi
    cap=$(( 60000 / (n - 1) ))
    if [ "$cap" -lt "$READ_GAP_MS" ]; then
        echo "$cap"
    else
        echo "$READ_GAP_MS"
    fi
}
read_delay_of() { echo $(( ($(pack_index_of "$1") - 1) * $(read_gap_of_plan) )); }
max_read_delay_ms() {
    local n=${#IDS[@]}
    if [ "$n" -le 1 ]; then
        echo 0
        return
    fi
    echo $(( (n - 1) * $(read_gap_of_plan) ))
}

# One `<engine> fire --help` per invocation. FIRE_HELP_FILE stands in for that text in tests.
# Pair mode drops any new flag the binary does not advertise (engine -11 stays as it is today).
# Dense mode cannot run without --io-cpus, --pump, and --late-limit-ms.
ensure_caps() {
    [ "$CAPS_DONE" = 1 ] && return 0
    CAPS_DONE=1
    local help=""
    if [ -n "${FIRE_HELP_FILE:-}" ]; then
        [ -r "$FIRE_HELP_FILE" ] || die "FIRE_HELP_FILE ${FIRE_HELP_FILE} is not readable"
        help=$(cat "$FIRE_HELP_FILE")
    else
        [ -x "$BIN" ] || die "engine $BIN does not exist"
        help=$("$BIN" fire --help 2>&1) || true
    fi
    grep -q -F -- '--late-limit-ms' <<< "$help" && HAS_LATE=1
    grep -q -F -- '--scheduler-fifo' <<< "$help" && HAS_FIFO=1
    grep -q -F -- '--io-cpus' <<< "$help" && HAS_IO_CPUS=1
    grep -q -F -- '--pump' <<< "$help" && HAS_PUMP=1
    # --leg must not match --leg-mode or --legacy-fire.
    grep -qE '(^|[^[:alnum:]_-])--leg([^[:alnum:]_-]|$)' <<< "$help" && HAS_LEG=1
    grep -qE '(^|[^[:alnum:]_-])--leg-mode([^[:alnum:]_-]|$)' <<< "$help" && HAS_LEG_MODE=1
    grep -qE '(^|[^[:alnum:]_-])--leg-hold-inflight([^[:alnum:]_-]|$)' <<< "$help" && HAS_LEG_HOLD=1
    if [ "$NEEDS_LEGS" = 1 ] && [ "$HAS_LEG" != 1 ]; then
        die "plan uses sym lines but $BIN fire --help does not list --leg; set bin = target/release/sarkhati-fire-engine-13"
    fi
    if [ "$NEEDS_LEGS" = 1 ] && [ "$HAS_LEG_MODE" != 1 ]; then
        die "plan uses sym lines but $BIN fire --help does not list --leg-mode; set bin = target/release/sarkhati-fire-engine-13"
    fi
    if [ "${SET[leg_hold]}" = on ] && [ "$HAS_LEG_HOLD" != 1 ]; then
        die "plan sets leg_hold = on but $BIN fire --help does not list --leg-hold-inflight; set bin = target/release/sarkhati-fire-engine-13"
    fi
    if [ "$PACK_MODE" = dense ]; then
        local -a missing=()
        [ "$HAS_IO_CPUS" = 1 ] || missing+=("--io-cpus")
        [ "$HAS_PUMP" = 1 ] || missing+=("--pump")
        [ "$HAS_LATE" = 1 ] || missing+=("--late-limit-ms")
        if [ "${SET[fifo]}" -gt 0 ] && [ "$HAS_FIFO" != 1 ]; then
            missing+=("--scheduler-fifo")
        fi
        if [ "${#missing[@]}" -gt 0 ]; then
            die "pack=dense needs engine flags this binary lacks: ${missing[*]} ($BIN)"
        fi
    fi
}

# The running engine of this slot (--account-prefix), whoever started it. Only a real engine binary counts.
engine_pid() {
    local pid
    for pid in $(pgrep -f -- "--account-prefix $1( |\$)"); do
        case "$(readlink "/proc/$pid/exe" 2> /dev/null)" in
            */sarkhati-fire-engine*)
                echo "$pid"
                return
                ;;
        esac
    done
}
sat_today() { grep -qs '"outcome": "sit"' "$ROOT/reports/$1/fire-$(today).json"; }

# Sym-list sits today. Canonical report and log, plus every .prev-* of each.
# LEG_SCAN_BAD is set when a file cannot be trusted. LEG_SCAN_SATS is ISINs.
# A report that says outcome sit but names no ISIN is a failure, not "fire all".
# A sit line with no isin= is a failure too (LEG_SCAN_KIND=log).
leg_scan() {
    local id=$1 day rdir ldir out line
    day=$(today)
    rdir="$ROOT/reports/$id"
    ldir="$ROOT/logs/$id"
    LEG_SCAN_BAD=""
    LEG_SCAN_KIND=""
    LEG_SCAN_SATS=""
    out=$(python3 - "$rdir" "$ldir" "$day" << 'PY'
import json, re, sys
from pathlib import Path
reports, logs, day = sys.argv[1], sys.argv[2], sys.argv[3]
root = Path(reports)
files = []
canon = root / f"fire-{day}.json"
if canon.is_file() and canon.stat().st_size > 0:
    files.append(canon)
if root.is_dir():
    files.extend(sorted(
        p for p in root.glob(f"fire-{day}.json.prev-*")
        if p.is_file() and p.stat().st_size > 0
    ))
sats = []
seen = set()
for path in files:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"BAD {path}: {exc}")
        sys.exit(0)
    if not isinstance(doc, dict):
        print(f"BAD {path}: not an object")
        sys.exit(0)
    attributed = False
    legs = doc.get("legs")
    if isinstance(legs, list):
        for leg in legs:
            if not isinstance(leg, dict):
                continue
            isin = leg.get("isin")
            if leg.get("outcome") == "sit" and isinstance(isin, str) and isin:
                attributed = True
                if isin not in seen:
                    seen.add(isin)
                    sats.append(isin)
    sits = doc.get("sits")
    if isinstance(sits, list):
        for sit in sits:
            if not isinstance(sit, dict):
                continue
            isin = sit.get("isin")
            if isinstance(isin, str) and isin:
                attributed = True
                if isin not in seen:
                    seen.add(isin)
                    sats.append(isin)
    if doc.get("outcome") == "sit" and not attributed:
        print(f"BAD {path}: outcome is sit but no leg or sits isin")
        sys.exit(0)
log_root = Path(logs)
log_files = []
canon_log = log_root / f"fire-{day}.log"
if canon_log.is_file() and canon_log.stat().st_size > 0:
    log_files.append(canon_log)
if log_root.is_dir():
    log_files.extend(sorted(
        p for p in log_root.glob(f"fire-{day}.log.prev-*")
        if p.is_file() and p.stat().st_size > 0
    ))
for path in log_files:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        print(f"BADLOG cannot read {path}: {exc}")
        sys.exit(0)
    for line in text.splitlines():
        if not line.startswith("sit "):
            continue
        match = re.search(r"(?:^|\s)isin=(\S+)", line)
        if not match:
            print(f"BADLOG sit line has no isin= in {path}")
            sys.exit(0)
        isin = match.group(1)
        if isin not in seen:
            seen.add(isin)
            sats.append(isin)
for isin in sats:
    print("SAT " + isin)
PY
    ) || {
        LEG_SCAN_BAD="python3 failed"
        return
    }
    while IFS= read -r line; do
        case "$line" in
            BADLOG\ *) LEG_SCAN_KIND=log; LEG_SCAN_BAD=${line#BADLOG }; return ;;
            BAD\ *) LEG_SCAN_KIND=report; LEG_SCAN_BAD=${line#BAD }; return ;;
            SAT\ *) LEG_SCAN_SATS+="${LEG_SCAN_SATS:+ }${line#SAT }" ;;
        esac
    done <<< "$out"
}

isin_sat() {
    case " ${LEG_SCAN_SATS:-} " in
        *" $1 "*) return 0 ;;
    esac
    return 1
}

# Split today's sits against this account's list, in priority order.
leg_classify() {
    local id=$1 spec rec rest isin sym
    LEG_SAT_TEXT=""
    LEG_REST_TEXT=""
    LEG_SAT_N=0
    LEG_REST_N=0
    spec=$(resolved_blob "$id")
    while IFS= read -r rec; do
        [ -z "$rec" ] && continue
        isin=${rec%%$'\x1f'*}
        rest=${rec#*$'\x1f'}
        sym=${rest%%$'\x1f'*}
        if isin_sat "$isin"; then
            LEG_SAT_N=$((LEG_SAT_N + 1))
            LEG_SAT_TEXT+="${LEG_SAT_TEXT:+, }${isin} ${sym}"
        else
            LEG_REST_N=$((LEG_REST_N + 1))
            LEG_REST_TEXT+="${LEG_REST_TEXT:+, }${isin} ${sym}"
        fi
    done <<< "$spec"
}

# Same count as barrage schedule_shots: scheduled = start + i*spacing, stop at >= end.
deadline_count() {
    local id=$1 start end spacing
    start=$(to_ms "${START[$id]}")
    end=$(to_ms "${END[$id]}")
    spacing=${SET[spacing]}
    if [ "$spacing" -le 0 ] || [ "$end" -le "$start" ]; then
        echo 0
        return
    fi
    echo $(( (end - start - 1) / spacing + 1 ))
}

# Engine default is 4. `extra` may pass --max-inflight N or --max-inflight=N.
max_inflight_of_plan() {
    local -a extra=()
    local i n=4 tok
    read -r -a extra <<< "${SET[extra]}"
    for ((i=0; i<${#extra[@]}; i++)); do
        tok=${extra[$i]}
        if [ "$tok" = "--max-inflight" ]; then
            n=${extra[$((i+1))]:-4}
        elif [[ $tok == --max-inflight=* ]]; then
            n=${tok#--max-inflight=}
        fi
    done
    [[ $n =~ ^[0-9]+$ ]] || n=4
    echo "$n"
}

# Warnings only. A legacy account (no sym list) prints nothing.
leg_warnings() {
    local id=$1 spec rec rest sym qty n=0 i d inflight streams cap
    spec=$(resolved_blob "$id")
    [ -n "$spec" ] || return 0
    local -a syms=() qtys=()
    while IFS= read -r rec; do
        [ -z "$rec" ] && continue
        rest=${rec#*$'\x1f'}
        sym=${rest%%$'\x1f'*}
        qty=${rest#*$'\x1f'}
        syms+=("$sym")
        qtys+=("$qty")
    done <<< "$spec"
    n=${#qtys[@]}
    [ "$n" -ge 1 ] || return 0
    local max_names=""
    for ((i=0; i<n-1; i++)); do
        if [ "${qtys[$i]}" = max ]; then
            max_names+="${max_names:+, }${syms[$i]}"
        fi
    done
    if [ -n "$max_names" ]; then
        echo "  warning: $id $max_names: max takes all remaining cash unless the broker's max order volume caps it; later symbols may get nothing"
    fi
    d=$(deadline_count "$id")
    if [ "${SET[leg_mode]}" = rotate ] && [ "$d" -lt "$n" ]; then
        local counts="" c idx
        for ((i=0; i<n; i++)); do
            c=0
            for ((idx=i; idx<d; idx+=n)); do
                c=$((c + 1))
            done
            counts+="${counts:+, }${syms[$i]} $c"
        done
        echo "  warning: $id leg_mode rotate has $d deadlines for $n symbols: $counts"
    fi
    inflight=$(max_inflight_of_plan)
    streams=$((n * d))
    cap=$(( ${SET[conns]} * inflight ))
    if [ "$streams" -gt "$cap" ]; then
        echo "  warning: $id $n symbols x $d deadlines = $streams streams > ${SET[conns]} connections x max-inflight $inflight = $cap; orders may be saturated"
    fi
}

# Per-leg status from today's canonical report, plus every sit line of today's log.
# Sets state, detail, and LEG_SIT_LINES. Legacy accounts do not call this.
leg_status_fill() {
    local id=$1 log=$2 pid=$3
    local report day spec sits out kind text left
    day=$(today)
    report="$ROOT/reports/$id/fire-$day.json"
    LEG_SIT_LINES=""
    sits=""
    if [ -f "$log" ]; then
        sits=$(grep '^sit ' "$log" 2> /dev/null || true)
    fi
    if [ -n "$sits" ]; then
        LEG_SIT_LINES=$(printf '%s\n' "$sits" | sed 's/^/  /')
    fi
    spec=$(resolved_blob "$id")
    if [ -s "$report" ]; then
        out=$(LEG_PLAN_BLOB="$spec" python3 - "$report" "$log" << 'PY'
import json, os, re, sys
from pathlib import Path
report_path, log_path = sys.argv[1], sys.argv[2]
plan = [ln for ln in os.environ.get("LEG_PLAN_BLOB", "").splitlines() if ln]
try:
    doc = json.loads(Path(report_path).read_text(encoding="utf-8"))
except Exception as exc:
    print("BAD")
    print(exc)
    sys.exit(0)
if not isinstance(doc, dict):
    print("BAD")
    print("not an object")
    sys.exit(0)
by_isin = {}
for leg in doc.get("legs") or []:
    if isinstance(leg, dict) and isinstance(leg.get("isin"), str):
        by_isin[leg["isin"]] = leg
ranks = {}
log_text = ""
logp = Path(log_path)
if logp.is_file():
    log_text = logp.read_text(encoding="utf-8", errors="replace")
for line in log_text.splitlines():
    if not line.startswith("rank "):
        continue
    isin_m = re.search(r"(?:^|\s)isin=(\S+)", line)
    rank_m = re.search(r"(?:^|\s)rank=(\S+)", line)
    if isin_m and rank_m and rank_m.group(1) not in ("null", "-", ""):
        ranks[isin_m.group(1)] = rank_m.group(1)
parts = []
any_sit = False
for rec in plan:
    bits = rec.split("\x1f")
    if len(bits) < 2:
        continue
    isin, sym = bits[0], bits[1]
    leg = by_isin.get(isin)
    if not isinstance(leg, dict):
        parts.append(f"{sym} (no report leg)")
        continue
    outcome = str(leg.get("outcome") or "")
    if outcome == "sit":
        any_sit = True
        rank = ranks.get(isin)
        if rank:
            parts.append(f"{sym} sit rank={rank}")
        else:
            parts.append(f"{sym} sit")
    elif outcome == "dropped":
        reason = leg.get("dropped_reason")
        if isinstance(reason, str) and reason:
            parts.append(f"{sym} dropped ({reason})")
        else:
            parts.append(f"{sym} dropped")
    else:
        stop = leg.get("stop_reason")
        if isinstance(stop, str) and stop and stop != outcome:
            parts.append(f"{sym} {stop}/{outcome}")
        else:
            parts.append(f"{sym} {outcome}")
for sit in doc.get("sits") or []:
    if isinstance(sit, dict) and sit.get("isin"):
        any_sit = True
print("SIT" if any_sit else "OPEN")
print(" | ".join(parts))
PY
        ) || out=$'BAD\npython3 failed'
        kind=${out%%$'\n'*}
        text=${out#*$'\n'}
        case "$kind" in
            SIT)
                state=SIT
                detail=$text
                ;;
            BAD)
                if [ -n "$sits" ]; then
                    state=SIT
                else
                    state=ENDED
                fi
                detail="cannot read today's report $report: $text; refusing to treat outcomes as known"
                ;;
            *)
                detail=$text
                if [ -n "$pid" ]; then
                    left=$(( ($(to_ms "${START[$id]}") - $(now_ms)) / 1000 ))
                    if [ "$left" -ge 0 ]; then
                        state=waiting
                    else
                        state=firing
                    fi
                else
                    state=ENDED
                fi
                ;;
        esac
        return
    fi
    if [ -n "$sits" ]; then
        state=SIT
        detail="sit lines in the log (no report yet)"
        return
    fi
    if [ -n "$pid" ]; then
        left=$(( ($(to_ms "${START[$id]}") - $(now_ms)) / 1000 ))
        if [ "$left" -ge 0 ]; then
            state=waiting
            detail="fires in ${left}s"
        else
            state=firing
            detail=""
        fi
    elif [ -s "$log" ]; then
        state=ENDED
        detail=$(grep -o '"outcome": "[^"]*"' "$log" | tail -n 1)
        detail="$detail $(grep -o '"stop_reason": "[^"]\+"' "$log" | tail -n 1)"
        [ "$detail" != " " ] || detail=$(grep -v '^[[:space:]]*$' "$log" | tail -n 1 | cut -c1-90)
    else
        state="-"
        detail="not started"
    fi
}

acct_of() { echo "${ACCOUNT[$1]:-$1}"; }
isin_of() {
    local spec rec
    spec=$(resolved_blob "$1")
    if [ -n "$spec" ]; then
        rec=${spec%%$'\n'*}
        printf '%s\n' "${rec%%$'\x1f'*}"
        return
    fi
    echo "${SLOT_ISIN[$1]:-${SET[isin]}}"
}
symbol_of() {
    local spec rec rest
    spec=$(resolved_blob "$1")
    if [ -n "$spec" ]; then
        rec=${spec%%$'\n'*}
        rest=${rec#*$'\x1f'}
        printf '%s\n' "${rest%%$'\x1f'*}"
        return
    fi
    echo "${SLOT_SYMBOL[$1]:-${SET[symbol]}}"
}
first_leg_qty() {
    local spec rec rest
    spec=$(resolved_blob "$1")
    rec=${spec%%$'\n'*}
    rest=${rec#*$'\x1f'}
    printf '%s\n' "${rest#*$'\x1f'}"
}
# Priority order. Explicit legs are numbered. The global symbol is "auto" qty.
resolved_display() {
    local id=$1 spec rec rest isin sym qty n=0 out=""
    spec=$(resolved_blob "$id")
    if [ -z "$spec" ]; then
        printf '1. %s %s auto' "${SET[isin]}" "${SET[symbol]}"
        return
    fi
    while IFS= read -r rec; do
        [ -z "$rec" ] && continue
        n=$((n + 1))
        isin=${rec%%$'\x1f'*}
        rest=${rec#*$'\x1f'}
        sym=${rest%%$'\x1f'*}
        qty=${rest#*$'\x1f'}
        if [ -n "$out" ]; then
            out+=" | "
        fi
        out+="${n}. ${isin} ${sym} ${qty}"
    done <<< "$spec"
    printf '%s' "$out"
}

cpus_fit() {
    local cpus=$1 list=$2 c
    local IFS=,
    local -a parts=()
    read -ra parts <<< "$list"
    [ "${#parts[@]}" -ge 1 ] || return 1
    for c in "${parts[@]}"; do
        [[ $c =~ ^[0-9]+$ ]] || return 1
        [ "$c" -lt "$cpus" ] || return 1
    done
}

# Why this slot cannot fire, or nothing. Token state comes from `sync` when the caller has it.
problem_of() {
    local id=$1 token=${2:-} cpus core io acct
    acct=$(acct_of "$id")
    cpus=$CPUS
    core=$(core_of "$id")
    io=$(io_core_of "$id")
    if ! cpus_fit "$cpus" "$core" || ! cpus_fit "$cpus" "$io"; then
        echo "needs cpus ${core}+${io}, this host has $cpus"
    elif [ ! -f "$ACCTS/$acct/.env" ]; then
        echo "no credentials for $acct in $ENVF"
    elif [ ! -f "$ACCTS/$acct/token-cache" ]; then
        echo "not logged in (no token-cache): run login"
    elif [ "$token" = fail ]; then
        echo "session expired: run login"
    elif [ -n "$(engine_pid "$id")" ]; then
        echo "already running, pid $(engine_pid "$id")"
    elif [ "$(to_ms "${START[$id]}")" -le $(( $(now_ms) + 3000 )) ]; then
        echo "burst start ${START[$id]} has already passed today"
    fi
}

# applied / not applied, from the prep script's state file. No sysctl and no root tools.
host_prep_summary() {
    local f=$HOST_PREP_STATE when
    if [ -r "$f" ]; then
        when=$(sed -n 's/^applied_at=//p' "$f" | head -n 1)
        if [ -n "$when" ]; then
            echo "applied since $when"
        else
            echo "applied"
        fi
        return
    fi
    echo "not applied"
}

# Warn only. A dense start without host prep, or fifo while the RT cap is still on, still proceeds.
pack_banner() {
    local io prep rt
    if [ "$PACK_MODE" = dense ]; then
        io=$IO_SET
    else
        io=exclusive
    fi
    prep=$(host_prep_summary)
    echo "pack=$PACK_MODE cpus=$CPUS io_set=$io late_limit=${SET[late_limit]} fifo=${SET[fifo]} read_gap_ms=$(read_gap_of_plan) host_prep=$prep"
    if [ "$PACK_MODE" = dense ]; then
        echo "cpu pack: one exclusive scheduler cpu per account; IO threads share $IO_SET (--io-cpus, --pump block)"
    else
        echo "cpu pack: exclusive scheduler/io pairs (--io-core, spin)"
    fi
    if [ "$PACK_MODE" = dense ] && [ "$prep" = "not applied" ]; then
        echo "WARNING: pack=dense and host prep is NOT applied. Scheduler cpus are not isolated. Run scripts/fire-host-prep.sh apply before start."
    fi
    if [ "${SET[fifo]}" -gt 0 ]; then
        rt=$(tr -d '[:space:]' < /proc/sys/kernel/sched_rt_runtime_us 2>/dev/null || echo '?')
        if [ "$rt" != "-1" ]; then
            echo "WARNING: fifo=${SET[fifo]} but kernel.sched_rt_runtime_us=$rt (not -1). The engine ignores --scheduler-fifo until scripts/fire-host-prep.sh apply --fifo."
        fi
    fi
}

# The argv `one` execs. Pair keeps --io-core and omits --pump. Dense uses the shared set.
# A global account (no sym list) keeps today's --isin/--symbol argv. A sym list
# passes one --leg per entry, in priority order, and --leg-mode, and not --isin.
build_engine_argv() {
    local id=$1 day=$2 acct core spec
    acct=$(acct_of "$id")
    core=$(core_of "$id")
    local -a extra=()
    read -r -a extra <<< "${SET[extra]}"
    spec=$(resolved_blob "$id")
    if [ -z "$spec" ]; then
        ARGV=("$BIN" fire --isin "$(isin_of "$id")" --symbol "$(symbol_of "$id")" --confirm)
    else
        local rec rest isin sym qty
        ARGV=("$BIN" fire)
        while IFS= read -r rec; do
            [ -z "$rec" ] && continue
            isin=${rec%%$'\x1f'*}
            rest=${rec#*$'\x1f'}
            sym=${rest%%$'\x1f'*}
            qty=${rest#*$'\x1f'}
            if [ -n "${SKIP_ISINS:-}" ]; then
                case " $SKIP_ISINS " in
                    *" $isin "*) continue ;;
                esac
            fi
            ARGV+=(--leg "${isin}:${sym}:${qty}")
        done <<< "$spec"
        ARGV+=(--leg-mode "${SET[leg_mode]}")
        if [ "${SET[leg_hold]}" = on ]; then
            ARGV+=(--leg-hold-inflight)
            if [ -n "${SET[leg_hold_max]}" ]; then
                ARGV+=(--leg-hold-max-ms "${SET[leg_hold_max]}")
            fi
        fi
        ARGV+=(--confirm)
    fi
    ARGV+=(--orders "${SET[orders]}" --conns "${SET[conns]}" --spare-conns "${SET[spare]}"
        --spacing-ms "${SET[spacing]}")
    if [ "${#extra[@]}" -gt 0 ]; then
        ARGV+=("${extra[@]}")
    fi
    ARGV+=(--env-file "$ACCTS/$acct/.env" --token-cache "$ACCTS/$acct/token-cache"
        --pin-scheduler-core "$core")
    if [ "$PACK_MODE" = dense ]; then
        ARGV+=(--io-cpus "$IO_SET" --pump block)
    else
        ARGV+=(--io-core "$(io_core_of "$id")")
    fi
    if [ "$HAS_LATE" = 1 ]; then
        ARGV+=(--late-limit-ms "${SET[late_limit]}")
    fi
    if [ "${SET[fifo]}" -gt 0 ] && [ "$HAS_FIFO" = 1 ]; then
        ARGV+=(--scheduler-fifo "${SET[fifo]}")
    fi
    ARGV+=(--offset-ms 0
        --burst-start "${START[$id]}" --burst-end "${END[$id]}"
        --read-delay-ms "$(read_delay_of "$id")" --report "reports/$id/fire-$day.json"
        --account-prefix "$id")
    if [ -z "$spec" ]; then
        [ -n "${SLOT_QTY[$id]:-}" ] && ARGV+=(--qty-each "${SLOT_QTY[$id]}")
    fi
    [ -f "$ACCTS/$acct/headers.json" ] && ARGV+=(--headers-file "$ACCTS/$acct/headers.json")
}

declare -A TOKEN=()
run_sync() {
    local out line
    out=$("$BIN" sync --accounts-dir "$ACCTS" --env-file "$ENVF" 2>&1) || {
        echo "$out" >&2
        die "$ENVF could not be split into the account folders"
    }
    while IFS= read -r line; do
        [[ $line =~ ^(A[0-9]+)\ env=.*\ token=(ok|fail)$ ]] && TOKEN[${BASH_REMATCH[1]}]=${BASH_REMATCH[2]}
    done <<< "$out"
}

# Prints the plan. Returns the number of slots that cannot fire.
show_plan() {
    local id why bad=0 now left note acct qty sym ahead_ms ahead_s
    now=$(now_ms)
    ahead_ms=$(( WARM_AHEAD_MS + 30000 + $(max_read_delay_ms) ))
    ahead_s=$(( ahead_ms / 1000 ))
    echo "plan $CONF"
    if [ "${HAS_SLOTS:-0}" = 1 ]; then
        echo "slots=${#IDS[@]} orders=${SET[orders]} conns=${SET[conns]}+${SET[spare]} spacing=${SET[spacing]}ms" \
            "connections=$(( ${#IDS[@]} * (SET[conns] + SET[spare]) )) pack=${PACK_MODE:-pair}"
        [ -n "${SET[isin]}" ] && echo "default isin=${SET[isin]} symbol=${SET[symbol]}"
    elif [ "$PLAN_HAS_SYMS" = 1 ]; then
        echo "isin=${SET[isin]} symbol=${SET[symbol]} leg_mode=${SET[leg_mode]} leg_hold=${SET[leg_hold]} orders=${SET[orders]} conns=${SET[conns]}+${SET[spare]} spacing=${SET[spacing]}ms" \
            "connections=$(( ${#IDS[@]} * (SET[conns] + SET[spare]) )) pack=${PACK_MODE:-pair}"
    else
        echo "isin=${SET[isin]} symbol=${SET[symbol]} orders=${SET[orders]} conns=${SET[conns]}+${SET[spare]} spacing=${SET[spacing]}ms" \
            "connections=$(( ${#IDS[@]} * (SET[conns] + SET[spare]) )) pack=${PACK_MODE:-pair}"
    fi
    pack_banner
    printf '%-12s %-4s %-10s %-6s %-11s %-13s %-13s %-9s %-6s %s\n' \
        slot acct symbol qty cpus start end in token note
    for id in "${IDS[@]}"; do
        acct=$(acct_of "$id")
        why=$(problem_of "$id" "${TOKEN[$acct]:-}")
        left=$(( ($(to_ms "${START[$id]}") - now) / 1000 ))
        note=""
        qty=${SLOT_QTY[$id]:--}
        sym=$(symbol_of "$id")
        if [ -n "$(resolved_blob "$id")" ]; then
            qty=$(first_leg_qty "$id")
            leg_scan "$id"
            if [ -n "$LEG_SCAN_BAD" ]; then
                if [ "$LEG_SCAN_KIND" = log ]; then
                    note="PROBLEM: $LEG_SCAN_BAD; refusing to fire (the operator must decide)"
                else
                    note="PROBLEM: cannot read today's report $LEG_SCAN_BAD; refusing to fire"
                fi
                bad=$((bad + 1))
            else
                leg_classify "$id"
                if [ "$LEG_SAT_N" -gt 0 ] && [ "$LEG_REST_N" -eq 0 ]; then
                    note="PROBLEM: already sat every symbol today ($LEG_SAT_TEXT)"
                    bad=$((bad + 1))
                elif [ "$LEG_SAT_N" -gt 0 ]; then
                    note="PROBLEM: already sat $LEG_SAT_TEXT; not yet $LEG_REST_TEXT (one $id --again will fire only the remaining symbols)"
                    bad=$((bad + 1))
                elif [ -n "$why" ]; then
                    note="PROBLEM: $why"
                    bad=$((bad + 1))
                elif [ $((left * 1000)) -lt "$ahead_ms" ]; then
                    note="warning: less than ${ahead_s} s to the burst; start ${ahead_s} s ahead or earlier"
                fi
            fi
        elif sat_today "$id"; then
            note="PROBLEM: already sat an order today (one $id --again fires anyway)"
            bad=$((bad + 1))
        elif [ -n "$why" ]; then
            note="PROBLEM: $why"
            bad=$((bad + 1))
        elif [ $((left * 1000)) -lt "$ahead_ms" ]; then
            note="warning: less than ${ahead_s} s to the burst; start ${ahead_s} s ahead or earlier"
        fi
        printf '%-12s %-4s %-10s %-6s %-11s %-13s %-13s %-9s %-6s %s\n' \
            "$id" "$acct" "$sym" "$qty" "$(core_of "$id")+$(io_core_of "$id")" \
            "${START[$id]}" "${END[$id]}" "${left}s" "${TOKEN[$acct]:--}" "$note"
        if [ "$PLAN_HAS_SYMS" = 1 ]; then
            printf '  symbols: %s\n' "$(resolved_display "$id")"
            leg_warnings "$id"
        fi
    done
    local planned_accts=""
    for id in "${IDS[@]}"; do
        planned_accts="$planned_accts $(acct_of "$id")"
    done
    for id in "${!TOKEN[@]}"; do
        case " $planned_accts " in
            *" $id "*) ;;
            *) echo "note: $id has credentials but no line in the plan; it is not started" ;;
        esac
    done
    return "$bad"
}

cmd_check() {
    load_conf
    ensure_caps
    run_sync
    show_plan && echo "OK: ${#IDS[@]} slot(s) ready" || { echo "$? slot(s) have a problem"; return 1; }
}

cmd_one() {
    local id=${1:-} again=${2:-} dry=${3:-} acct spec why day core io log report
    [ -n "$id" ] || die "which slot? For example: $0 one A3   or   $0 one A1-MYKT"
    load_conf
    ensure_caps
    [[ -v START[$id] ]] || die "'$id' has no line in $CONF"
    acct=$(acct_of "$id")
    SKIP_ISINS=""
    spec=$(resolved_blob "$id")
    if [ -n "$spec" ]; then
        leg_scan "$id"
        if [ -n "$LEG_SCAN_BAD" ]; then
            if [ "$LEG_SCAN_KIND" = log ]; then
                die "$id: $LEG_SCAN_BAD; refusing to fire (the operator must decide)"
            fi
            die "$id: cannot read today's report $LEG_SCAN_BAD; refusing to fire"
        fi
        leg_classify "$id"
        if [ "$again" != "--again" ]; then
            if [ "$LEG_SAT_N" -gt 0 ] && [ "$LEG_REST_N" -eq 0 ]; then
                die "$id already sat every symbol today ($LEG_SAT_TEXT). Nothing left to fire."
            elif [ "$LEG_SAT_N" -gt 0 ]; then
                die "$id already sat $LEG_SAT_TEXT today; not yet $LEG_REST_TEXT. To fire only the remaining symbols: $0 one $id --again"
            fi
        elif [ "$LEG_SAT_N" -gt 0 ] && [ "$LEG_REST_N" -eq 0 ]; then
            die "$id already sat every symbol today ($LEG_SAT_TEXT). Nothing left to fire."
        elif [ "$LEG_SAT_N" -gt 0 ]; then
            echo "$id: skipping $LEG_SAT_TEXT (sat today), firing $LEG_REST_N remaining"
            SKIP_ISINS=$LEG_SCAN_SATS
        fi
    elif sat_today "$id" && [ "$again" != "--again" ]; then
        die "$id already sat an order today. To fire again: $0 one $id --again"
    fi
    day=$(today)
    if [ "$dry" = "--dry" ]; then
        build_engine_argv "$id" "$day"
        printf 'argv=%s\n' "${ARGV[*]}"
        return 0
    fi
    cd "$ROOT" || die "cd $ROOT"
    # This wrapper and tee stay off the slot cpus.
    taskset -cp 0,1 $$ > /dev/null 2>&1
    why=$(problem_of "$id")
    [ -z "$why" ] || die "$id: $why"
    day=$(today)
    core=$(core_of "$id")
    io=$(io_core_of "$id")
    log=logs/$id/fire-$day.log
    report=reports/$id/fire-$day.json
    mkdir -p "logs/$id" "reports/$id" || die "cannot create logs/$id"
    # Keep an earlier run of today instead of overwriting it.
    local stamp
    stamp=$(TZ=Asia/Tehran date +%H%M%S)
    [ -s "$log" ] && mv "$log" "$log.prev-$stamp"
    [ -s "$report" ] && mv "$report" "$report.prev-$stamp"

    build_engine_argv "$id" "$day"

    {
        # io_core= is one cpu in pair mode and the IO cpu list in dense mode. Other tools parse this line.
        printf 'core=%s io_core=%s pack=%s taskset=%s argv=%s\n' "$core" "$io" "$PACK_MODE" "$(taskset_cpus_of "$id")" "${ARGV[*]}"
        exec nice -n -10 taskset -c "$(taskset_cpus_of "$id")" "${ARGV[@]}" 2>&1 < /dev/null
    } | tee -i "$log"
    local rc=${PIPESTATUS[0]}
    # Stamp plan_offset_* from fire-time's sidecar into the report (engine stays --offset-ms 0).
    if [ -s "$report" ] && [ -s "$ROOT/logs/plan-offset.json" ]; then
        python3 - "$report" "$ROOT/logs/plan-offset.json" <<'PY' || true
import json, sys
rep_path, stamp_path = sys.argv[1:3]
rep = json.load(open(rep_path, encoding="utf-8"))
stamp = json.load(open(stamp_path, encoding="utf-8"))
for k in ("plan_offset_ms", "plan_offset_measured_at"):
    if k in stamp:
        rep[k] = stamp[k]
tmp = rep_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(rep, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
import os
os.replace(tmp, rep_path)
PY
    fi
    echo "$id finished exit=$rc log=$log"
    return "$rc"
}

# CPU map and the exact engine argv, without sync, tmux, fire, or log files.
cmd_layout() {
    local id day
    LAYOUT_ONLY=1
    load_conf
    ensure_caps
    day=$(today)
    echo "plan $CONF slots=${#IDS[@]}"
    pack_banner
    if [ "$PLAN_HAS_SYMS" = 1 ]; then
        printf 'leg_mode=%s leg_hold=%s\n' "${SET[leg_mode]}" "${SET[leg_hold]}"
    fi
    for id in "${IDS[@]}"; do
        build_engine_argv "$id" "$day"
        printf 'ord=%s account=%s sched=%s io=%s taskset=%s read_delay_ms=%s argv=%s\n' \
            "$(pack_index_of "$id")" "$(acct_of "$id")" "$(core_of "$id")" "$(io_core_of "$id")" \
            "$(taskset_cpus_of "$id")" "$(read_delay_of "$id")" "${ARGV[*]}"
        if [ "$PLAN_HAS_SYMS" = 1 ]; then
            printf '    symbols: %s\n' "$(resolved_display "$id")"
            leg_warnings "$id"
        fi
    done
}

cmd_status() {
    load_conf
    local day now id log pid sit rank state detail left acct
    day=$(today)
    now=$(now_ms)
    echo "$(TZ=Asia/Tehran date '+%F %T')  slots=${#IDS[@]}  $CONF"
    printf '%-12s %-4s %-10s %-13s %-8s %s\n' slot acct symbol start state detail
    for id in "${IDS[@]}"; do
        acct=$(acct_of "$id")
        log=$ROOT/logs/$id/fire-$day.log
        pid=$(engine_pid "$id")
        state="-"
        detail="not started"
        LEG_SIT_LINES=""
        if [ -n "$(resolved_blob "$id")" ]; then
            leg_status_fill "$id" "$log" "$pid"
        elif sit=$(grep -m1 '^sit ' "$log" 2> /dev/null); then
            state=SIT
            detail="qty=$(sed -n 's/.* qty=\([0-9]*\).*/\1/p' <<< "$sit") shot=$(sed -n 's/.* shot=\([0-9]*\).*/\1/p' <<< "$sit")"
            if rank=$(grep -m1 '^rank order_id=' "$log"); then
                detail="$detail rank=$(sed -n 's/.* rank=\([^ ]*\).*/\1/p' <<< "$rank") ahead=$(sed -n 's/.* volume_ahead=\([^ ]*\).*/\1/p' <<< "$rank")"
            elif [ -n "$pid" ]; then
                detail="$detail (rank is read 30 s after the last shot)"
            else
                detail="$detail (stopped before the rank read)"
            fi
        elif [ -n "$pid" ]; then
            left=$(( ($(to_ms "${START[$id]}") - now) / 1000 ))
            if [ "$left" -ge 0 ]; then
                state=waiting
                detail="fires in ${left}s"
            else
                state=firing
                detail=""
            fi
        elif [ -s "$log" ]; then
            state=ENDED
            detail=$(grep -o '"outcome": "[^"]*"' "$log" | tail -n 1)
            detail="$detail $(grep -o '"stop_reason": "[^"]\+"' "$log" | tail -n 1)"
            [ "$detail" != " " ] || detail=$(grep -v '^[[:space:]]*$' "$log" | tail -n 1 | cut -c1-90)
        fi
        printf '%-12s %-4s %-10s %-13s %-8s %s\n' "$id" "$acct" "$(symbol_of "$id")" "${START[$id]}" "$state" "$detail"
        if [ "$PLAN_HAS_SYMS" = 1 ]; then
            printf '  symbols: %s\n' "$(resolved_display "$id")"
        fi
        if [ -n "${LEG_SIT_LINES:-}" ]; then
            printf '%s\n' "$LEG_SIT_LINES"
        fi
    done
}

cmd_start() {
    load_conf
    ensure_caps
    command -v tmux > /dev/null || die "tmux is not installed"
    local s=${SET[session]} id wid cmd conf_arg="" bad=0 idx
    if tm has-session -t "=$s" 2> /dev/null; then
        die "tmux session '$s' is already open. Look at it: $0 attach    Close it: $0 stop"
    fi
    run_sync
    show_plan || bad=$?
    [ -n "$CONF_GIVEN" ] && conf_arg=" -f $(printf '%q' "$CONF")"
    cmd="$(printf '%q' "$SELF")$conf_arg"

    wid=$(tm new-session -d -P -F '#{window_id}' -s "$s" -n status -c "$ROOT" -x 200 -y 50) || die "tmux could not open session $s"
    tm move-window -s "$wid" -t "=$s:0" 2> /dev/null
    tm send-keys -t "$wid" -l "taskset -c 0,1 watch -t -n 2 $cmd status"
    tm send-keys -t "$wid" Enter
    idx=0
    for id in "${IDS[@]}"; do
        idx=$((idx + 1))
        if [ "${HAS_SLOTS:-0}" = 1 ]; then
            wid=$(tm new-window -d -P -F '#{window_id}' -t "=$s:$idx" -n "$id" -c "$ROOT" 2> /dev/null) ||
                wid=$(tm new-window -d -P -F '#{window_id}' -t "=$s:" -n "$id" -c "$ROOT") ||
                die "tmux could not open a window for $id"
        else
            wid=$(tm new-window -d -P -F '#{window_id}' -t "=$s:$(num_of "$id")" -n "$id" -c "$ROOT" 2> /dev/null) ||
                wid=$(tm new-window -d -P -F '#{window_id}' -t "=$s:" -n "$id" -c "$ROOT") ||
                die "tmux could not open a window for $id"
        fi
        tm send-keys -t "$wid" -l "$cmd one $id"
        tm send-keys -t "$wid" Enter
    done
    echo
    echo "started ${#IDS[@]} slot(s) in tmux session '$s' (window 0 = status, then one window per slot)"
    [ "$bad" -eq 0 ] || echo "WARNING: $bad slot(s) have a problem and did not start; see PROBLEM above and their windows"
    echo "look:   $0 attach        (inside: Ctrl-b w = list, Ctrl-b d = leave)"
}

cmd_attach() {
    load_conf
    if [ -n "${TMUX:-}" ]; then
        tm switch-client -t "=${SET[session]}"
    else
        tm attach -t "=${SET[session]}"
    fi
}

cmd_stop() {
    load_conf
    local s=${SET[session]} id running=""
    for id in "${IDS[@]}"; do
        [ -n "$(engine_pid "$id")" ] && running="$running $id"
    done
    if [ -n "$running" ] && [ "${1:-}" != "--force" ]; then
        die "still running:$running. Closing the session stops them. To do it anyway: $0 stop --force"
    fi
    tm kill-session -t "=$s" 2> /dev/null && echo "closed tmux session '$s'" || echo "tmux session '$s' is not open"
}

case "${1:-}" in
    check) cmd_check ;;
    start) cmd_start ;;
    attach) cmd_attach ;;
    status) cmd_status ;;
    one)
        id="" again="" dry=""
        shift
        while [ $# -gt 0 ]; do
            case "$1" in
                --again) again=--again ;;
                --dry) dry=--dry ;;
                -*) die "unknown option for one: $1" ;;
                *)
                    [ -z "$id" ] || die "one takes one account, not '$1'"
                    id=$1
                    ;;
            esac
            shift
        done
        cmd_one "$id" "$again" "$dry"
        ;;
    stop) cmd_stop "${2:-}" ;;
    layout) cmd_layout ;;
    *)
        usage
        exit 2
        ;;
esac

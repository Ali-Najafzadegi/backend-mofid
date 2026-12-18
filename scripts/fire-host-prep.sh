#!/usr/bin/env bash
# Pin everything except the fire engines onto the system cpus for the fire
# window, then put the machine back exactly.
#
#   scripts/fire-host-prep.sh apply [--fifo] [--sys-cpus 0,1] [--dry-run]
#   scripts/fire-host-prep.sh restore [--dry-run]
#   scripts/fire-host-prep.sh status
#
# apply saves each previous value under /run/sarkhati-host-prep/ (mode 0700)
# and is idempotent: a second apply re-asserts the pin but does not overwrite
# those saved originals. restore writes the saved values back and removes the
# directory. --dry-run prints the same actions and changes nothing.
#
# It never kills, renices, or signals a process, and it never changes a
# process whose executable is sarkhati-fire-engine*.
#
# Morning:  apply  ->  login  ->  fire-time.py live --write  ->  fire-tmux.sh start
# After:    fire-tmux.sh stop  ->  restore
#
# Test seams (unset in production): FIRE_PREP_PROC, FIRE_PREP_SYS, FIRE_PREP_STATE,
# FIRE_PREP_SYSTEMCTL, FIRE_PREP_TASKSET, FIRE_PREP_NPROC, FIRE_PREP_DENY_WRITE
# (a glob; writes to a matching path fail).
set -u
shopt -s nullglob

PROC=${FIRE_PREP_PROC:-/proc}
SYS=${FIRE_PREP_SYS:-/sys}
STATE=${FIRE_PREP_STATE:-/run/sarkhati-host-prep}
PF_KTHREAD=$((0x00200000))

DRY=0
WANT_FIFO=0
SYS_LIST="0,1"
REAPPLY=0
CPU_ALL=""

THREADS_SET=0
THREADS_MOVED=0
IRQS_SET=0
IRQS_MOVED=0
FAILURES=0
SKIP_KERNEL=0
SKIP_ENGINE=0
SKIP_IRQ=0
SKIP_GONE=0

CLASS=
AFFINITY=
STARTTIME=
COMM=
PARSED_PPID=
PARSED_FLAGS=
PARSED_START=

declare -A CMDEMPTY=()
declare -A ISENGINE=()

die() { echo "ERROR: $*" >&2; exit 1; }

say() {
    if [ "$DRY" = 1 ]; then
        printf 'dry-run: %s\n' "$*"
    else
        printf '%s\n' "$*"
    fi
}

reset_counts() {
    THREADS_SET=0
    THREADS_MOVED=0
    IRQS_SET=0
    IRQS_MOVED=0
    FAILURES=0
    SKIP_KERNEL=0
    SKIP_ENGINE=0
    SKIP_IRQ=0
    SKIP_GONE=0
}

summary() {
    printf 'summary: threads_moved=%s threads_set=%s irqs_moved=%s irqs_set=%s failures=%s skipped_kernel=%s skipped_engine=%s skipped_irq=%s skipped_gone=%s\n' \
        "$THREADS_MOVED" "$THREADS_SET" "$IRQS_MOVED" "$IRQS_SET" "$FAILURES" \
        "$SKIP_KERNEL" "$SKIP_ENGINE" "$SKIP_IRQ" "$SKIP_GONE"
}

# One line. FIRE_PREP_DENY_WRITE is a glob used by the scratch-dir tests.
write_text() {
    local path=$1 val=$2
    if [ -n "${FIRE_PREP_DENY_WRITE:-}" ] && [[ $path == $FIRE_PREP_DENY_WRITE ]]; then
        return 1
    fi
    printf '%s\n' "$val" > "$path"
}

write_lines() {
    local path=$1
    shift
    if [ -n "${FIRE_PREP_DENY_WRITE:-}" ] && [[ $path == $FIRE_PREP_DENY_WRITE ]]; then
        return 1
    fi
    printf '%s\n' "$@" > "$path"
}

save_once() {
    local path=$1 val=$2
    [ -f "$path" ] && return 0
    [ "$DRY" = 1 ] && return 0
    mkdir -p "$(dirname "$path")" || return 1
    write_text "$path" "$val"
}

need_root() {
    [ "$DRY" = 1 ] && return 0
    [ "$(id -u)" -eq 0 ] || die "must run as root (pass --dry-run to preview)"
}

# "0,1" / "0-1" / "1,0" / "0,2-3" -> sorted unique comma list.
expand_cpus() {
    local spec=$1 part a b i c joined=""
    local -a parts=() out=()
    spec=${spec//[[:space:]]/}
    [ -n "$spec" ] || return 1
    local IFS=,
    read -ra parts <<< "$spec"
    for part in "${parts[@]}"; do
        if [[ $part =~ ^([0-9]+)-([0-9]+)$ ]]; then
            a=$((10#${BASH_REMATCH[1]}))
            b=$((10#${BASH_REMATCH[2]}))
            [ "$a" -le "$b" ] || return 1
            for (( i = a; i <= b; i++ )); do
                out+=("$i")
            done
        elif [[ $part =~ ^[0-9]+$ ]]; then
            out+=("$((10#$part))")
        else
            return 1
        fi
    done
    [ "${#out[@]}" -ge 1 ] || return 1
    local sorted
    sorted=$(printf '%s\n' "${out[@]}" | sort -n | uniq)
    while IFS= read -r c; do
        [ -n "$c" ] || continue
        if [ -z "$joined" ]; then
            joined=$c
        else
            joined+=",$c"
        fi
    done <<< "$sorted"
    [ -n "$joined" ] || return 1
    printf '%s\n' "$joined"
}

masks_equal() {
    local a b
    a=$(expand_cpus "$1") || return 1
    b=$(expand_cpus "$2") || return 1
    [ "$a" = "$b" ]
}

# 0 when the mask includes a cpu outside the system list.
mask_outside_sys() {
    local mask=$1 sys=$2 expanded sys_e c
    local -a cs=()
    expanded=$(expand_cpus "$mask") || return 0
    sys_e=",$(expand_cpus "$sys")," || return 0
    local IFS=,
    read -ra cs <<< "$expanded"
    for c in "${cs[@]}"; do
        case "$sys_e" in
            *,"$c",*) ;;
            *) return 0 ;;
        esac
    done
    return 1
}

# This kernel's unbound-workqueue sysfs is a hex cpumask (the live file is
# "ffffff"), parsed by cpumask_parse, not a cpu list. Bits 0 and 1 are "3".
cpulist_to_hexmask() {
    local spec=$1 expanded c mask=0
    local -a bits=()
    expanded=$(expand_cpus "$spec") || return 1
    local IFS=,
    read -ra bits <<< "$expanded"
    for c in "${bits[@]}"; do
        if [ "$c" -ge 62 ]; then
            echo "cpu $c is too high to encode in the workqueue mask" >&2
            return 1
        fi
        mask=$(( mask | (1 << c) ))
    done
    printf '%x\n' "$mask"
}

all_cpus_spec() {
    local f="$SYS/devices/system/cpu/online" n
    if [ -r "$f" ]; then
        tr -d '[:space:]' < "$f"
        return 0
    fi
    n=${FIRE_PREP_NPROC:-$(nproc --all)}
    echo "0-$((n - 1))"
}

validate_sys_list() {
    local exp all sys_e c
    local -a cs=()
    exp=$(expand_cpus "$SYS_LIST") || die "--sys-cpus '$SYS_LIST' is not a cpu list like 0,1"
    SYS_LIST_CANON=$exp
    all=$(expand_cpus "$(all_cpus_spec)") || die "cannot read the online cpu list"
    sys_e=",$all,"
    local IFS=,
    read -ra cs <<< "$exp"
    for c in "${cs[@]}"; do
        case "$sys_e" in
            *,"$c",*) ;;
            *) die "system cpu $c is not online (online: $all)" ;;
        esac
    done
}

# Field 4 is ppid, field 9 is flags, field 22 is starttime. comm may contain spaces and ')'.
parse_stat_fields() {
    local st=$1 rest
    local -a f=()
    rest=${st##*)}
    rest=${rest#"${rest%%[![:space:]]*}"}
    [ -n "$rest" ] || return 1
    read -r -a f <<< "$rest"
    [ "${#f[@]}" -ge 20 ] || return 1
    PARSED_PPID=${f[1]}
    PARSED_FLAGS=${f[6]}
    PARSED_START=${f[19]}
    [[ $PARSED_PPID =~ ^[0-9]+$ ]] || return 1
    [[ $PARSED_FLAGS =~ ^[0-9]+$ ]] || return 1
    [[ $PARSED_START =~ ^[0-9]+$ ]] || return 1
}

cmdline_is_empty() {
    local pid=$1 raw
    if [ -n "${CMDEMPTY[$pid]+x}" ]; then
        [ "${CMDEMPTY[$pid]}" = 1 ]
        return
    fi
    if [ ! -r "$PROC/$pid/cmdline" ]; then
        CMDEMPTY[$pid]=1
        return 0
    fi
    # /proc/pid/cmdline is NUL-separated and reports st_size 0 even when it has bytes.
    raw=$(tr '\0' ' ' < "$PROC/$pid/cmdline" 2>/dev/null || true)
    raw=${raw//[[:space:]]/}
    if [ -z "$raw" ]; then
        CMDEMPTY[$pid]=1
        return 0
    fi
    CMDEMPTY[$pid]=0
    return 1
}

is_kthread() {
    local flags=$1 ppid=$2 empty=$3
    if (( (flags & PF_KTHREAD) != 0 )); then
        return 0
    fi
    if [ "$empty" = 1 ] && [ "$ppid" = 2 ]; then
        return 0
    fi
    return 1
}

is_engine_pid() {
    local pid=$1 exe
    if [ -n "${ISENGINE[$pid]+x}" ]; then
        [ "${ISENGINE[$pid]}" = 1 ]
        return
    fi
    exe=$(readlink "$PROC/$pid/exe" 2>/dev/null || true)
    case "$exe" in
        */sarkhati-fire-engine*) ISENGINE[$pid]=1 ;;
        *) ISENGINE[$pid]=0 ;;
    esac
    [ "${ISENGINE[$pid]}" = 1 ]
}

affinity_of_status() {
    local f=$1 line
    [ -r "$f" ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            Cpus_allowed_list:*)
                line=${line#Cpus_allowed_list:}
                line=${line//[[:space:]]/}
                [ -n "$line" ] || return 1
                printf '%s\n' "$line"
                return 0
                ;;
        esac
    done < "$f"
    return 1
}

# CLASS=kernel|engine|user|gone. Uses the leader's cmdline/exe and this tid's stat.
classify_thread() {
    local pid=$1 tid=$2 st empty=0
    CLASS=gone
    AFFINITY=
    STARTTIME=
    COMM=
    [ -r "$PROC/$pid/task/$tid/stat" ] || return 0
    st=$(cat "$PROC/$pid/task/$tid/stat" 2>/dev/null) || return 0
    parse_stat_fields "$st" || return 0
    STARTTIME=$PARSED_START
    if cmdline_is_empty "$pid"; then empty=1; fi
    if is_kthread "$PARSED_FLAGS" "$PARSED_PPID" "$empty"; then
        CLASS=kernel
        return 0
    fi
    if is_engine_pid "$pid"; then
        CLASS=engine
        return 0
    fi
    CLASS=user
    COMM=$(tr -d '\n' < "$PROC/$pid/task/$tid/comm" 2>/dev/null || true)
    [ -n "$COMM" ] || COMM=?
    AFFINITY=$(affinity_of_status "$PROC/$pid/task/$tid/status" 2>/dev/null || true)
}

# /proc/<tid> exists for non-leader threads even though readdir of /proc hides them.
classify_tid() {
    local tid=$1 st empty=0
    CLASS=gone
    AFFINITY=
    STARTTIME=
    COMM=
    [ -r "$PROC/$tid/stat" ] || return 0
    st=$(cat "$PROC/$tid/stat" 2>/dev/null) || return 0
    parse_stat_fields "$st" || return 0
    STARTTIME=$PARSED_START
    if cmdline_is_empty "$tid"; then empty=1; fi
    if is_kthread "$PARSED_FLAGS" "$PARSED_PPID" "$empty"; then
        CLASS=kernel
        return 0
    fi
    if is_engine_pid "$tid"; then
        CLASS=engine
        return 0
    fi
    CLASS=user
    COMM=$(tr -d '\n' < "$PROC/$tid/comm" 2>/dev/null || true)
    [ -n "$COMM" ] || COMM=?
    AFFINITY=$(affinity_of_status "$PROC/$tid/status" 2>/dev/null || true)
}

set_affinity() {
    local list=$1 tid=$2
    if [ -n "${FIRE_PREP_TASKSET:-}" ]; then
        "$FIRE_PREP_TASKSET" -c "$list" -p "$tid"
    else
        # util-linux taskset stops option parsing at the first operand: `-c LIST -p TID`
        # would try to exec `-p`. The pid form must be `-pc LIST TID`.
        taskset -pc "$list" "$tid" > /dev/null
    fi
}

sc() {
    if [ -n "${FIRE_PREP_SYSTEMCTL:-}" ]; then
        "$FIRE_PREP_SYSTEMCTL" "$@"
    else
        systemctl "$@"
    fi
}

irqbalance_is_active() {
    if [ -n "${FIRE_PREP_SYSTEMCTL:-}" ]; then
        "$FIRE_PREP_SYSTEMCTL" is-active --quiet irqbalance
        return
    fi
    if command -v systemctl > /dev/null 2>&1; then
        if systemctl is-active --quiet irqbalance; then
            return 0
        fi
    fi
    if command -v pgrep > /dev/null 2>&1; then
        pgrep -x irqbalance > /dev/null 2>&1
        return
    fi
    return 1
}

meta_get() {
    local key=$1
    [ -r "$STATE/applied" ] || return 1
    sed -n "s/^${key}=//p" "$STATE/applied" | head -n 1
}

apply_sysctl() {
    local key=$1 new=$2 save=$3 path old
    path="$PROC/sys/kernel/$key"
    if [ ! -r "$path" ]; then
        echo "ERROR: $path is missing" >&2
        FAILURES=$((FAILURES + 1))
        return
    fi
    old=$(tr -d '[:space:]' < "$path")
    if ! save_once "$save" "$old"; then
        echo "ERROR: could not save the previous kernel.$key" >&2
        FAILURES=$((FAILURES + 1))
        return
    fi
    say "kernel.$key $old -> $new"
    if [ "$DRY" != 1 ]; then
        if ! write_text "$path" "$new"; then
            echo "ERROR: could not set kernel.$key=$new" >&2
            FAILURES=$((FAILURES + 1))
        fi
    fi
}

apply_irqbalance() {
    local state=inactive
    if irqbalance_is_active; then
        state=active
    fi
    if ! save_once "$STATE/irqbalance" "$state"; then
        echo "ERROR: could not save the irqbalance state" >&2
        FAILURES=$((FAILURES + 1))
        return
    fi
    if [ "$state" != active ]; then
        say "irqbalance already inactive"
        return
    fi
    say "stop irqbalance (systemctl stop; not a signal)"
    if [ "$DRY" = 1 ]; then
        return
    fi
    if ! sc stop irqbalance; then
        echo "ERROR: systemctl stop irqbalance failed; not signalling the process" >&2
        FAILURES=$((FAILURES + 1))
        return
    fi
    if irqbalance_is_active; then
        echo "ERROR: irqbalance is still active after systemctl stop; not signalling it" >&2
        FAILURES=$((FAILURES + 1))
    fi
}

apply_irqs() {
    local irqdir n f old changed save
    for irqdir in "$PROC"/irq/[0-9]*; do
        [ -d "$irqdir" ] || continue
        n=${irqdir##*/}
        f="$irqdir/smp_affinity_list"
        if [ ! -r "$f" ]; then
            SKIP_IRQ=$((SKIP_IRQ + 1))
            continue
        fi
        old=$(tr -d '[:space:]' < "$f" 2>/dev/null || true)
        if [ -z "$old" ]; then
            SKIP_IRQ=$((SKIP_IRQ + 1))
            continue
        fi
        changed=0
        if ! masks_equal "$old" "$SYS_LIST"; then
            changed=1
        fi
        if [ "$DRY" = 1 ]; then
            say "irq $n smp_affinity_list $old -> $SYS_LIST"
            IRQS_SET=$((IRQS_SET + 1))
            [ "$changed" = 1 ] && IRQS_MOVED=$((IRQS_MOVED + 1))
            continue
        fi
        save="$STATE/irqs/$n"
        if ! save_once "$save" "$old"; then
            echo "ERROR: could not save irq $n affinity" >&2
            FAILURES=$((FAILURES + 1))
            continue
        fi
        if write_text "$f" "$SYS_LIST"; then
            say "irq $n smp_affinity_list $old -> $SYS_LIST"
            IRQS_SET=$((IRQS_SET + 1))
            [ "$changed" = 1 ] && IRQS_MOVED=$((IRQS_MOVED + 1))
        else
            # Managed IRQs refuse the write. Leave the saved value for restore.
            SKIP_IRQ=$((SKIP_IRQ + 1))
        fi
    done
}

apply_threads() {
    local pidpath pid tidpath tid changed save
    for pidpath in "$PROC"/[0-9]*; do
        [ -d "$pidpath/task" ] || continue
        pid=${pidpath##*/}
        [[ $pid =~ ^[0-9]+$ ]] || continue
        for tidpath in "$pidpath"/task/[0-9]*; do
            [ -d "$tidpath" ] || continue
            tid=${tidpath##*/}
            classify_thread "$pid" "$tid"
            case "$CLASS" in
                gone)
                    SKIP_GONE=$((SKIP_GONE + 1))
                    continue
                    ;;
                kernel)
                    SKIP_KERNEL=$((SKIP_KERNEL + 1))
                    continue
                    ;;
                engine)
                    SKIP_ENGINE=$((SKIP_ENGINE + 1))
                    continue
                    ;;
                user) ;;
                *)
                    FAILURES=$((FAILURES + 1))
                    continue
                    ;;
            esac
            if [ -z "$AFFINITY" ] || [ -z "$STARTTIME" ]; then
                echo "ERROR: tid $tid disappeared or has no affinity; left untouched" >&2
                FAILURES=$((FAILURES + 1))
                continue
            fi
            changed=0
            if ! masks_equal "$AFFINITY" "$SYS_LIST"; then
                changed=1
            fi
            save="$STATE/threads/$tid"
            if [ "$DRY" != 1 ] && [ ! -f "$save" ]; then
                mkdir -p "$STATE/threads" || {
                    FAILURES=$((FAILURES + 1))
                    continue
                }
                if ! write_text "$save" "$STARTTIME $AFFINITY"; then
                    echo "ERROR: could not save affinity of tid $tid; left untouched" >&2
                    FAILURES=$((FAILURES + 1))
                    continue
                fi
            fi
            say "thread $tid ($COMM) affinity $AFFINITY -> $SYS_LIST"
            if [ "$DRY" != 1 ]; then
                if ! set_affinity "$SYS_LIST" "$tid"; then
                    echo "ERROR: could not set affinity of tid $tid" >&2
                    FAILURES=$((FAILURES + 1))
                    continue
                fi
            fi
            THREADS_SET=$((THREADS_SET + 1))
            [ "$changed" = 1 ] && THREADS_MOVED=$((THREADS_MOVED + 1))
        done
    done
}

apply_workqueue() {
    local f="$SYS/devices/virtual/workqueue/cpumask" old new
    if [ ! -e "$f" ]; then
        say "workqueue cpumask absent, skipped"
        return
    fi
    if [ ! -r "$f" ]; then
        echo "ERROR: $f is not readable" >&2
        FAILURES=$((FAILURES + 1))
        return
    fi
    old=$(tr -d '[:space:]' < "$f")
    if ! new=$(cpulist_to_hexmask "$SYS_LIST"); then
        FAILURES=$((FAILURES + 1))
        return
    fi
    if ! save_once "$STATE/workqueue" "$old"; then
        echo "ERROR: could not save the workqueue cpumask" >&2
        FAILURES=$((FAILURES + 1))
        return
    fi
    say "workqueue cpumask $old -> $new"
    if [ "$DRY" != 1 ]; then
        if ! write_text "$f" "$new"; then
            echo "ERROR: could not set the workqueue cpumask" >&2
            FAILURES=$((FAILURES + 1))
        fi
    fi
}

begin_apply() {
    local now all
    if [ -f "$STATE/applied" ]; then
        local saved_sys saved_fifo saved_at
        saved_sys=$(meta_get sys_cpus || true)
        saved_fifo=$(meta_get fifo || true)
        saved_at=$(meta_get applied_at || true)
        if [ "$saved_sys" != "$SYS_LIST" ] || [ "$saved_fifo" != "$WANT_FIFO" ]; then
            die "already applied with sys_cpus=${saved_sys:-?} fifo=${saved_fifo:-?}; restore before applying different options"
        fi
        REAPPLY=1
        CPU_ALL=$(meta_get cpu_all || true)
        say "already applied since ${saved_at:-?}; re-asserting without overwriting saved originals"
        return
    fi
    REAPPLY=0
    CPU_ALL=$(all_cpus_spec)
    if [ "$DRY" = 1 ]; then
        return
    fi
    umask 077
    mkdir -p "$STATE" || die "cannot create $STATE"
    chmod 0700 "$STATE" || die "cannot chmod 0700 $STATE"
    now=$(TZ=Asia/Tehran date -Iseconds)
    write_lines "$STATE/applied" \
        "applied_at=$now" \
        "sys_cpus=$SYS_LIST" \
        "fifo=$WANT_FIFO" \
        "cpu_all=$CPU_ALL" || die "cannot write $STATE/applied"
    chmod 0600 "$STATE/applied" || true
}

cmd_apply() {
    DRY=0
    WANT_FIFO=0
    SYS_LIST="0,1"
    while [ $# -gt 0 ]; do
        case "$1" in
            --dry-run) DRY=1 ;;
            --fifo) WANT_FIFO=1 ;;
            --sys-cpus)
                shift
                [ -n "${1:-}" ] || die "--sys-cpus needs a list like 0,1"
                SYS_LIST=$1
                ;;
            *) die "unknown argument: $1" ;;
        esac
        shift
    done
    validate_sys_list
    need_root
    reset_counts
    umask 077
    say "apply sys_cpus=$SYS_LIST fifo=$WANT_FIFO"
    begin_apply
    apply_sysctl sched_autogroup_enabled 0 "$STATE/autogroup"
    if [ "$WANT_FIFO" = 1 ]; then
        apply_sysctl sched_rt_runtime_us -1 "$STATE/rt_runtime"
    else
        say "kernel.sched_rt_runtime_us left unchanged (pass --fifo to set -1)"
    fi
    apply_irqbalance
    apply_irqs
    apply_threads
    apply_workqueue
    summary
    if [ "$DRY" = 1 ]; then
        echo "dry-run: no changes made. IRQ writes that the kernel refuses are skipped only on a real apply."
        return 0
    fi
    if [ "$FAILURES" -gt 0 ]; then
        echo "ERROR: apply finished with $FAILURES failure(s). State kept at $STATE so restore can undo what was saved." >&2
        return 1
    fi
    echo "applied. Restore with: scripts/fire-host-prep.sh restore"
}

restore_sysctl() {
    local key=$1 save=$2 path old
    path="$PROC/sys/kernel/$key"
    if [ ! -f "$save" ]; then
        echo "ERROR: no saved value for kernel.$key" >&2
        FAILURES=$((FAILURES + 1))
        return
    fi
    old=$(tr -d '[:space:]' < "$save")
    say "restore kernel.$key -> $old"
    if [ "$DRY" != 1 ]; then
        if ! write_text "$path" "$old"; then
            echo "ERROR: could not restore kernel.$key" >&2
            FAILURES=$((FAILURES + 1))
        fi
    fi
}

restore_workqueue() {
    local f="$SYS/devices/virtual/workqueue/cpumask" old
    if [ ! -f "$STATE/workqueue" ]; then
        say "workqueue cpumask was not saved"
        return
    fi
    old=$(tr -d '[:space:]' < "$STATE/workqueue")
    say "restore workqueue cpumask -> $old"
    if [ "$DRY" != 1 ]; then
        if [ ! -e "$f" ] || ! write_text "$f" "$old"; then
            echo "ERROR: could not restore the workqueue cpumask" >&2
            FAILURES=$((FAILURES + 1))
        fi
    fi
}

restore_threads() {
    local f tid start saved cur pidpath pid tidpath
    local -A handled=()
    for f in "$STATE"/threads/*; do
        [ -f "$f" ] || continue
        tid=${f##*/}
        read -r start saved < "$f" || {
            echo "ERROR: cannot read $f" >&2
            FAILURES=$((FAILURES + 1))
            continue
        }
        classify_tid "$tid"
        if [ "$CLASS" = gone ]; then
            SKIP_GONE=$((SKIP_GONE + 1))
            continue
        fi
        cur=$STARTTIME
        if [ "$cur" != "$start" ]; then
            # pid reused: do not put the previous process's mask on this one.
            continue
        fi
        if [ "$CLASS" = kernel ] || [ "$CLASS" = engine ]; then
            continue
        fi
        handled[$tid]=1
        say "restore thread $tid ($COMM) affinity -> $saved"
        if [ "$DRY" != 1 ]; then
            if ! set_affinity "$saved" "$tid"; then
                echo "ERROR: could not restore affinity of tid $tid" >&2
                FAILURES=$((FAILURES + 1))
            else
                THREADS_SET=$((THREADS_SET + 1))
                THREADS_MOVED=$((THREADS_MOVED + 1))
            fi
        else
            THREADS_SET=$((THREADS_SET + 1))
            THREADS_MOVED=$((THREADS_MOVED + 1))
        fi
    done
    # Threads created after apply inherited the system-cpu mask and have no save record.
    # A reused tid (start time mismatch) is treated the same when it currently wears that mask.
    for pidpath in "$PROC"/[0-9]*; do
        [ -d "$pidpath/task" ] || continue
        pid=${pidpath##*/}
        [[ $pid =~ ^[0-9]+$ ]] || continue
        for tidpath in "$pidpath"/task/[0-9]*; do
            [ -d "$tidpath" ] || continue
            tid=${tidpath##*/}
            [ -n "${handled[$tid]:-}" ] && continue
            classify_thread "$pid" "$tid"
            case "$CLASS" in
                user) ;;
                kernel) SKIP_KERNEL=$((SKIP_KERNEL + 1)); continue ;;
                engine) SKIP_ENGINE=$((SKIP_ENGINE + 1)); continue ;;
                *) continue ;;
            esac
            [ -n "$AFFINITY" ] || continue
            # A matching save was handled above. A mismatched save is not "this" thread.
            if [ -f "$STATE/threads/$tid" ]; then
                read -r start saved < "$STATE/threads/$tid" || continue
                if [ "$start" = "$STARTTIME" ]; then
                    continue
                fi
            fi
            if masks_equal "$AFFINITY" "$SYS_LIST"; then
                say "reset thread $tid ($COMM) affinity $AFFINITY -> $CPU_ALL (born after apply, or pid reused)"
                if [ "$DRY" != 1 ]; then
                    if ! set_affinity "$CPU_ALL" "$tid"; then
                        echo "ERROR: could not widen affinity of tid $tid" >&2
                        FAILURES=$((FAILURES + 1))
                    else
                        THREADS_SET=$((THREADS_SET + 1))
                        THREADS_MOVED=$((THREADS_MOVED + 1))
                    fi
                else
                    THREADS_SET=$((THREADS_SET + 1))
                    THREADS_MOVED=$((THREADS_MOVED + 1))
                fi
            fi
        done
    done
}

restore_irqs() {
    local f n old live
    for f in "$STATE"/irqs/*; do
        [ -f "$f" ] || continue
        n=${f##*/}
        old=$(tr -d '[:space:]' < "$f")
        live="$PROC/irq/$n/smp_affinity_list"
        say "restore irq $n smp_affinity_list -> $old"
        if [ "$DRY" = 1 ]; then
            IRQS_SET=$((IRQS_SET + 1))
            IRQS_MOVED=$((IRQS_MOVED + 1))
            continue
        fi
        if [ ! -e "$live" ] || ! write_text "$live" "$old"; then
            SKIP_IRQ=$((SKIP_IRQ + 1))
            continue
        fi
        IRQS_SET=$((IRQS_SET + 1))
        IRQS_MOVED=$((IRQS_MOVED + 1))
    done
}

remove_state() {
    case "$STATE" in
        /run/sarkhati-host-prep|/tmp/*) ;;
        *) die "refusing to remove unexpected state directory $STATE" ;;
    esac
    rm -rf "$STATE"
}

cmd_restore() {
    DRY=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --dry-run) DRY=1 ;;
            *) die "unknown argument: $1" ;;
        esac
        shift
    done
    if [ ! -f "$STATE/applied" ]; then
        echo "not applied; nothing to restore"
        return 0
    fi
    need_root
    reset_counts
    umask 077
    SYS_LIST=$(meta_get sys_cpus || true)
    CPU_ALL=$(meta_get cpu_all || true)
    [ -n "$SYS_LIST" ] || die "$STATE/applied has no sys_cpus"
    [ -n "$CPU_ALL" ] || CPU_ALL=$(all_cpus_spec)
    say "restore sys_cpus=$SYS_LIST cpu_all=$CPU_ALL"
    # Undo in reverse order: workqueue, threads, irqs, rt runtime, autogroup.
    restore_workqueue
    restore_threads
    restore_irqs
    if [ -f "$STATE/irqbalance" ]; then
        local was
        was=$(tr -d '[:space:]' < "$STATE/irqbalance")
        if [ "$was" = active ]; then
            say "start irqbalance"
            if [ "$DRY" != 1 ]; then
                if ! sc start irqbalance; then
                    echo "ERROR: systemctl start irqbalance failed" >&2
                    FAILURES=$((FAILURES + 1))
                fi
            fi
        else
            say "irqbalance was inactive; not starting it"
        fi
    fi
    if [ -f "$STATE/rt_runtime" ]; then
        restore_sysctl sched_rt_runtime_us "$STATE/rt_runtime"
    fi
    if [ -f "$STATE/autogroup" ]; then
        restore_sysctl sched_autogroup_enabled "$STATE/autogroup"
    else
        echo "ERROR: no saved kernel.sched_autogroup_enabled" >&2
        FAILURES=$((FAILURES + 1))
    fi
    summary
    if [ "$DRY" = 1 ]; then
        echo "dry-run: no changes made; state directory kept"
        return 0
    fi
    if [ "$FAILURES" -gt 0 ]; then
        echo "ERROR: restore incomplete; state directory kept at $STATE" >&2
        return 1
    fi
    remove_state
    echo "restored; state directory removed"
}

cmd_status() {
    local applied=0 since sys irq_out=0 thr_out=0 state=inactive
    local pidpath pid tidpath tid irqdir n aff
    if [ -r "$STATE/applied" ]; then
        applied=1
        since=$(meta_get applied_at || true)
        sys=$(meta_get sys_cpus || true)
        [ -n "$sys" ] || sys="0,1"
    else
        sys="0,1"
    fi
    if [ "$applied" = 1 ]; then
        echo "fire-host-prep: applied since ${since:-?}"
    else
        echo "fire-host-prep: not applied"
    fi
    echo "sys_cpus=$sys"
    if [ -r "$PROC/sys/kernel/sched_autogroup_enabled" ]; then
        echo "kernel.sched_autogroup_enabled=$(tr -d '[:space:]' < "$PROC/sys/kernel/sched_autogroup_enabled")"
    else
        echo "kernel.sched_autogroup_enabled=?"
    fi
    if [ -r "$PROC/sys/kernel/sched_rt_runtime_us" ]; then
        echo "kernel.sched_rt_runtime_us=$(tr -d '[:space:]' < "$PROC/sys/kernel/sched_rt_runtime_us")"
    else
        echo "kernel.sched_rt_runtime_us=?"
    fi
    if irqbalance_is_active; then
        state=active
    fi
    echo "irqbalance=$state"
    for irqdir in "$PROC"/irq/[0-9]*; do
        [ -r "$irqdir/smp_affinity_list" ] || continue
        n=$(tr -d '[:space:]' < "$irqdir/smp_affinity_list" 2>/dev/null || true)
        [ -n "$n" ] || continue
        if mask_outside_sys "$n" "$sys"; then
            irq_out=$((irq_out + 1))
        fi
    done
    echo "irqs_on_non_system_cpus=$irq_out"
    for pidpath in "$PROC"/[0-9]*; do
        [ -d "$pidpath/task" ] || continue
        pid=${pidpath##*/}
        [[ $pid =~ ^[0-9]+$ ]] || continue
        for tidpath in "$pidpath"/task/[0-9]*; do
            [ -d "$tidpath" ] || continue
            tid=${tidpath##*/}
            classify_thread "$pid" "$tid"
            [ "$CLASS" = user ] || continue
            [ -n "$AFFINITY" ] || continue
            if mask_outside_sys "$AFFINITY" "$sys"; then
                thr_out=$((thr_out + 1))
            fi
        done
    done
    echo "userspace_threads_on_non_system_cpus=$thr_out"
}

usage() {
    cat <<'EOF'
scripts/fire-host-prep.sh apply [--fifo] [--sys-cpus 0,1] [--dry-run]
scripts/fire-host-prep.sh restore [--dry-run]
scripts/fire-host-prep.sh status

apply pins non-engine userspace threads, IRQ affinities, and the unbound
workqueue cpumask to the system cpus, sets sched_autogroup_enabled=0, and
(only with --fifo) sets sched_rt_runtime_us=-1. restore puts the saved
values back. A second apply does not overwrite the saved originals.
EOF
}

main() {
    local cmd=${1:-}
    if [ -z "$cmd" ]; then
        usage
        exit 2
    fi
    shift
    case "$cmd" in
        apply) cmd_apply "$@" ;;
        restore) cmd_restore "$@" ;;
        status) cmd_status "$@" ;;
        -h|--help|help) usage ;;
        *)
            usage >&2
            die "unknown command: $cmd"
            ;;
    esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi

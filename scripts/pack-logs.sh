#!/bin/bash
# Zip exactly one day's logs and print the command that downloads the zip.
# Read-only for the logs: nothing is moved, deleted or changed.
#
#   scripts/pack-logs.sh                 # today
#   scripts/pack-logs.sh 2026-11-10      # another day
#   scripts/pack-logs.sh --reports       # also reports/ of that day (the same JSON is already at the end of each fire log)
#
# In the zip: every file under logs/ whose name contains the date
# (logs/A<n>/fire-<date>.log, logs/clock-<date>.log, logs/fire-<date>.log,
# and any .prev-<time> copy of them). Nothing else.
# Out:  exports/sarkhati-logs-<date>.zip   (rebuilt on every run)
#
# The script refuses to pack if a file contains a password, a user id from
# .env, or a session token.
#
# This server cannot open a connection to your computer, so the copy is
# started from your side; the script prints the exact line for it.
set -u
ROOT=${PACK_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}
OUT=${PACK_OUT:-$ROOT/exports}

day=$(date +%F)
reports=0
for a in "$@"; do
    case "$a" in
        --reports) reports=1 ;;
        [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) day=$a ;;
        *) sed -n '2,8p' "$0"; exit 2 ;;
    esac
done
date -d "$day" > /dev/null 2>&1 || { echo "not a date: $day"; exit 2; }

if [ "$day" = "$(date +%F)" ]; then
    for p in $(pgrep -f 'sarkhati-fire-engine[^ ]* fire' 2> /dev/null); do
        case "$(readlink "/proc/$p/exe" 2> /dev/null)" in
            */sarkhati-fire-engine*) echo "WARNING: an engine is still running; its log is not complete yet"; break ;;
        esac
    done
    [ "$(date +%H%M)" -lt 0901 ] && echo "WARNING: logs/clock-$day.log is written until 09:00; it is not complete yet"
fi

mkdir -p "$OUT" || exit 1
# keep exports/ out of "git status" without touching .gitignore
ex=$ROOT/.git/info/exclude
if [ "$OUT" = "$ROOT/exports" ] && [ -d "$ROOT/.git/info" ] && ! grep -qx '/exports/' "$ex" 2> /dev/null; then
    echo '/exports/' >> "$ex"
fi

zip=$OUT/sarkhati-logs-$day.zip
python3 - "$ROOT" "$day" "$reports" "$zip" <<'PY' || exit 1
import hashlib, os, re, sys, zipfile
root, day, reports, out = sys.argv[1], sys.argv[2], sys.argv[3] == '1', sys.argv[4]

files = []
for top in ['logs'] + (['reports'] if reports else []):
    for d, _, names in os.walk(os.path.join(root, top)):
        for n in names:
            if day in n:
                files.append(os.path.relpath(os.path.join(d, n), root))
def order(p):
    return [int(x) if x.isdigit() else x for x in re.split(r'(\d+)', p)]
files.sort(key=order)
if not files:
    print('no log of %s under %s/logs' % (day, root))
    sys.exit(1)

# nothing secret may leave the server
secrets = []
env = os.path.join(root, '.env')
if os.path.exists(env):
    for line in open(env, errors='replace'):
        m = re.match(r'\s*(?:export\s+)?BROKER_(?:USER|PASS)\w*\s*=\s*(.*)', line)
        if m:
            v = m.group(1).strip().strip('"\'')
            if len(v) >= 6:
                secrets.append(v.encode())
token = re.compile(rb'eyJ[A-Za-z0-9_-]{20,}|(?i:bearer)\s+[A-Za-z0-9._-]{20,}')
sums = {}
for f in files:
    data = open(os.path.join(root, f), 'rb').read()
    sums[f] = (hashlib.sha256(data).hexdigest(), len(data))
    if token.search(data) or any(s in data for s in secrets):
        print('REFUSED: %s contains a password, a user id or a session token. Nothing was packed.' % f)
        sys.exit(1)

top = 'sarkhati-logs-' + day
tmp = out + '.tmp'
with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for f in files:
        z.write(os.path.join(root, f), top + '/' + f)

# read the zip back and compare every file with what is on disk now
with zipfile.ZipFile(tmp) as z:
    names = z.namelist()
    if z.testzip() is not None or sorted(names) != sorted(top + '/' + f for f in files):
        print('zip check failed'); os.remove(tmp); sys.exit(1)
    for f in files:
        if hashlib.sha256(z.read(top + '/' + f)).hexdigest() != sums[f][0]:
            print('zip check failed: %s changed while it was packed, run again' % f)
            os.remove(tmp); sys.exit(1)
os.replace(tmp, out)

for f in files:
    print('  %8d  %s' % (sums[f][1], f))
print('%d files, %d bytes -> %s (%d bytes)' % (len(files), sum(s[1] for s in sums.values()), out, os.path.getsize(out)))
print('sha256 %s' % hashlib.sha256(open(out, 'rb').read()).hexdigest())
PY

host=${PACK_HOST:-$(ip -4 route get 1.1.1.1 2> /dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')}
echo
echo "download (run on your own computer, in the folder where you want the file):"
echo "  scp $(id -un)@${host:-SERVER}:$zip ."

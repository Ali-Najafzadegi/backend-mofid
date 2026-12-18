#!/usr/bin/env python3
"""Shadow probe: record the market-status flip around the gate. No orders.

  scripts/market-status-shadow.py probe --account A9
      One GET (off-hours only) to see the response shape. Writes a redacted
      sample under logs/market-status-shadow-sample.json.

  scripts/market-status-shadow.py record --account A9
      Start before 08:40 Tehran. Stay silent until 08:44:58, then GET at most
      20 requests/second until 08:45:02. Writes logs/market-status-shadow-YYYY-MM-DD.jsonl.

Endpoints (read-only):
  GET  /market-data/api/v1/market-status/latest
  POST /symbols/api/marketdata   GraphQL { stateCode } for --isin (not an order)

Must run on a host other than the fire server (Ali). The fire host IP is refused
unless --allow-on-fire-host is passed (probe/testing only).

Logs: send_ns, recv_ns, http status, Date header, parsed status fields.
Never tokens, cookies, Authorization, order ids, national ids, or person names.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
from http.client import HTTPSConnection
from pathlib import Path

TEHRAN = dt.timezone(dt.timedelta(hours=3, minutes=30))
BASE_DEFAULT = "https://api-mts.orbis.easytrader.ir"
MARKET_STATUS_PATH = "/market-data/api/v1/market-status/latest"
MARKETDATA_PATH = "/symbols/api/marketdata"
ISIN_DEFAULT = "IRO5MYKT0001"
FIRE_HOST_IPS = frozenset(
    ip.strip()
    for ip in (os.environ.get("FIRE_HOST_IPS") or "94.182.91.168").split(",")
    if ip.strip()
)
# Tehran civil times
RECORD_MUST_START_BEFORE = dt.time(8, 40)
WINDOW_FROM = dt.time(8, 44, 58)
WINDOW_TO = dt.time(8, 45, 2)
# Off-hours for the one-shot probe (same idea as oms-clock Stage 3)
PROBE_FORBIDDEN = (dt.time(8, 30), dt.time(12, 35))
MAX_RPS = 20
ORDER_PATH_RE = re.compile(r"/core/api/v2/order|/ms/api/MarketSheet/order-place", re.I)


def root_dir() -> Path:
    return Path(os.environ.get("FIRE_ROOT") or Path(__file__).resolve().parents[1])


def tehran_now() -> dt.datetime:
    fake = os.environ.get("MARKET_STATUS_NOW")
    if fake:
        return dt.datetime.fromisoformat(fake).replace(tzinfo=TEHRAN)
    return dt.datetime.now(TEHRAN)


def today() -> str:
    return os.environ.get("FIRE_TODAY") or tehran_now().strftime("%Y-%m-%d")


def local_ips() -> set[str]:
    found = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, proto=socket.IPPROTO_TCP):
            found.add(info[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        found.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    # also parse `hostname -I` style via /proc
    try:
        for line in Path("/proc/net/fib_trie").read_text(errors="replace").splitlines():
            pass
    except OSError:
        pass
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2)
        found.update(out.stdout.split())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {ip for ip in found if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip)}


def refuse_fire_host(allow: bool) -> None:
    mine = local_ips()
    hit = mine & FIRE_HOST_IPS
    if hit and not allow:
        print(
            "refused: this looks like the fire host (%s). "
            "Run on Ali's machine, or pass --allow-on-fire-host only for a dry probe."
            % ", ".join(sorted(hit)),
            file=sys.stderr,
        )
        raise SystemExit(2)


def load_token(accounts_dir: Path, account: str) -> str:
    path = accounts_dir / account / "token-cache"
    if not path.is_file():
        raise SystemExit("ERROR: %s has no token-cache (log in first)" % account)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SystemExit("ERROR: cannot read token-cache: %s" % e)
    token = data.get("access_token") or (data.get("tokens") or {}).get("access_token")
    if not token or not isinstance(token, str):
        raise SystemExit("ERROR: token-cache has no access_token")
    return token


def assert_not_order_path(path: str) -> None:
    if ORDER_PATH_RE.search(path):
        raise SystemExit("refused: order path is never contacted: %s" % path)


def redact(text: str, token: str) -> str:
    if token and token in text:
        text = text.replace(token, "<redacted>")
    # strip common secret-looking shapes
    text = re.sub(r"Bearer\s+[A-Za-z0-9._\-]+", "Bearer <redacted>", text)
    return text


def parse_status_body(tag: str, body: bytes) -> dict:
    """Extract compact status fields; drop narrative text to keep logs small."""
    out: dict = {"tag": tag}
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except (UnicodeDecodeError, ValueError):
        out["parse"] = "non-json"
        out["body_len"] = len(body)
        return out
    if tag == "market-status":
        latest = data.get("latest") if isinstance(data, dict) else None
        payload = (latest or {}).get("payload") if isinstance(latest, dict) else None
        phase = (payload or {}).get("phase") if isinstance(payload, dict) else None
        out["phase"] = phase
        out["slot_time"] = (payload or {}).get("slotTime") if isinstance(payload, dict) else None
        out["updated_at"] = (latest or {}).get("updatedAt") if isinstance(latest, dict) else None
        # liquidity group states only (no amounts)
        groups = ((payload or {}).get("liquidityFlow") or {}).get("groups") if isinstance(payload, dict) else None
        if isinstance(groups, list):
            out["group_states"] = [
                {"group": g.get("group"), "state": g.get("state")}
                for g in groups if isinstance(g, dict)
            ]
    elif tag == "symbol-state":
        rows = (((data.get("data") or {}).get("marketData")) if isinstance(data, dict) else None)
        if isinstance(rows, list) and rows:
            row = rows[0] if isinstance(rows[0], dict) else {}
            out["state_code"] = row.get("stateCode")
            out["symbol_isin"] = row.get("symbolIsin")
        if isinstance(data, dict) and data.get("errors"):
            out["graphql_errors"] = True
    else:
        out["keys"] = sorted(data.keys()) if isinstance(data, dict) else None
    return out


class BrokerSession:
    """Keep-alive HTTPS client. Authorization stays in memory, never logged."""

    def __init__(self, base_url: str, token: str, timeout: float = 5.0):
        self.base = base_url.rstrip("/")
        if "://" not in self.base:
            raise ValueError("base_url needs a scheme")
        rest = self.base.split("://", 1)[1]
        self.host = rest.split("/", 1)[0]
        self.timeout = timeout
        self.token = token
        self.ctx = ssl.create_default_context()
        self.conn = HTTPSConnection(self.host, context=self.ctx, timeout=timeout)

    def close(self) -> None:
        try:
            self.conn.close()
        except OSError:
            pass

    def request(self, method: str, path: str, body: bytes | None = None) -> dict:
        assert_not_order_path(path)
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://d.easytrader.ir",
            "Referer": "https://d.easytrader.ir/",
            "User-Agent": "sarkhati-market-status-shadow/1.0",
            "Connection": "keep-alive",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        send_ns = time.time_ns()

        def once() -> tuple[int, str | None, bytes]:
            self.conn.request(method, path, body=body, headers=headers)
            resp = self.conn.getresponse()
            return resp.status, resp.getheader("Date"), resp.read()

        try:
            status, date_h, raw = once()
        except Exception:
            try:
                self.conn.close()
            except OSError:
                pass
            self.conn = HTTPSConnection(self.host, context=self.ctx, timeout=self.timeout)
            try:
                status, date_h, raw = once()
            except Exception as e2:
                recv_ns = time.time_ns()
                return {
                    "send_ns": send_ns,
                    "recv_ns": recv_ns,
                    "status": None,
                    "date": None,
                    "error": type(e2).__name__,
                    "rtt_ms": round((recv_ns - send_ns) / 1e6, 3),
                    "body": b"",
                }
        recv_ns = time.time_ns()
        return {
            "send_ns": send_ns,
            "recv_ns": recv_ns,
            "status": status,
            "date": date_h,
            "rtt_ms": round((recv_ns - send_ns) / 1e6, 3),
            "body": raw,
        }


def symbol_state_body(isin: str) -> bytes:
    query = (
        'query {marketData(request: { isins: ["%s"] }) { symbolIsin stateCode }}'
        % isin
    )
    return json.dumps({"query": query}, separators=(",", ":")).encode("utf-8")


def inside_probe_forbidden(now: dt.datetime) -> bool:
    t = now.timetz().replace(tzinfo=None)
    lo, hi = PROBE_FORBIDDEN
    return lo <= t <= hi


def window_bounds(day: str) -> tuple[int, int]:
    """Epoch ns for today's WINDOW_FROM .. WINDOW_TO in Tehran."""
    base = dt.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=TEHRAN)

    def at(t: dt.time) -> int:
        return int(base.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0).timestamp() * 1e9)

    return at(WINDOW_FROM), at(WINDOW_TO)


def cmd_probe(args) -> int:
    refuse_fire_host(args.allow_on_fire_host)
    now = tehran_now()
    if inside_probe_forbidden(now) and not args.force_hours:
        print("probe: refused inside 08:30–12:35 Tehran (off-hours only).")
        return 2
    token = load_token(Path(args.accounts_dir), args.account)
    sess = BrokerSession(args.base_url, token)
    try:
        print("probe: GET", MARKET_STATUS_PATH, "account=%s" % args.account)
        row = sess.request("GET", MARKET_STATUS_PATH)
        parsed = parse_status_body("market-status", row.pop("body", b"") or b"")
        out = {
            "event": "probe",
            "account_slot": args.account,
            "path": MARKET_STATUS_PATH,
            "method": "GET",
            "send_ns": row["send_ns"],
            "recv_ns": row["recv_ns"],
            "status": row["status"],
            "date": row["date"],
            "rtt_ms": row["rtt_ms"],
            **parsed,
        }
        print(json.dumps({k: v for k, v in out.items() if k != "body"}, ensure_ascii=False, indent=2))

        if args.with_symbol_state:
            print("probe: POST", MARKETDATA_PATH, "stateCode for", args.isin)
            row2 = sess.request("POST", MARKETDATA_PATH, symbol_state_body(args.isin))
            parsed2 = parse_status_body("symbol-state", row2.pop("body", b"") or b"")
            out2 = {
                "event": "probe-symbol-state",
                "account_slot": args.account,
                "path": MARKETDATA_PATH,
                "method": "POST",
                "isin": args.isin,
                "send_ns": row2["send_ns"],
                "recv_ns": row2["recv_ns"],
                "status": row2["status"],
                "date": row2["date"],
                "rtt_ms": row2["rtt_ms"],
                **parsed2,
            }
            print(json.dumps(out2, ensure_ascii=False, indent=2))
            out["symbol_state"] = {k: out2[k] for k in ("status", "date", "state_code", "rtt_ms") if k in out2}

        sample = root_dir() / "logs" / "market-status-shadow-sample.json"
        sample.parent.mkdir(parents=True, exist_ok=True)
        sample.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("wrote", sample)
    finally:
        sess.close()
    return 0 if out.get("status") == 200 else 1


def cmd_record(args) -> int:
    refuse_fire_host(args.allow_on_fire_host)
    now = tehran_now()
    if now.timetz().replace(tzinfo=None) >= RECORD_MUST_START_BEFORE and not args.force_late_start:
        print(
            "record: must be started before 08:40 Tehran (now %s). "
            "Pass --force-late-start only if you still have time before the window."
            % now.strftime("%H:%M:%S"),
            file=sys.stderr,
        )
        return 2

    day = today()
    start_ns, end_ns = window_bounds(day)
    now_ns = time.time_ns()
    if now_ns >= end_ns and not args.seconds:
        print("record: today's window 08:44:58–08:45:02 has already passed.")
        return 1

    if args.seconds:
        # short live test: start ~1.5 s from now (still respects max rps)
        start_ns = time.time_ns() + int(1.5 * 1e9)
        end_ns = start_ns + int(args.seconds * 1e9)
        print("record: test window %.1f s starting in ~1.5 s" % args.seconds, flush=True)
    else:
        wait_s = (start_ns - time.time_ns()) / 1e9
        print(
            "record: silent until %s Tehran (%.0f s). Then ≤%d req/s until %s."
            % (WINDOW_FROM.isoformat(), max(0, wait_s), args.rps, WINDOW_TO.isoformat()),
            flush=True,
        )

    if args.rps < 1 or args.rps > MAX_RPS:
        print("record: --rps must be 1..%d" % MAX_RPS, file=sys.stderr)
        return 2

    token = load_token(Path(args.accounts_dir), args.account)
    out_path = Path(args.out) if args.out else root_dir() / "logs" / f"market-status-shadow-{day}.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    spacing_ns = int(1e9 / args.rps)
    sess = BrokerSession(args.base_url, token)
    lines = 0
    try:
        # wait silently
        while True:
            now_ns = time.time_ns()
            if now_ns >= start_ns:
                break
            time.sleep(min(0.25, (start_ns - now_ns) / 1e9))

        k = 0
        use_symbol = args.with_symbol_state
        with open(out_path, "a", encoding="utf-8", buffering=1) as fh:
            meta = {
                "event": "record-start",
                "account_slot": args.account,
                "host": socket.gethostname(),
                "window_from": WINDOW_FROM.isoformat(),
                "window_to": WINDOW_TO.isoformat(),
                "rps": args.rps,
                "paths": [MARKET_STATUS_PATH] + ([MARKETDATA_PATH] if use_symbol else []),
                "isin": args.isin if use_symbol else None,
                "t_ns": time.time_ns(),
            }
            fh.write(json.dumps(meta, ensure_ascii=False) + "\n")
            while True:
                due = start_ns + k * spacing_ns
                now_ns = time.time_ns()
                if due >= end_ns:
                    break
                if due > now_ns:
                    time.sleep((due - now_ns) / 1e9)
                elif now_ns - due > spacing_ns:
                    k = (now_ns - start_ns) // spacing_ns
                k += 1

                if use_symbol and (k % 2 == 0):
                    tag, method, path, body = (
                        "symbol-state", "POST", MARKETDATA_PATH, symbol_state_body(args.isin)
                    )
                else:
                    tag, method, path, body = ("market-status", "GET", MARKET_STATUS_PATH, None)

                row = sess.request(method, path, body)
                raw = row.pop("body", b"") or b""
                parsed = parse_status_body(tag, raw)
                line = {
                    "i": lines,
                    "tag": tag,
                    "method": method,
                    "path": path,
                    "send_ns": row["send_ns"],
                    "recv_ns": row["recv_ns"],
                    "status": row["status"],
                    "date": row["date"],
                    "rtt_ms": row["rtt_ms"],
                    **{kk: vv for kk, vv in parsed.items() if kk != "tag"},
                }
                if tag == "symbol-state":
                    line["isin"] = args.isin
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
                lines += 1

            fh.write(json.dumps({
                "event": "record-end", "lines": lines, "t_ns": time.time_ns(),
            }, ensure_ascii=False) + "\n")
    finally:
        sess.close()

    print("record: wrote %d samples -> %s" % (lines, out_path))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--account", default="A9", help="sensor account slot (A9/A10)")
        p.add_argument("--accounts-dir", default=os.environ.get("FIRE_ACCTS") or "/root/accts")
        p.add_argument("--base-url", default=os.environ.get("SENSOR_BASE_URL") or BASE_DEFAULT)
        p.add_argument("--isin", default=ISIN_DEFAULT)
        p.add_argument("--with-symbol-state", action=argparse.BooleanOptionalAction, default=True,
                       help="also poll GraphQL stateCode for --isin (default on)")
        p.add_argument("--allow-on-fire-host", action="store_true",
                       help="allow running on the fire server (not for the morning record)")

    p = sub.add_parser("probe", help="one off-hours request to inspect the response")
    common(p)
    p.add_argument("--force-hours", action="store_true", help="tests only: skip off-hours gate")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("record", help="silent until 08:44:58, then ≤20 GET/s until 08:45:02")
    common(p)
    p.add_argument("--rps", type=int, default=MAX_RPS, help="requests per second in the window (max 20)")
    p.add_argument("--out", help="jsonl path (default logs/market-status-shadow-YYYY-MM-DD.jsonl)")
    p.add_argument("--seconds", type=float, help="test: record this many seconds starting now")
    p.add_argument("--force-late-start", action="store_true",
                   help="allow starting after 08:40 if the window is still ahead")
    p.set_defaults(func=cmd_record)

    args = ap.parse_args(argv)
    if not re.fullmatch(r"A[1-9][0-9]?", args.account or ""):
        ap.error("--account must look like A9")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

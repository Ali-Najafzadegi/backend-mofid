#!/usr/bin/env python3
"""Loopback HTTP/1.1 stand-in. Never dials a real host.

Modes (env MOCK_MODE):
  fast     answer at once
  split    order: headers at +50 ms, body at +150 ms after the request is fully read
  slowread clamp the TCP window and read the order body slowly
  cycle    successive order posts use MOCK_CYCLE (comma list)

Unset, every default response byte stays the historical single-ISIN document
(money 100000000, IRO1TEST0001, price 1000, maxValidBuyVolume 100000, order id LAB,
order list and order-place []). Extra order-log fields are additive.

Optional env, used by the multi-leg tests:
  MOCK_ECHO=1
    marketdata and symbols/some answer every ISIN in the request.
    A request that is only IRO1TEST0001, with no price or volume override,
    still returns the historical documents above.
  MOCK_BUYING_POWER   buyPowerT0. Unset stays 100000000.
  MOCK_PRICE          default highAllowedPrice for an echoed ISIN (1000).
  MOCK_VOLUME         default maxValidBuyVolume for an echoed ISIN (100000).
  MOCK_PRICES         comma list ISIN=N, overrides MOCK_PRICE per ISIN.
  MOCK_VOLUMES        comma list ISIN=N, overrides MOCK_VOLUME per ISIN.
  MOCK_ACCEPT_AFTER_MS
    Measured from the first order's evaluation time. An order evaluated
    strictly before that many milliseconds gets MOCK_BEFORE (default 11000).
    Later orders use the normal kind. -1 (unset) disables this.
  MOCK_BEFORE         kind used inside the accept-after window.
  MOCK_INTERVAL_MS
    Account-wide interval emulation. After the order body is fully read, the
    connection thread takes one process-wide lock and reads the clock. If a
    previous evaluated order exists and this evaluation time minus that one
    is strictly less than N milliseconds, the answer is 13021. The stored
    timestamp advances for every evaluated order, including 13021, 11000, and
    7002 — not only for accepted orders. The first order is never refused by
    this rule. This is what the offline tests emulate. It is not a measurement
    of the broker.
  MOCK_ISIN_KINDS
    Per-ISIN sequence, `ISIN:kind,kind;ISIN:kind`. The last kind repeats.
    Used only when the interval and accept-after rules did not already choose
    an answer. A 13021 does not consume a step.
  MOCK_UNIQUE_IDS=1   ok answers use id LAB-1, LAB-2, ... instead of LAB.
  MOCK_RANKS=1
    GET /core/api/order lists ok orders (id, symbolIsin, createDateTime copied
    from the POST). GET order-place returns orderPlaces for the Order-Id
    header. MOCK_RANK_MISS=<id> omits that one id and still returns the rest.
    Unset keeps both endpoints as [].
  MOCK_COMBINED_FIRST_ONLY=1
    A marketdata query or symbols/some body that lists more than one ISIN is
    answered with only the first ISIN. A single-ISIN request is unchanged.
  MOCK_COMBINED_400=1
    Those same multi-ISIN requests get HTTP 400. A single-ISIN request is unchanged.
  MOCK_ANSWER_HOLD_MS
    After an order body is fully read, sleep this many milliseconds before the
    response bytes. Unset or 0 sends at once (fast) or with the mode's own delay.
  MOCK_ZERO_VOLUME_AFTER=N
    The first N symbols/some answers keep maxValidBuyVolume. Later answers send 0.
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import time

HOST = "127.0.0.1"
LOG = os.environ.get("MOCK_LOG", "")
MODE = os.environ.get("MOCK_MODE", "fast")
CYCLE = [p for p in os.environ.get("MOCK_CYCLE", "ok").split(",") if p]
DIFF_MS = int(os.environ.get("MOCK_DIFF_MS", "0"))
_lock = threading.Lock()
_posts = 0
_last_eval_ms: int | None = None
_first_eval_ms: int | None = None
_isin_step: dict[str, int] = {}
_unique_n = 0
_oks: list[dict] = []
_ISIN_RE = re.compile(r"IRO[A-Z0-9]{5,}")


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def note(row: dict) -> None:
    if not LOG:
        return
    row["t_ms"] = now_ms()
    with _lock:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _pairs(name: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for part in os.environ.get(name, "").split(","):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = key.strip()
        if key:
            out[key] = int(value.strip())
    return out


def _isin_kinds() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    raw = os.environ.get("MOCK_ISIN_KINDS", "")
    for part in raw.split(";"):
        part = part.strip()
        if not part or ":" not in part:
            continue
        isin, kinds = part.split(":", 1)
        steps = [k for k in kinds.split(",") if k]
        if isin.strip() and steps:
            out[isin.strip()] = steps
    return out


def money():
    return {
        "buyPowerT0": _env_int("MOCK_BUYING_POWER", 100_000_000),
        "buyPowerT1": 0,
        "buyPowerT2": 0,
    }


def market():
    return {
        "data": {
            "marketData": [
                {
                    "symbolIsin": "IRO1TEST0001",
                    "symbolName": "LAB",
                    "highAllowedPrice": 1000,
                    "lowAllowedPrice": 1000,
                }
            ]
        }
    }


def symbols():
    return {
        "symbols": [
            {
                "symbolIsin": "IRO1TEST0001",
                "symbolName": "LAB",
                "maxValidBuyVolume": 100000,
            }
        ]
    }


_symbol_reads = 0


def combined_answer(isins: list[str]) -> tuple[int, list[str]]:
    """Single-ISIN requests are never rewritten. Multi-ISIN only when a switch is set."""
    if len(isins) <= 1:
        return 200, isins
    if os.environ.get("MOCK_COMBINED_400") == "1":
        return 400, []
    if os.environ.get("MOCK_COMBINED_FIRST_ONLY") == "1":
        return 200, isins[:1]
    return 200, isins


def zero_volume_if_late(doc: dict) -> dict:
    global _symbol_reads
    _symbol_reads += 1
    raw = os.environ.get("MOCK_ZERO_VOLUME_AFTER", "")
    if not raw:
        return doc
    try:
        after = int(raw)
    except ValueError:
        return doc
    if _symbol_reads <= after:
        return doc
    symbols = doc.get("symbols")
    if not isinstance(symbols, list):
        return doc
    for row in symbols:
        if isinstance(row, dict):
            row["maxValidBuyVolume"] = 0
    return doc


def requested_isins(body: bytes) -> list[str]:
    try:
        doc = json.loads(body.decode() or "{}")
    except json.JSONDecodeError:
        doc = {}
    if isinstance(doc, dict) and isinstance(doc.get("isins"), list):
        return [str(item) for item in doc["isins"] if str(item)]
    found: list[str] = []
    for match in _ISIN_RE.finditer(body.decode("utf-8", "replace")):
        isin = match.group(0)
        if isin not in found:
            found.append(isin)
    return found


def order_fields(body: bytes) -> tuple[str, str, int | None]:
    try:
        doc = json.loads(body.decode() or "{}")
    except json.JSONDecodeError:
        return "", "", None
    order = doc.get("order") if isinstance(doc, dict) else None
    if not isinstance(order, dict):
        return "", "", None
    qty = order.get("quantity")
    qty_n = qty if isinstance(qty, int) else None
    return str(order.get("symbolIsin") or ""), str(order.get("createDateTime") or ""), qty_n


def echo_market(isins: list[str]) -> dict:
    prices = _pairs("MOCK_PRICES")
    if isins == ["IRO1TEST0001"] and not prices and "MOCK_PRICE" not in os.environ:
        return market()
    default = _env_int("MOCK_PRICE", 1000)
    rows = []
    for isin in isins:
        price = prices.get(isin, default)
        rows.append(
            {
                "symbolIsin": isin,
                "symbolName": "LAB" if isin == "IRO1TEST0001" else isin,
                "highAllowedPrice": price,
                "lowAllowedPrice": price,
            }
        )
    return {"data": {"marketData": rows}}


def echo_symbols(isins: list[str]) -> dict:
    volumes = _pairs("MOCK_VOLUMES")
    if isins == ["IRO1TEST0001"] and not volumes and "MOCK_VOLUME" not in os.environ:
        return symbols()
    default = _env_int("MOCK_VOLUME", 100000)
    rows = []
    for isin in isins:
        rows.append(
            {
                "symbolIsin": isin,
                "symbolName": "LAB" if isin == "IRO1TEST0001" else isin,
                "maxValidBuyVolume": volumes.get(isin, default),
            }
        )
    return {"symbols": rows}


def order_body(kind: str, order_id: str = "LAB") -> tuple[int, bytes]:
    if kind == "ok":
        body = {"isSuccessful": True, "id": order_id}
        return 200, json.dumps(body).encode()
    if kind == "ok-noid":
        return 200, json.dumps({"isSuccessful": True}).encode()
    if kind == "ok-empty":
        return 200, b"{}"
    if kind == "unknown-code":
        return 200, json.dumps(
            {"isSuccessful": False, "omsError": "9999 NotMapped"}
        ).encode()
    if kind == "502":
        return 502, b"bad gateway"
    if kind == "502-json":
        return 502, json.dumps({"isSuccessful": False, "omsError": "502"}).encode()
    if kind == "429":
        return 429, b""
    if kind == "11000":
        return 200, json.dumps(
            {"isSuccessful": False, "omsError": "11000 GroupStateNotAllowError"}
        ).encode()
    if kind == "13021":
        return 200, json.dumps(
            {"isSuccessful": False, "omsError": "13021 OrderIntervalError"}
        ).encode()
    if kind == "7002":
        return 200, json.dumps(
            {"isSuccessful": False, "omsError": {"code": "7002", "message": "MoneyBalance"}}
        ).encode()
    if kind == "8006":
        return 200, json.dumps(
            {"isSuccessful": False, "omsError": "8006 min order"}
        ).encode()
    if kind == "1003":
        return 200, json.dumps({"isSuccessful": False, "omsError": "1003"}).encode()
    if kind == "8702":
        return 200, json.dumps(
            {"isSuccessful": False, "omsError": "8702 market not open"}
        ).encode()
    if kind == "partial":
        # caller sends this in two writes
        return 200, json.dumps({"isSuccessful": False, "omsError": "9999 cut"}).encode()
    return 200, json.dumps({"isSuccessful": False, "omsError": kind}).encode()


def next_kind() -> str:
    global _posts
    with _lock:
        i = _posts
        _posts += 1
    if MODE == "cycle" and CYCLE:
        return CYCLE[min(i, len(CYCLE) - 1)]
    return os.environ.get("MOCK_ORDER", "ok")


def decide_kind(isin: str) -> tuple[str, int]:
    """Pick the answer and return (kind, evaluation_ms). See the module docstring."""
    global _posts, _last_eval_ms, _first_eval_ms
    scripts = _isin_kinds()
    with _lock:
        evaluated = now_ms()
        if _first_eval_ms is None:
            _first_eval_ms = evaluated
        interval = _env_int("MOCK_INTERVAL_MS", 0)
        if interval > 0:
            if _last_eval_ms is not None and evaluated - _last_eval_ms < interval:
                _last_eval_ms = evaluated
                return "13021", evaluated
            _last_eval_ms = evaluated
        accept_after = _env_int("MOCK_ACCEPT_AFTER_MS", -1)
        if accept_after >= 0 and evaluated - _first_eval_ms < accept_after:
            return os.environ.get("MOCK_BEFORE", "11000"), evaluated
        steps = scripts.get(isin)
        if steps:
            i = _isin_step.get(isin, 0)
            _isin_step[isin] = i + 1
            return steps[min(i, len(steps) - 1)], evaluated
        i = _posts
        _posts += 1
        if MODE == "cycle" and CYCLE:
            return CYCLE[min(i, len(CYCLE) - 1)], evaluated
        return os.environ.get("MOCK_ORDER", "ok"), evaluated


def take_order_id(kind: str, isin: str, cdt: str) -> str:
    global _unique_n
    if kind != "ok":
        return ""
    with _lock:
        if os.environ.get("MOCK_UNIQUE_IDS") == "1":
            _unique_n += 1
            order_id = f"LAB-{_unique_n}"
        else:
            order_id = "LAB"
        if os.environ.get("MOCK_RANKS") == "1":
            _oks.append({"id": order_id, "isin": isin, "cdt": cdt})
        return order_id


def order_list_payload() -> bytes:
    if os.environ.get("MOCK_RANKS") != "1":
        return b"[]"
    with _lock:
        rows = [
            {"id": row["id"], "symbolIsin": row["isin"], "createDateTime": row["cdt"]}
            for row in _oks
        ]
    return json.dumps(rows).encode()


def order_place_payload(hdrs: dict) -> bytes:
    if os.environ.get("MOCK_RANKS") != "1":
        return b"[]"
    raw = hdrs.get("order-id", "")
    ids = [part.strip() for part in raw.split(",") if part.strip()]
    miss = os.environ.get("MOCK_RANK_MISS", "")
    places = []
    for i, order_id in enumerate(ids):
        if order_id == miss:
            continue
        places.append(
            {"orderId": order_id, "orderPlace": i + 1, "volumeAhead": (i + 1) * 100}
        )
    return json.dumps({"orderPlaces": places}).encode()


def read_headers(conn: socket.socket) -> tuple[str, dict, bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
        if len(buf) > 1_000_000:
            raise ConnectionError("headers too large")
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("iso-8859-1", "replace").split("\r\n")
    req = lines[0]
    hdrs = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    return req, hdrs, rest


def read_body(conn: socket.socket, hdrs: dict, rest: bytes, slow: bool) -> tuple[bytes, int]:
    n = int(hdrs.get("content-length", "0") or 0)
    t_first = now_ms()
    buf = bytearray(rest)
    if slow:
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_WINDOW_CLAMP, 1)
        except OSError as e:
            note({"ev": "clamp_fail", "err": str(e)})
        conn.settimeout(8)
        while len(buf) < n:
            try:
                chunk = conn.recv(1)
            except socket.timeout:
                break
            if not chunk:
                break
            buf += chunk
            time.sleep(0.002)
    else:
        while len(buf) < n:
            chunk = conn.recv(min(4096, n - len(buf)))
            if not chunk:
                break
            buf += chunk
    return bytes(buf[:n]), t_first


def send_resp(conn: socket.socket, status: int, body: bytes, split: bool, hold: bool = False) -> dict:
    reason = {
        200: "OK",
        400: "Bad Request",
        429: "Too Many Requests",
        502: "Bad Gateway",
    }.get(status, "X")
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: keep-alive\r\n"
        "Content-Type: application/json\r\n"
        "\r\n"
    ).encode()
    marks = {}
    if hold:
        head = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Length: 80\r\n"
            "Connection: keep-alive\r\n"
            "\r\n"
        ).encode()
        conn.sendall(head + b'{"isSuccessful":')
        marks["t_headers_ms"] = now_ms()
        marks["t_partial_ms"] = marks["t_headers_ms"]
        time.sleep(5)
        return
    if split:
        time.sleep(0.050)
        conn.sendall(head)
        marks["t_headers_ms"] = now_ms()
        time.sleep(0.100)
        # half body, then the rest, so a reader that stops at headers is early
        cut = max(1, len(body) // 2) if body else 0
        if cut:
            conn.sendall(body[:cut])
            marks["t_body_half_ms"] = now_ms()
            time.sleep(0.000)
            conn.sendall(body[cut:])
        marks["t_body_ms"] = now_ms()
    else:
        conn.sendall(head + body)
        marks["t_headers_ms"] = now_ms()
        marks["t_body_ms"] = marks["t_headers_ms"]
    return marks


def handle(conn: socket.socket, peer_port: int = 0) -> None:
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        while True:
            try:
                req, hdrs, rest = read_headers(conn)
            except ConnectionError:
                return
            parts = req.split(" ")
            method, path = parts[0], parts[1] if len(parts) > 1 else "/"
            path_only = path.split("?", 1)[0]
            slow = MODE == "slowread" and method == "POST" and path_only.endswith("/order")
            body, t_first = read_body(conn, hdrs, rest, slow)
            t_req = now_ms()
            status, payload = 200, b"{}"
            split = False
            kind = ""
            if path_only == "/health":
                payload = b"{}"
            elif path_only == "/easy/api/money":
                payload = json.dumps(money()).encode()
            elif path_only == "/symbols/api/marketdata":
                code, isins = combined_answer(requested_isins(body))
                if code != 200:
                    status, payload = 400, b'{"error":"multi-isin"}'
                else:
                    doc = echo_market(isins) if os.environ.get("MOCK_ECHO") == "1" else market()
                    payload = json.dumps(doc).encode()
            elif path_only == "/symbols/api/symbols/some":
                code, isins = combined_answer(requested_isins(body))
                if code != 200:
                    status, payload = 400, b'{"error":"multi-isin"}'
                else:
                    doc = echo_symbols(isins) if os.environ.get("MOCK_ECHO") == "1" else symbols()
                    doc = zero_volume_if_late(doc)
                    payload = json.dumps(doc).encode()
            elif path_only.startswith("/easy/api/account/server-time/"):
                client = path_only.rsplit("/", 1)[-1]
                try:
                    client_ms = int(client)
                except ValueError:
                    client_ms = now_ms()
                server_ms = client_ms + DIFF_MS
                payload = json.dumps(
                    {"serverTimestamp": server_ms, "diff": DIFF_MS}
                ).encode()
            elif path_only == "/core/api/v2/order" and method == "POST":
                isin, cdt, qty = order_fields(body)
                kind, evaluated = decide_kind(isin)
                order_id = take_order_id(kind, isin, cdt)
                status, payload = order_body(kind, order_id or "LAB")
                split = MODE == "split"
                note(
                    {
                        "ev": "order_in",
                        "kind": kind,
                        "symbolIsin": isin,
                        "quantity": qty,
                        "order_id": order_id,
                        "conn": peer_port,
                        "t_eval_ms": evaluated,
                        "t_first_byte_ms": t_first,
                        "t_req_done_ms": t_req,
                        "req_len": len(body),
                    }
                )
            elif path_only == "/core/api/order":
                payload = order_list_payload()
            elif path_only.startswith("/ms/api/MarketSheet/order-place"):
                payload = order_place_payload(hdrs)
            hold_ms = 0
            if kind:
                try:
                    hold_ms = int(os.environ.get("MOCK_ANSWER_HOLD_MS", "0") or "0")
                except ValueError:
                    hold_ms = 0
                if hold_ms > 0:
                    time.sleep(hold_ms / 1000.0)
            marks = send_resp(conn, status, payload, split, hold=(MODE == "half" and bool(kind)))
            if kind:
                note({"ev": "order_out", "kind": kind, "status": status, **marks})
    finally:
        conn.close()


def main() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, 0))
    srv.listen(64)
    port = srv.getsockname()[1]
    print(f"PORT {port}", flush=True)
    while True:
        conn, addr = srv.accept()
        peer_port = addr[1] if isinstance(addr, tuple) and len(addr) > 1 else 0
        threading.Thread(target=handle, args=(conn, peer_port), daemon=True).start()


if __name__ == "__main__":
    main()

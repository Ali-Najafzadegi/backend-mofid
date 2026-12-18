#!/usr/bin/env python3
"""Loopback HTTP/1.1 stand-in with a growing queue wait. Never dials out.

Bind is hard-coded to 127.0.0.1. Speaks the same paths and JSON shapes as
docs/engine-book/experiments/mock_oms.py (health, money, marketdata,
symbols/some, server-time, POST /core/api/v2/order, order list, order-place).

MOCK_MODE
  queue   delay each order by W(s) + ~19 ms jitter + ~9 ms reply lag
  die     read the order, log it, close the socket with no response

W(s) is linear in send-versus-gate milliseconds: W(far_at) = W_FAR and
W(0) = W_GATE. The stamp (createDateTime) is evaluation time + the jittered
wait. The extra reply lag is sleep only; it is not part of the stamp.
An order whose stamp is strictly before the gate is 11000. Later orders are ok.
"""
from __future__ import annotations

import json
import os
import random
import socket
import threading
import time
from datetime import datetime, timedelta, timezone

HOST = "127.0.0.1"
TEHRAN = timezone(timedelta(hours=3, minutes=30))
LOG = os.environ.get("MOCK_LOG", "")
MODE = os.environ.get("MOCK_MODE", "queue")
_lock = threading.Lock()
_unique = 0
_rng = random.Random(int(os.environ.get("MOCK_SEED", "11")))


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


GATE_MS = _env_int("MOCK_GATE_MS", 0)
W_FAR = _env_float("MOCK_W_FAR", 150.0)
W_GATE = _env_float("MOCK_W_GATE", 800.0)
FAR_AT = _env_float("MOCK_FAR_AT", -900.0)
REPLY_LAG_MS = _env_float("MOCK_REPLY_LAG_MS", 9.0)
JITTER_SIGMA = _env_float("MOCK_JITTER_MS", 19.0)
ACCEPT_REL = _env_float("MOCK_ACCEPT_REL", 0.0)


def slope() -> float:
    span = 0.0 - FAR_AT
    if span == 0.0:
        return 0.0
    return (W_GATE - W_FAR) / span


def w_config(sent_gate_ms: float) -> float:
    return W_FAR + slope() * (sent_gate_ms - FAR_AT)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def note(row: dict) -> None:
    if not LOG:
        return
    row["t_ms"] = now_ms()
    line = json.dumps(row, ensure_ascii=False)
    with _lock:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def fmt_cdt(ms: int) -> str:
    sec = ms // 1000
    frac = f"{ms % 1000:03d}0000"
    dt = datetime.fromtimestamp(sec, TEHRAN)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + frac + "+03:30"


def money() -> dict:
    return {"buyPowerT0": 100_000_000, "buyPowerT1": 0, "buyPowerT2": 0}


def market_for(isins: list[str]) -> dict:
    rows = []
    for isin in isins or ["IRO1TEST0001"]:
        rows.append(
            {
                "symbolIsin": isin,
                "symbolName": "LAB",
                "highAllowedPrice": 1000,
                "lowAllowedPrice": 1000,
            }
        )
    return {"data": {"marketData": rows}}


def symbols_for(isins: list[str]) -> dict:
    rows = []
    for isin in isins or ["IRO1TEST0001"]:
        rows.append(
            {
                "symbolIsin": isin,
                "symbolName": "LAB",
                "maxValidBuyVolume": 100000,
            }
        )
    return {"symbols": rows}


def requested_isins(body: bytes) -> list[str]:
    found: list[str] = []
    try:
        doc = json.loads(body.decode() or "{}")
    except json.JSONDecodeError:
        doc = None
    if isinstance(doc, dict) and isinstance(doc.get("isins"), list):
        for item in doc["isins"]:
            text = str(item)
            if text and text not in found:
                found.append(text)
    text = body.decode("utf-8", "replace")
    token = ""
    for ch in text:
        if ch.isalnum():
            token += ch
            continue
        if token.startswith("IRO") and len(token) >= 8 and token not in found:
            found.append(token)
        token = ""
    if token.startswith("IRO") and len(token) >= 8 and token not in found:
        found.append(token)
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


def order_payload(kind: str, order_id: str, cdt: str) -> tuple[int, bytes]:
    if kind == "ok":
        body = {"isSuccessful": True, "id": order_id, "createDateTime": cdt}
        return 200, json.dumps(body).encode()
    if kind == "11000":
        body = {
            "isSuccessful": False,
            "omsError": "11000 GroupStateNotAllowError",
            "createDateTime": cdt,
        }
        return 200, json.dumps(body).encode()
    if kind == "13021":
        body = {
            "isSuccessful": False,
            "omsError": "13021 OrderIntervalError",
            "createDateTime": cdt,
        }
        return 200, json.dumps(body).encode()
    if kind == "7002":
        body = {
            "isSuccessful": False,
            "omsError": {"code": "7002", "message": "MoneyBalance"},
            "createDateTime": cdt,
        }
        return 200, json.dumps(body).encode()
    if kind == "429":
        return 429, b""
    return 200, json.dumps({"isSuccessful": False, "omsError": kind, "createDateTime": cdt}).encode()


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
            key, value = line.split(":", 1)
            hdrs[key.strip().lower()] = value.strip()
    return req, hdrs, rest


def read_body(conn: socket.socket, hdrs: dict, rest: bytes) -> bytes:
    n = int(hdrs.get("content-length", "0") or 0)
    buf = bytearray(rest)
    while len(buf) < n:
        chunk = conn.recv(min(4096, n - len(buf)))
        if not chunk:
            break
        buf += chunk
    return bytes(buf[:n])


def send_resp(conn: socket.socket, status: int, body: bytes) -> None:
    reason = {200: "OK", 400: "Bad Request", 429: "Too Many Requests"}.get(status, "X")
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: keep-alive\r\n"
        "Content-Type: application/json\r\n"
        "\r\n"
    ).encode()
    conn.sendall(head + body)


def next_id() -> str:
    global _unique
    with _lock:
        _unique += 1
        return f"LAB-{_unique}"


def decide_queue(evaluated: int) -> dict:
    sent_gate = float(evaluated - GATE_MS) if GATE_MS else 0.0
    base = w_config(sent_gate)
    with _lock:
        jitter = _rng.gauss(0.0, JITTER_SIGMA) if JITTER_SIGMA else 0.0
    wait = base + jitter
    if wait < 20.0:
        wait = 20.0
    if wait > 2500.0:
        wait = 2500.0
    stamp = evaluated + int(round(wait))
    accept_at = GATE_MS + int(round(ACCEPT_REL))
    kind = "ok" if stamp >= accept_at else "11000"
    return {
        "kind": kind,
        "sent_gate_ms": round(sent_gate, 3),
        "w_config": round(base, 3),
        "w_used": round(wait, 3),
        "jitter": round(jitter, 3),
        "stamp_ms": stamp,
        "reply_lag_ms": REPLY_LAG_MS,
    }


def handle(conn: socket.socket, peer_port: int) -> None:
    try:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.settimeout(20)
        while True:
            try:
                req, hdrs, rest = read_headers(conn)
            except (ConnectionError, socket.timeout, OSError):
                return
            parts = req.split(" ")
            method = parts[0] if parts else ""
            path = parts[1] if len(parts) > 1 else "/"
            path_only = path.split("?", 1)[0]
            try:
                body = read_body(conn, hdrs, rest)
            except (socket.timeout, OSError):
                return
            status, payload = 200, b"{}"
            if path_only == "/health":
                payload = b"{}"
            elif path_only == "/easy/api/money":
                payload = json.dumps(money()).encode()
            elif path_only == "/symbols/api/marketdata":
                payload = json.dumps(market_for(requested_isins(body))).encode()
            elif path_only == "/symbols/api/symbols/some":
                payload = json.dumps(symbols_for(requested_isins(body))).encode()
            elif path_only.startswith("/easy/api/account/server-time/"):
                client = path_only.rsplit("/", 1)[-1]
                try:
                    client_ms = int(client)
                except ValueError:
                    client_ms = now_ms()
                payload = json.dumps({"serverTimestamp": client_ms, "diff": 0}).encode()
            elif path_only == "/core/api/order":
                payload = b"[]"
            elif path_only.startswith("/ms/api/MarketSheet/order-place"):
                payload = b"[]"
            elif path_only == "/core/api/v2/order" and method == "POST":
                isin, client_cdt, qty = order_fields(body)
                evaluated = now_ms()
                if MODE == "die":
                    note(
                        {
                            "ev": "order_in",
                            "kind": "closed",
                            "symbolIsin": isin,
                            "quantity": qty,
                            "client_cdt": client_cdt,
                            "conn": peer_port,
                            "t_eval_ms": evaluated,
                            "req_len": len(body),
                        }
                    )
                    try:
                        conn.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                decision = decide_queue(evaluated)
                order_id = next_id() if decision["kind"] == "ok" else ""
                cdt = fmt_cdt(int(decision["stamp_ms"]))
                status, payload = order_payload(decision["kind"], order_id or "LAB", cdt)
                note(
                    {
                        "ev": "order_in",
                        "kind": decision["kind"],
                        "symbolIsin": isin,
                        "quantity": qty,
                        "order_id": order_id,
                        "client_cdt": client_cdt,
                        "conn": peer_port,
                        "t_eval_ms": evaluated,
                        "req_len": len(body),
                        "sent_gate_ms": decision["sent_gate_ms"],
                        "w_config": decision["w_config"],
                        "w_used": decision["w_used"],
                        "jitter": decision["jitter"],
                        "stamp_ms": decision["stamp_ms"],
                        "createDateTime": cdt,
                        "reply_lag_ms": decision["reply_lag_ms"],
                    }
                )
                delay_ms = float(decision["w_used"]) + float(decision["reply_lag_ms"])
                time.sleep(delay_ms / 1000.0)
                try:
                    send_resp(conn, status, payload)
                except OSError:
                    return
                note(
                    {
                        "ev": "order_out",
                        "kind": decision["kind"],
                        "symbolIsin": isin,
                        "status": status,
                        "t_body_ms": now_ms(),
                    }
                )
                continue
            else:
                note({"ev": "other", "method": method, "path": path_only, "conn": peer_port})
            try:
                send_resp(conn, status, payload)
            except OSError:
                return
    finally:
        try:
            conn.close()
        except OSError:
            pass


def true_release() -> float:
    """Send s* such that s + W(s) = ACCEPT_REL. W(s) = W_FAR + k*(s - FAR_AT)."""
    k = slope()
    return (ACCEPT_REL - W_FAR + k * FAR_AT) / (1.0 + k)


def main() -> None:
    if HOST != "127.0.0.1":
        raise SystemExit("refusing non-loopback bind")
    if MODE not in ("queue", "die"):
        raise SystemExit(f"queue_mock modes are queue|die, got {MODE}")
    k = slope()
    true_s = true_release()
    note(
        {
            "ev": "config",
            "mode": MODE,
            "gate_ms": GATE_MS,
            "w_far": W_FAR,
            "w_gate": W_GATE,
            "far_at": FAR_AT,
            "k": round(k, 6),
            "reply_lag_ms": REPLY_LAG_MS,
            "jitter_sigma": JITTER_SIGMA,
            "accept_rel": ACCEPT_REL,
            "true_s_star": round(true_s, 6),
        }
    )
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, 0))
    srv.listen(128)
    port = srv.getsockname()[1]
    print(f"PORT {port}", flush=True)
    while True:
        conn, addr = srv.accept()
        peer = addr[0] if isinstance(addr, tuple) else ""
        if peer not in ("127.0.0.1", "::1"):
            conn.close()
            continue
        peer_port = addr[1] if isinstance(addr, tuple) and len(addr) > 1 else 0
        threading.Thread(target=handle, args=(conn, peer_port), daemon=True).start()


if __name__ == "__main__":
    main()

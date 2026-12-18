#!/usr/bin/env python3
"""Loopback draft/order stand-in. Binds 127.0.0.1 only. Never dials out.

Prints ``PORT <n>`` on stdout. Drafts are isolated by Authorization.
MOCK_CYCLE is a comma list applied to successive POST /core/api/v2/order
calls (default ``ok``). ``ok,13021`` makes the second v2/order fail and
leaves that draft in place — this process does not delete it.

Success v2 body: {"isSuccessful": true, "id": "OMS<n>"}
Rank: GET /core/api/order?orderId= → {"rank": 1, "volumeAhead": 0}
batchCreate returns the JSON list of draft ids it accepted and, when
removeDraftAfterCreate is true, removes those drafts.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import uuid
from urllib.parse import parse_qs, urlsplit

HOST = "127.0.0.1"

_lock = threading.Lock()
_drafts: dict[str, dict[str, dict]] = {}
_orders: dict[str, dict] = {}
_v2_posts = 0
_batch_posts = 0
_order_posts = 0
_delete_posts = 0
_oms_n = 0
_draft_n = 0
_v2_orders: list = []
_batch_bodies: list = []
_CYCLE = [p.strip() for p in os.environ.get("MOCK_CYCLE", "ok").split(",") if p.strip()] or ["ok"]


class Buf:
    def __init__(self, conn: socket.socket):
        self.conn = conn
        self.buf = b""

    def _pull(self, n: int) -> None:
        while len(self.buf) < n:
            chunk = self.conn.recv(max(1, min(4096, n - len(self.buf))))
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk

    def read_headers(self) -> tuple[str, dict[str, str]]:
        while b"\r\n\r\n" not in self.buf:
            chunk = self.conn.recv(4096)
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk
            if len(self.buf) > 1_000_000:
                raise ConnectionError("headers too large")
        raw, self.buf = self.buf.split(b"\r\n\r\n", 1)
        lines = raw.decode("iso-8859-1", "replace").split("\r\n")
        hdrs: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        return lines[0], hdrs

    def read_n(self, n: int) -> bytes:
        if n <= 0:
            return b""
        self._pull(n)
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


def _send(conn: socket.socket, status: int, payload: bytes) -> None:
    reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found"}.get(
        status, "Error"
    )
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Content-Type: application/json\r\n"
        "Connection: keep-alive\r\n"
        "\r\n"
    ).encode("ascii")
    conn.sendall(head + payload)


def _json(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _auth(hdrs: dict[str, str]) -> str:
    return hdrs.get("authorization", "")


def _parse_body(raw: bytes) -> object | None:
    if not raw:
        return None
    return json.loads(raw.decode("utf-8"))


def _health() -> dict:
    with _lock:
        return {
            "ok": True,
            "order_posts": _order_posts,
            "batch_posts": _batch_posts,
            "v2_posts": _v2_posts,
            "v2_orders": list(_v2_orders),
            "batch_bodies": list(_batch_bodies),
            "delete_posts": _delete_posts,
        }


def _list(token: str) -> list:
    with _lock:
        rows = list(_drafts.get(token, {}).values())
    return rows


def _create(token: str, body: object) -> tuple[int, dict]:
    global _draft_n
    if not isinstance(body, dict) or not isinstance(body.get("draft"), dict):
        return 400, {"error": "draft object required"}
    draft = dict(body["draft"])
    with _lock:
        _draft_n += 1
        did = f"D{_draft_n:08d}{uuid.uuid4().hex}"
        stored = {
            "id": did,
            "symbolIsin": draft.get("symbolIsin"),
            "symbolName": draft.get("symbolName"),
            "price": draft.get("price"),
            "quantity": draft.get("quantity"),
            "side": draft.get("side"),
            "validityType": draft.get("validityType"),
            "orderModelType": draft.get("orderModelType"),
        }
        _drafts.setdefault(token, {})[did] = stored
    return 200, {"id": did}


def _delete_one(token: str, draft_id: str) -> tuple[int, dict]:
    global _delete_posts
    with _lock:
        _delete_posts += 1
        box = _drafts.get(token, {})
        if draft_id not in box:
            return 404, {"error": "not found"}
        box.pop(draft_id, None)
    return 200, {"id": draft_id}


def _delete_batch(token: str, body: object) -> tuple[int, dict]:
    global _delete_posts
    if not isinstance(body, dict) or not isinstance(body.get("draftIds"), list):
        return 400, {"error": "draftIds required"}
    with _lock:
        _delete_posts += 1
    removed: list[str] = []
    with _lock:
        box = _drafts.get(token, {})
        for did in body["draftIds"]:
            if isinstance(did, str) and did in box:
                box.pop(did, None)
                removed.append(did)
    return 200, {"draftIds": removed}


def _batch_create(token: str, body: object) -> tuple[int, object]:
    global _batch_posts, _order_posts
    if not isinstance(body, dict):
        return 400, {"error": "object required"}
    ids = body.get("draftIds")
    if not isinstance(ids, list) or any(not isinstance(x, str) for x in ids):
        return 400, {"error": "draftIds required"}
    remove = body.get("removeDraftAfterCreate") is True
    accepted: list[str] = []
    with _lock:
        _batch_posts += 1
        _order_posts += 1
        _batch_bodies.append(dict(body))
        box = _drafts.get(token, {})
        for did in ids:
            if did in box:
                accepted.append(did)
                if remove:
                    box.pop(did, None)
    return 200, accepted


def _v2(token: str, body: object) -> tuple[int, dict]:
    global _v2_posts, _order_posts, _oms_n
    with _lock:
        kind = _CYCLE[min(_v2_posts, len(_CYCLE) - 1)]
        _v2_posts += 1
        _order_posts += 1
        _v2_orders.append(body)
        if kind == "13021":
            return 200, {
                "isSuccessful": False,
                "omsError": "13021 OrderIntervalError",
            }
        if kind != "ok":
            return 200, {"isSuccessful": False, "omsError": kind}
        _oms_n += 1
        oid = f"OMS{_oms_n:08d}"
        _orders[oid] = {"rank": 1, "volumeAhead": 0, "token": token}
        return 200, {"isSuccessful": True, "id": oid}


def _rank(order_id: str, token: str) -> tuple[int, dict]:
    with _lock:
        row = _orders.get(order_id)
        if not row or row.get("token") != token:
            return 404, {"error": "not found"}
        return 200, {"rank": row["rank"], "volumeAhead": row["volumeAhead"]}


def handle_request(method: str, target: str, hdrs: dict[str, str], raw: bytes) -> tuple[int, bytes]:
    split = urlsplit(target)
    path = split.path
    try:
        body = _parse_body(raw)
    except json.JSONDecodeError:
        return 400, _json({"error": "bad json"})
    if path == "/health" and method == "GET":
        return 200, _json(_health())
    token = _auth(hdrs)
    if not token:
        return 401, _json({"error": "unauthorized"})
    if path == "/easy/api/draft" and method == "GET":
        return 200, _json(_list(token))
    if path == "/easy/api/draft" and method == "POST":
        status, obj = _create(token, body)
        return status, _json(obj)
    if path == "/easy/api/draft/batch" and method == "DELETE":
        status, obj = _delete_batch(token, body)
        return status, _json(obj)
    if path.startswith("/easy/api/draft/") and method == "DELETE":
        draft_id = path[len("/easy/api/draft/") :]
        status, obj = _delete_one(token, draft_id)
        return status, _json(obj)
    if path == "/core/api/order/batchCreate" and method == "POST":
        status, obj = _batch_create(token, body)
        return status, _json(obj)
    if path == "/core/api/v2/order" and method == "POST":
        status, obj = _v2(token, body)
        return status, _json(obj)
    if path == "/core/api/order" and method == "GET":
        qs = parse_qs(split.query)
        oid = (qs.get("orderId") or [""])[0]
        status, obj = _rank(oid, token)
        return status, _json(obj)
    return 404, _json({"error": "not found", "path": path})


def serve_conn(conn: socket.socket) -> None:
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    conn.settimeout(30)
    buf = Buf(conn)
    try:
        while True:
            try:
                req, hdrs = buf.read_headers()
            except ConnectionError:
                return
            parts = req.split(" ")
            method = parts[0] if parts else ""
            target = parts[1] if len(parts) > 1 else "/"
            n = int(hdrs.get("content-length", "0") or 0)
            raw = buf.read_n(n)
            try:
                status, payload = handle_request(method, target, hdrs, raw)
            except Exception:
                status, payload = 500, _json({"error": "mock failure"})
            _send(conn, status, payload)
    except (ConnectionError, socket.timeout, OSError):
        return
    finally:
        try:
            conn.close()
        except OSError:
            pass


def main() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, 0))
    bound = srv.getsockname()
    if bound[0] != HOST:
        raise SystemExit("refusing non-loopback bind")
    srv.listen(64)
    print(f"PORT {bound[1]}", flush=True)
    while True:
        conn, _addr = srv.accept()
        threading.Thread(target=serve_conn, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()

"""Wire tests for DraftClient. Fake connection only; no broker and no token output."""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import Session
from draft_client import DraftClient

BODY = b'{ "z" : 1, "a" : 2 }'
BODY_2 = b'{ "q" : 9 }'
ORDER_PATH = "/core/api/v2/order"
RESP = b'{"held":true}'


class _FakeResp:
    def __init__(self, owner: "FakeConn", status: int, body: bytes):
        self._owner = owner
        self.status = status
        self._body = body

    def read(self) -> bytes:
        self._owner.reads += 1
        return self._body


class FakeConn:
    """Records write order. Blocks in getresponse until release is set."""

    def __init__(self, *, hold: bool = True, status: int = 200, resp_body: bytes = RESP):
        self.hold = hold
        self.status = status
        self.resp_body = resp_body
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self.sock = None
        self.writes: list[bytes] = []
        self.methods: list[str] = []
        self.paths: list[str] = []
        self.bodies: list[bytes | None] = []
        self.events: list[tuple] = []
        self.reads = 0
        self.closed = False
        self.read_entered = threading.Event()
        self.write_mono: float | None = None

    def connect(self) -> None:
        self.events.append(("connect",))
        self.sock = object()

    def request(self, method, path, body=None, headers=None, **_kwargs) -> None:
        self.write_mono = time.perf_counter()
        self.methods.append(method)
        self.paths.append(path)
        self.bodies.append(body)
        if body is not None:
            self.writes.append(body)
            self.events.append(("write", body))
        else:
            self.events.append(("write", None))

    def getresponse(self) -> _FakeResp:
        self.events.append(("read-start",))
        self.read_entered.set()
        self.release.wait()
        self.events.append(("read-done",))
        return _FakeResp(self, self.status, self.resp_body)

    def close(self) -> None:
        self.closed = True
        self.sock = None


def make_client(conn: FakeConn) -> DraftClient:
    session = Session(access_token="x")
    return DraftClient(
        session,
        host="http://127.0.0.1:9",
        timeout=1.0,
        connection_factory=lambda *_args: conn,
    )


class WireTests(unittest.TestCase):
    def test_submit_bytes_returns_before_response_and_body_unchanged(self) -> None:
        fake = FakeConn()
        client = make_client(fake)
        box: dict = {}
        errors: list[BaseException] = []

        def call() -> None:
            try:
                box["h"] = client.submit_bytes(ORDER_PATH, BODY)
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=call, daemon=True)
        worker.start()
        worker.join(2)
        self.assertFalse(worker.is_alive(), "submit_bytes waited for the response")
        self.assertEqual(errors, [])
        handle = box["h"]
        self.assertTrue(fake.read_entered.wait(2))
        try:
            self.assertFalse(fake.release.is_set())
            self.assertIsNone(handle.result)
            self.assertIsNone(handle.error)
            self.assertTrue(handle.thread.daemon)
            self.assertTrue(handle.thread.is_alive())
            self.assertIsInstance(handle.sent_mono, float)
            self.assertIsNotNone(fake.write_mono)
            self.assertLessEqual(handle.sent_mono, fake.write_mono)
            self.assertEqual(fake.writes, [BODY])
            self.assertEqual(b"".join(fake.writes), BODY)
            self.assertEqual(fake.methods, ["POST"])
            self.assertEqual(fake.paths, [ORDER_PATH])
            self.assertIs(client._conn, fake)
            self.assertFalse(fake.closed)
        finally:
            fake.release.set()
        handle.thread.join(2)
        self.assertFalse(handle.thread.is_alive())
        self.assertIsNone(handle.error)
        self.assertIsNotNone(handle.result)
        self.assertEqual(handle.result.status, 200)
        self.assertEqual(handle.result.body, RESP)
        self.assertEqual(handle.join(1).body, RESP)

    def test_second_submit_does_not_interleave(self) -> None:
        fake = FakeConn()
        client = make_client(fake)
        first_box: dict = {}

        def first_call() -> None:
            first_box["h"] = client.submit_bytes(ORDER_PATH, BODY)

        opener = threading.Thread(target=first_call, daemon=True)
        opener.start()
        opener.join(2)
        self.assertFalse(opener.is_alive(), "submit_bytes waited for the response")
        first = first_box["h"]
        self.assertTrue(fake.read_entered.wait(2))
        box: dict = {}

        def second() -> None:
            box["h"] = client.submit_bytes(ORDER_PATH, BODY_2)

        worker = threading.Thread(target=second, daemon=True)
        worker.start()
        deadline = time.perf_counter() + 2
        try:
            while time.perf_counter() < deadline and len(client._flight._waiters) < 1 and worker.is_alive():
                time.sleep(0.001)
            self.assertGreaterEqual(len(client._flight._waiters), 1)
            self.assertEqual(fake.writes, [BODY])
            self.assertNotIn(BODY_2, fake.writes)
            self.assertIsNone(first.result)
        finally:
            fake.release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(fake.writes, [BODY, BODY_2])
        first.thread.join(2)
        box["h"].thread.join(2)
        self.assertEqual(
            [event[0] for event in fake.events],
            ["connect", "write", "read-start", "read-done", "write", "read-start", "read-done"],
        )
        self.assertEqual(fake.events[1][1], BODY)
        self.assertEqual(fake.events[4][1], BODY_2)
        self.assertIsNone(first.error)
        self.assertIsNone(box["h"].error)

    def test_request_get_still_round_trips(self) -> None:
        fake = FakeConn(hold=False, status=200, resp_body=b"[]")
        client = make_client(fake)
        result = client.request("GET", "/easy/api/draft")
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body, b"[]")
        self.assertEqual(result.json(), [])
        self.assertEqual(fake.methods, ["GET"])
        self.assertEqual(fake.paths, ["/easy/api/draft"])
        self.assertNotIn("POST", fake.methods)

    def test_warmup_health_reads_and_does_not_post(self) -> None:
        fake = FakeConn(hold=False, status=200, resp_body=b'{"ok":true}')
        client = make_client(fake)
        result = client.warmup_health()
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body, b'{"ok":true}')
        self.assertEqual(fake.methods, ["GET"])
        self.assertEqual(fake.paths, ["/health"])
        self.assertEqual(fake.bodies, [None])
        self.assertEqual(fake.writes, [])
        self.assertEqual(fake.reads, 1)
        self.assertIn(("connect",), fake.events)
        self.assertNotIn("POST", fake.methods)
        self.assertFalse(fake.closed)
        self.assertIs(client._conn, fake)
        self.assertIsNotNone(fake.sock)


if __name__ == "__main__":
    unittest.main()

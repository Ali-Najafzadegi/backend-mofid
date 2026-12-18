"""Draft and order HTTP. One connection per account. Never logs bearers.

Python's HTTP stack cannot speak the engine's HTTP/2, so the closest structure is one warm HTTP/1.1 connection that writes a prebuilt body and returns after the flush without waiting for that response.
"""

from __future__ import annotations

import json
import ssl
import threading
import time
import urllib.error
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPSConnection
from typing import Any, Callable
from urllib.parse import urlparse

from auth import Session
from redact import mask_id, prefix_id, scrub_obj, scrub_text

DRAFT_PATH = "/easy/api/draft"
DRAFT_BATCH_PATH = "/easy/api/draft/batch"
HEALTH_PATH = "/health"
DEFAULT_HOST = "https://api-mts.orbis.easytrader.ir"

ConnectionFactory = Callable[[str, int, float], Any]


@dataclass
class HttpResult:
    status: int
    body: bytes
    elapsed_ms: float
    url: str
    token: str | None = field(default=None, repr=False)

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        text = self.text()
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            snippet = scrub_text(text[:200], self.token)
            raise ValueError(f"non-JSON response (status={self.status}): {snippet}") from e


@dataclass
class WireSend:
    """In-flight shot. `result` stays None until `thread` finishes the read."""

    sent_mono: float
    thread: threading.Thread
    result: HttpResult | None = None
    error: BaseException | None = None

    def join(self, timeout: float | None = None) -> HttpResult:
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise TimeoutError("response still unread")
        if self.error is not None:
            raise self.error
        if self.result is None:
            raise RuntimeError("response missing")
        return self.result


class DraftClient:
    def __init__(
        self,
        session: Session,
        host: str = DEFAULT_HOST,
        timeout: float = 15.0,
        connection_factory: ConnectionFactory | None = None,
    ):
        self.session = session
        self.host = host.rstrip("/")
        parsed = urlparse(self.host)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(f"bad host: {host}")
        self._scheme = parsed.scheme
        self._hostname = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.timeout = timeout
        self._factory = connection_factory
        self._ctx = ssl.create_default_context() if parsed.scheme == "https" else None
        self._conn: Any = None
        # HTTP/1.1 has one response in flight. The condition keeps the next
        # write behind that read so request bytes cannot interleave.
        self._flight = threading.Condition()
        self._unread = False

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def __enter__(self) -> "DraftClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _conn_get(self) -> Any:
        if self._conn is None:
            if self._factory is not None:
                self._conn = self._factory(self._hostname, self._port, self.timeout)
            elif self._scheme == "https":
                self._conn = HTTPSConnection(
                    self._hostname,
                    self._port,
                    context=self._ctx,
                    timeout=self.timeout,
                )
            else:
                self._conn = HTTPConnection(self._hostname, self._port, timeout=self.timeout)
        return self._conn

    def _connect_if_needed(self, conn: Any) -> None:
        if getattr(conn, "sock", None) is None:
            conn.connect()

    def _wait_until_idle(self) -> None:
        while self._unread:
            self._flight.wait()

    def warmup(self) -> None:
        """Open the TCP connection. Does not send a request."""
        with self._flight:
            self._wait_until_idle()
            self._conn_get().connect()

    def warmup_health(self) -> HttpResult:
        """Connect if needed, GET /health, read it, and leave the connection idle."""
        with self._flight:
            self._wait_until_idle()
            conn = self._conn_get()
            self._connect_if_needed(conn)
            return self._exchange("GET", HEALTH_PATH, None)

    def request(self, method: str, path: str, body: dict | list | None = None) -> HttpResult:
        raw = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        with self._flight:
            self._wait_until_idle()
            self._conn_get()
            return self._exchange(method, path, raw)

    def _exchange(self, method: str, path: str, raw: bytes | None) -> HttpResult:
        headers = self.session.request_headers(with_json_content_type=raw is not None)
        url = f"{self.host}{path}"
        t0 = time.perf_counter()
        conn = self._conn
        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            status = resp.status
        except (OSError, urllib.error.URLError) as e:
            self.close()
            raise ConnectionError(scrub_text(str(e), self.session.access_token)) from e
        elapsed = (time.perf_counter() - t0) * 1000.0
        return HttpResult(
            status=status,
            body=data,
            elapsed_ms=elapsed,
            url=url,
            token=self.session.access_token,
        )

    def submit_bytes(self, path: str, body: bytes) -> WireSend:
        """POST `body` unchanged. Returns after the write, while the read is still running.

        A second call blocks until this response has been fully read.
        """
        if not isinstance(body, bytes):
            raise TypeError("body must be bytes")
        with self._flight:
            self._wait_until_idle()
            conn = self._conn_get()
            self._connect_if_needed(conn)
            headers = self.session.request_headers(with_json_content_type=True)
            sent_mono = time.perf_counter()
            try:
                conn.request("POST", path, body=body, headers=headers)
            except (OSError, urllib.error.URLError) as e:
                self.close()
                raise ConnectionError(scrub_text(str(e), self.session.access_token)) from e
            handle = WireSend(sent_mono=sent_mono, thread=threading.current_thread())
            reader = threading.Thread(
                target=self._read_submit,
                args=(conn, handle, path, sent_mono),
                name="draft-fire-read",
                daemon=True,
            )
            handle.thread = reader
            self._unread = True
            try:
                reader.start()
            except Exception:
                self._unread = False
                self._flight.notify_all()
                raise
            return handle

    def _read_submit(self, conn: Any, handle: WireSend, path: str, sent_mono: float) -> None:
        try:
            resp = conn.getresponse()
            data = resp.read()
            handle.result = HttpResult(
                status=resp.status,
                body=data,
                elapsed_ms=(time.perf_counter() - sent_mono) * 1000.0,
                url=f"{self.host}{path}",
                token=self.session.access_token,
            )
        except (OSError, urllib.error.URLError) as e:
            handle.error = ConnectionError(scrub_text(str(e), self.session.access_token))
            self.close()
        except Exception as e:
            handle.error = e
            self.close()
        finally:
            with self._flight:
                self._unread = False
                self._flight.notify_all()

    def list_drafts(self) -> list[dict[str, Any]]:
        r = self.request("GET", DRAFT_PATH)
        data = r.json()
        if data is None:
            return []
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict):
            for key in ("drafts", "data", "items", "result"):
                v = data.get(key)
                if isinstance(v, list):
                    return [x for x in v if isinstance(x, dict)]
        raise ValueError(f"unexpected draft list shape (status={r.status})")

    def create_draft(
        self,
        *,
        symbol_isin: str,
        symbol_name: str,
        price: int | float,
        quantity: int,
        side: int = 0,
        validity_type: int = 0,
        order_model_type: int = 2,
    ) -> dict[str, Any]:
        draft = {
            "validityType": validity_type,
            "symbolIsin": symbol_isin,
            "symbolName": symbol_name,
            "price": price,
            "quantity": quantity,
            "side": side,
            "orderModelType": 2,
        }
        if order_model_type != 2:
            raise ValueError("create draft orderModelType must be 2")
        r = self.request("POST", DRAFT_PATH, {"draft": draft})
        data = r.json()
        if r.status >= 400:
            raise RuntimeError(
                f"create draft failed status={r.status} body={scrub_obj(data, self.session.access_token)}"
            )
        if not isinstance(data, dict) or not data.get("id"):
            raise RuntimeError(
                f"create draft: missing id in response status={r.status} "
                f"body={scrub_obj(data, self.session.access_token)}"
            )
        return data

    def delete_draft(self, draft_id: str) -> HttpResult:
        return self.request("DELETE", f"{DRAFT_PATH}/{draft_id}")

    def delete_batch(self, draft_ids: list[str]) -> HttpResult:
        return self.request("DELETE", DRAFT_BATCH_PATH, {"draftIds": list(draft_ids)})


def summarize_draft(d: dict[str, Any]) -> dict[str, Any]:
    """Safe console summary. Draft id is a prefix, never a customer id."""
    cid = None
    for k in ("customerId", "customerIsin", "customerCode", "nsC", "nationalId"):
        if k in d:
            cid = mask_id(d.get(k))
            break
    return {
        "id": prefix_id(d.get("id") or d.get("draftId")),
        "isin": d.get("symbolIsin") or d.get("isin"),
        "name": d.get("symbolName") or d.get("name"),
        "price": d.get("price"),
        "qty": d.get("quantity") or d.get("qty"),
        "side": d.get("side")
        if d.get("side") is not None
        else d.get("orderSide", d.get("orderSideType")),
        "customer": cid,
    }

"""Load token-cache; never print secrets."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Match src/account.rs account_headers (mobile origin for /easy/api/*).
DEFAULT_ORIGIN = "https://m.easytrader.ir"
DEFAULT_REFERER = "https://m.easytrader.ir/"
VALID_SKEW_MS = 60_000


@dataclass
class Session:
    access_token: str
    expires_at_ms: int = 0
    cookies: dict[str, str] = field(default_factory=dict)
    origin: str = DEFAULT_ORIGIN
    referer: str = DEFAULT_REFERER
    path: Path | None = None

    def __repr__(self) -> str:
        return (
            f"Session(access_token=<redacted>, expires_at_ms={self.expires_at_ms}, "
            f"cookies={len(self.cookies)}, path={self.path!s})"
        )

    def is_valid(self, now_ms: int | None = None) -> bool:
        if self.expires_at_ms <= 0:
            return True  # unknown expiry — allow; broker will 401
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        return self.expires_at_ms > now + VALID_SKEW_MS

    def cookie_header(self) -> str:
        parts = sorted((k, v) for k, v in self.cookies.items() if v)
        return "; ".join(f"{k}={v}" for k, v in parts)

    def request_headers(self, *, with_json_content_type: bool = False) -> dict[str, str]:
        # WAF: GET with Content-Type: application/json often returns HTML challenge.
        h = {
            "Authorization": f"Bearer {self.access_token}",
            "Origin": self.origin,
            "Referer": self.referer,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "fa",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        }
        if with_json_content_type:
            h["Content-Type"] = "application/json"
        cookie = self.cookie_header()
        if cookie:
            h["Cookie"] = cookie
        return h


def _as_u64(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return max(0, v)
    if isinstance(v, float):
        return max(0, int(v))
    if isinstance(v, str) and v.isdigit():
        return int(v)
    return None


def _extract_token(data: dict[str, Any]) -> str | None:
    t = data.get("access_token")
    if isinstance(t, str) and t:
        return t
    tokens = data.get("tokens")
    if isinstance(tokens, dict):
        t = tokens.get("access_token")
        if isinstance(t, str) and t:
            return t
    t = data.get("token")
    if isinstance(t, str) and t:
        return t
    return None


def _extract_expires_ms(data: dict[str, Any]) -> int:
    ms = _as_u64(data.get("expires_at"))
    if ms is not None:
        if ms > 1_000_000_000_000:
            return ms
        if ms > 1_000_000_000:
            return ms * 1000
        return ms
    variables = data.get("variables") if isinstance(data.get("variables"), dict) else {}
    expires_in = _as_u64(variables.get("expires_in")) or _as_u64(data.get("expires_in")) or 0
    obtained = variables.get("token_obtained_at")
    obtained_s = 0.0
    if isinstance(obtained, (int, float)):
        obtained_s = float(obtained)
    if obtained_s > 0 and expires_in > 0:
        return int(obtained_s * 1000) + expires_in * 1000
    return 0


def _extract_cookies(data: dict[str, Any]) -> dict[str, str]:
    raw = data.get("cookies")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(v, str) and v:
            out[str(k)] = v
    return out


def load_token_cache(path: str | Path) -> Session:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"token-cache missing: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read token-cache {p}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"token-cache not an object: {p}")
    token = _extract_token(data)
    if not token:
        raise ValueError(f"no access_token in token-cache: {p}")
    return Session(
        access_token=token,
        expires_at_ms=_extract_expires_ms(data),
        cookies=_extract_cookies(data),
        path=p,
    )

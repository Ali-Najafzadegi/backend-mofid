"""Secret / PII scrubbers for draft-fire logs and reports."""

from __future__ import annotations

import hashlib
import re
from typing import Any

_BEARER_RE = re.compile(r"(?i)Bearer\s+[A-Za-z0-9._\-+=/]+")
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")
_CUSTOMER_KEYS = {
    "customerid",
    "customerisin",
    "customercode",
    "nationalid",
    "national_id",
    "nsccode",
    "nsc",
    "accountnumber",
    "accountid",
    "partyid",
}


def mask_id(value: Any, keep: int = 4) -> str:
    """Mask an identifier to last `keep` chars (or hash if too short)."""
    if value is None:
        return "<none>"
    s = str(value)
    if not s:
        return "<empty>"
    if len(s) <= keep:
        digest = hashlib.sha256(s.encode("utf-8")).hexdigest()[:8]
        return f"***{digest}"
    return f"…{s[-keep:]}"


def prefix_id(value: Any, n: int = 6) -> str:
    """Short prefix for console logs (never full draft/customer id unless short)."""
    if value is None:
        return "<none>"
    s = str(value)
    if len(s) <= n:
        return s
    return f"{s[:n]}…"


def scrub_text(text: str, token: str | None = None) -> str:
    if not text:
        return text
    out = text
    if token:
        out = out.replace(token, "<redacted-token>")
        if token.startswith("Bearer "):
            out = out.replace(token[7:], "<redacted-token>")
    out = _BEARER_RE.sub("Bearer <redacted>", out)
    out = _JWT_RE.sub("<redacted-jwt>", out)
    return out


def scrub_obj(obj: Any, token: str | None = None) -> Any:
    """Deep-copy scrub for JSON-ish structures."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            lk = str(k).lower().replace("_", "").replace("-", "")
            if lk in _CUSTOMER_KEYS or "customer" in lk or lk.endswith("nationalid"):
                out[k] = mask_id(v)
            elif lk in {"accesstoken", "authorization", "token", "refreshtoken"}:
                out[k] = "<redacted>"
            else:
                out[k] = scrub_obj(v, token)
        return out
    if isinstance(obj, list):
        return [scrub_obj(x, token) for x in obj]
    if isinstance(obj, str):
        return scrub_text(obj, token)
    return obj

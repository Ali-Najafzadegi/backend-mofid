"""MCP server: read-only sarkhati log tables.

Transports: stdio (default, local Cursor), streamable-http, or sse.
Never pulls from the broker. Never writes logs/ or reports/.
Never echoes .env contents. Engine (src/) is untouched.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from oauth_gate import FrontDoor, access_token_ok, origin_from_host
from readers import (
    day_params as _day_params,
    default_root,
    fire_log_grep as _fire_log_grep,
    fire_shots as _fire_shots,
    fire_summary as _fire_summary,
    list_sources as _list_sources,
    oms_clock as _oms_clock,
    oms_gate as _oms_gate,
    oms_shots as _oms_shots,
    paginate,
    param_glossary as _param_glossary,
    shot_params as _shot_params,
    to_csv,
    to_jsonl,
    to_markdown_table,
    write_export,
)

INSTRUCTIONS = (
    "read-only sarkhati logs MCP; engine untouched. "
    "Reads reports/ and logs/ only; never broker pull; never write logs/reports; "
    "no .env secrets in output."
)

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8765


def _env_host() -> str:
    return os.environ.get("MCP_HOST", _DEFAULT_HOST).strip() or _DEFAULT_HOST


def _env_port() -> int:
    raw = os.environ.get("MCP_PORT", str(_DEFAULT_PORT)).strip()
    try:
        return int(raw)
    except ValueError as e:
        raise SystemExit(f"MCP_PORT must be an int, got {raw!r}") from e


def _env_transport() -> str:
    t = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower() or "stdio"
    if t not in {"stdio", "streamable-http", "sse"}:
        raise SystemExit(
            f"MCP_TRANSPORT must be stdio|streamable-http|sse, got {t!r}"
        )
    return t


mcp = FastMCP(
    "sarkhati-logs",
    instructions=INSTRUCTIONS,
    host=_env_host(),
    port=_env_port(),
    # DNS-rebinding Host checks break remote IP clients; HTTP uses shared-secret auth.
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    ),
)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(_request: Request) -> Response:
    """Liveness probe (still gated by SharedSecretAuthMiddleware when HTTP)."""
    return JSONResponse({"status": "ok", "server": "sarkhati-logs"})


class SharedSecretAuthMiddleware(BaseHTTPMiddleware):
    """Require Authorization: Bearer <token> or x-api-key: <token>."""

    def __init__(self, app: Any, token: str) -> None:
        super().__init__(app)
        self._token = token

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        got: str | None = None
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
        if not got:
            got = (request.headers.get("x-api-key") or "").strip() or None
        if not got or not (
            secrets.compare_digest(got, self._token) or access_token_ok(got)
        ):
            seen = request.headers.get("x-forwarded-host") or request.headers.get("host")
            meta = origin_from_host(seen) + "/.well-known/oauth-protected-resource/mcp"
            return JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={
                    "WWW-Authenticate": f'Bearer resource_metadata="{meta}"',
                    "Cache-Control": "no-store",
                },
            )
        return await call_next(request)


def _require_http_token() -> str:
    token = (os.environ.get("MCP_AUTH_TOKEN") or "").strip()
    if not token:
        raise SystemExit(
            "MCP_AUTH_TOKEN is required for HTTP transports "
            "(streamable-http/sse). Refusing to start an open listener. "
            "Generate one into tools/mcp-logs/.mcp_token (see run-http.sh)."
        )
    return token


def _run_http(transport: str) -> None:
    import uvicorn

    token = _require_http_token()
    host = mcp.settings.host
    port = mcp.settings.port
    if host in {"0.0.0.0", "::"} and not token:
        # Defensive; _require_http_token already exits.
        raise SystemExit("Refusing to bind all interfaces without MCP_AUTH_TOKEN")

    if transport == "sse":
        app = mcp.sse_app()
        path_hint = mcp.settings.sse_path
    else:
        app = mcp.streamable_http_app()
        path_hint = mcp.settings.streamable_http_path

    app.add_middleware(SharedSecretAuthMiddleware, token=token)
    app = FrontDoor(app)

    listen = f"http://{host}:{port}"
    print(
        f"sarkhati-logs MCP listening {listen} transport={transport} "
        f"mcp_path={path_hint} health=/health",
        file=sys.stderr,
        flush=True,
    )
    print(
        "Firewall: open this port (ufw/iptables) for remote clients; "
        "auth token required on every request.",
        file=sys.stderr,
        flush=True,
    )
    uvicorn.run(app, host=host, port=port, log_level="info")


_FORMATS = frozenset({"markdown", "csv", "jsonl"})
_MAX_INLINE_CHARS = 80_000
_ACCT_SPLIT = re.compile(r"\s*,\s*")


def _root() -> Path:
    env = os.environ.get("FIRE_ROOT")
    if env:
        return Path(env)
    return default_root()


def _parse_accounts(accounts: Optional[str]) -> Optional[list[str]]:
    if accounts is None:
        return None
    parts = [p for p in _ACCT_SPLIT.split(accounts.strip()) if p]
    return parts or None


def _check_format(fmt: str) -> str:
    f = (fmt or "markdown").strip().lower()
    if f not in _FORMATS:
        raise ValueError(f"format must be one of {sorted(_FORMATS)}, got {fmt!r}")
    return f


def _meta_line(meta: dict[str, Any]) -> str:
    return "meta: " + json.dumps(meta, ensure_ascii=False, default=str)


def _render(
    rows: list[dict],
    *,
    fmt: str,
    offset: int = 0,
    limit: int = 5000,
    date: Optional[str] = None,
    export_stem: str = "mcp-export",
) -> str:
    fmt = _check_format(fmt)
    page, meta = paginate(rows, offset=offset, limit=limit)
    if date is not None:
        meta["date"] = date
    head = _meta_line(meta)

    if fmt == "markdown":
        return head + "\n\n" + to_markdown_table(page)

    body = to_csv(page) if fmt == "csv" else to_jsonl(page)
    ext = "csv" if fmt == "csv" else "jsonl"
    too_big = len(body) > _MAX_INLINE_CHARS
    if meta.get("truncated") or too_big:
        # Full dump when truncated so the agent gets a complete file in one shot.
        payload = (to_csv(rows) if fmt == "csv" else to_jsonl(rows)) if meta.get("truncated") else body
        name = export_stem
        if date:
            name = f"{export_stem}-{date}"
        name = f"{name}.{ext}"
        path = write_export(_root(), name, payload)
        return (
            f"{head}\n"
            f"export: {path}\n"
            f"(wrote {'all' if meta.get('truncated') else 'page'} "
            f"{meta['n_rows'] if meta.get('truncated') else len(page)} rows; "
            f"inline omitted to keep response reasonable)"
        )
    return head + "\n\n" + body


@mcp.tool()
def list_sources(since: str | None = None, format: str = "markdown") -> str:
    """List dates with available reports / oms-history / fire logs / clock sources."""
    rows = _list_sources(root=_root(), since=since)
    return _render(rows, fmt=format, export_stem="mcp-list-sources")


@mcp.tool()
def fire_summary(
    date: str,
    accounts: str | None = None,
    isin: str | None = None,
    symbol: str | None = None,
    format: str = "markdown",
    offset: int = 0,
    limit: int = 5000,
) -> str:
    """One summary row per account, or per leg when that account fired several symbols.

    Single-symbol reports keep the historical columns and add leg (null), isin,
    symbol, qty, and dropped_reason. Optional isin/symbol keep matching rows.
    """
    rows = _fire_summary(
        root=_root(), date=date, accounts=_parse_accounts(accounts), isin=isin, symbol=symbol,
    )
    return _render(
        rows,
        fmt=format,
        offset=offset,
        limit=limit,
        date=date,
        export_stem="mcp-fire-summary",
    )


@mcp.tool()
def fire_shots(
    date: str,
    accounts: str | None = None,
    shot: int | None = None,
    isin: str | None = None,
    symbol: str | None = None,
    format: str = "markdown",
    offset: int = 0,
    limit: int = 5000,
) -> str:
    """Flatten shots[] from fire reports for the date.

    Legs that share a shot index are separate rows. leg is null on a
    single-symbol report. Optional isin/symbol filter rows.
    """
    rows = _fire_shots(
        root=_root(),
        date=date,
        accounts=_parse_accounts(accounts),
        shot=shot,
        isin=isin,
        symbol=symbol,
    )
    return _render(
        rows,
        fmt=format,
        offset=offset,
        limit=limit,
        date=date,
        export_stem="mcp-fire-shots",
    )


@mcp.tool()
def oms_shots(
    date: str,
    isin: str | None = None,
    symbol: str | None = None,
    format: str = "markdown",
    offset: int = 0,
    limit: int = 5000,
) -> str:
    """Join oms-history with report shots near gate (read-only; never pulls broker).

    Two sits of one account on different ISINs are both joined. Optional
    isin/symbol filter the joined rows.
    """
    rows = _oms_shots(root=_root(), date=date, isin=isin, symbol=symbol)
    return _render(
        rows,
        fmt=format,
        offset=offset,
        limit=limit,
        date=date,
        export_stem="mcp-oms-shots",
    )


@mcp.tool()
def oms_gate(
    date: str | None = None,
    since: str | None = None,
    isin: str | None = None,
    format: str = "markdown",
) -> str:
    """Per day/isin: latest rejected / earliest accepted create_rel_ms near gate.

    Optional isin keeps that instrument only.
    """
    rows = _oms_gate(root=_root(), date=date, since=since, isin=isin)
    return _render(
        rows,
        fmt=format,
        date=date,
        export_stem="mcp-oms-gate",
    )


@mcp.tool()
def oms_clock(date: str | None = None, format: str = "markdown") -> str:
    """Read oms-clock.json and/or oms-clock-{date}.log measurements."""
    rows = _oms_clock(root=_root(), date=date)
    return _render(
        rows,
        fmt=format,
        date=date,
        export_stem="mcp-oms-clock",
    )


@mcp.tool()
def fire_log_grep(
    date: str,
    pattern: str,
    accounts: str | None = None,
    limit: int = 200,
    isin: str | None = None,
    symbol: str | None = None,
    format: str = "markdown",
) -> str:
    """Grep logs/A*/fire-{date}.log; JWTs/bearers/broker secrets redacted.

    Optional isin/symbol keep lines for that instrument. A line without
    isin=/symbol= uses the process --isin/--symbol.
    """
    rows = _fire_log_grep(
        root=_root(),
        date=date,
        pattern=pattern,
        accounts=_parse_accounts(accounts),
        limit=limit,
        isin=isin,
        symbol=symbol,
    )
    # Grep already capped by limit; paginate for uniform meta.
    return _render(
        rows,
        fmt=format,
        offset=0,
        limit=max(limit, 0) or 5000,
        date=date,
        export_stem="mcp-fire-log-grep",
    )


def _span(since: str, until: str | None) -> str:
    if not until or until == since:
        return since
    return f"{since}_to_{until}"


@mcp.tool()
def shot_params(
    since: str,
    until: str | None = None,
    accounts: str | None = None,
    production_only: bool = True,
    isin: str | None = None,
    symbol: str | None = None,
    format: str = "markdown",
    offset: int = 0,
    limit: int = 5000,
) -> str:
    """Per-shot analysis rows for morning fires (one row per shot, account, and day).

    Production bursts (08:40:00–08:50:00 Tehran) only, unless production_only is false.
    sent_gate_ms = (local sent_ms − 08:45:00 Tehran epoch) + that run's raw_offset_ms,
    the broker offset scripts/fire-time.py load_days adds. Legs that share an index
    are separate rows; leg is null on a single-symbol report. Optional isin/symbol
    filter rows. Column definitions: param_glossary.
    """
    rows = _shot_params(
        root=_root(),
        since=since,
        until=until,
        accounts=_parse_accounts(accounts),
        production_only=production_only,
        isin=isin,
        symbol=symbol,
    )
    return _render(
        rows,
        fmt=format,
        offset=offset,
        limit=limit,
        date=_span(since, until),
        export_stem="mcp-shot-params",
    )


@mcp.tool()
def day_params(
    since: str,
    until: str | None = None,
    production_only: bool = True,
    isin: str | None = None,
    symbol: str | None = None,
    format: str = "markdown",
    offset: int = 0,
    limit: int = 5000,
) -> str:
    """Per-day gate, wait, probe-slope, and rank parameters from the same runs as shot_params.

    A single-symbol day stays one row. A day with several legs is one row per ISIN,
    with that leg's outcome, qty, and dropped_reason when the row is a single leg.
    Optional isin/symbol restrict the shots first. Definitions: param_glossary.
    """
    rows = _day_params(
        root=_root(),
        since=since,
        until=until,
        production_only=production_only,
        isin=isin,
        symbol=symbol,
    )
    return _render(
        rows,
        fmt=format,
        offset=offset,
        limit=limit,
        date=_span(since, until),
        export_stem="mcp-day-params",
    )


@mcp.tool()
def param_glossary(format: str = "markdown") -> str:
    """Name, unit, and one-line definition of every shot_params and day_params column."""
    rows = _param_glossary()
    return _render(rows, fmt=format, export_stem="mcp-param-glossary")


if __name__ == "__main__":
    transport = _env_transport()
    # Re-apply host/port in case env changed after import (e.g. run-http.sh).
    mcp.settings.host = _env_host()
    mcp.settings.port = _env_port()
    if transport == "stdio":
        mcp.run(transport="stdio")
    else:
        _run_http(transport)

"""Minimal OAuth 2.1 authorization server for the Claude custom connector.

Sits in front of the bearer middleware. Discovery, /register, /authorize, and
/token are public. /authorize shows a password form; the password is the
existing MCP shared secret. Issued access tokens are random and stored as
SHA-256 hashes. Nothing is approved just because the browser arrived.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

_CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
_CIMD_CLIENT = "https://claude.ai/oauth/mcp-oauth-client-metadata"
_GOOGLE_REDIRECT_HOSTS = {
    "oauth-redirect.googleusercontent.com",
    "oauth-redirect-sandbox.googleusercontent.com",
    "oauth-redirect-test.googleusercontent.com",
}
_CODE_TTL = 120
_ACCESS_TTL = 12 * 60 * 60
_REFRESH_TTL = 30 * 24 * 60 * 60
_MAX_FAILS = 8
_FAIL_WINDOW = 600

_lock = threading.Lock()
_codes: dict[str, dict[str, Any]] = {}
_fails: dict[str, list[float]] = {}


def public_origin() -> str:
    return os.environ.get("MCP_PUBLIC_ORIGIN", "https://neuraa.ir").strip().rstrip("/")


def origin_from_host(host: str | None) -> str:
    """Public https origin for this request. Unknown hosts stay on the default."""
    raw = (host or "").split(",")[0].strip().lower()
    if raw.startswith("["):
        return public_origin()
    hostname = raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw
    allowed_suffixes = (
        ".trycloudflare.com",
        ".pinggy.link",
        ".pinggy-free.link",
        ".pinggy.click",
        ".pinggy.net",
        ".serveo.net",
        ".serveousercontent.com",
        ".ngrok-free.app",
        ".ngrok-free.dev",
        ".ngrok.app",
        ".lhr.life",
    )
    if hostname in {"neuraa.ir", "www.neuraa.ir", "mcp.neuraa.ir"} or hostname.endswith(
        allowed_suffixes
    ):
        return "https://" + hostname
    return public_origin()


def request_origin(request: Request) -> str:
    return origin_from_host(
        request.headers.get("x-forwarded-host") or request.headers.get("host")
    )


def resource_url(origin: str | None = None) -> str:
    return (origin or public_origin()) + "/mcp"


def _store_path() -> Path:
    raw = os.environ.get("MCP_OAUTH_STORE", "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parent / ".oauth_grants.json"


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _b64(digest: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _empty_store() -> dict[str, Any]:
    return {"clients": {}, "access": {}, "refresh": {}}


def _load() -> dict[str, Any]:
    path = _store_path()
    if not path.is_file():
        return _empty_store()
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return _empty_store()
    if not isinstance(data, dict):
        return _empty_store()
    data.setdefault("clients", {})
    data.setdefault("access", {})
    data.setdefault("refresh", {})
    return data


def _save(data: dict[str, Any]) -> None:
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _prune(data: dict[str, Any], now: float) -> None:
    data["access"] = {k: exp for k, exp in data["access"].items() if float(exp) > now}
    data["refresh"] = {
        k: row
        for k, row in data["refresh"].items()
        if isinstance(row, dict) and float(row.get("exp", 0)) > now
    }


def access_token_ok(raw: str) -> bool:
    if not raw:
        return False
    digest = _sha(raw)
    now = time.time()
    with _lock:
        data = _load()
        exp = data["access"].get(digest)
        if exp is None:
            return False
        if float(exp) <= now:
            data["access"].pop(digest, None)
            _prune(data, now)
            _save(data)
            return False
        return True


def _chatgpt_path(path: str) -> bool:
    if path == "/connector_platform_oauth_redirect":
        return True
    prefix = "/connector/oauth/"
    if not path.startswith(prefix):
        return False
    rest = path[len(prefix):]
    if not rest or "/" in rest or len(rest) > 128:
        return False
    return all(c.isalnum() or c in "._~-" for c in rest)


def _redirect_ok(uri: str) -> bool:
    """Claude, ChatGPT, or Gemini redirect callbacks."""
    if uri == _CLAUDE_REDIRECT:
        return True
    if not isinstance(uri, str) or len(uri) > 512:
        return False
    parts = urlsplit(uri)
    if (
        parts.scheme != "https"
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or parts.port not in (None, 443)
    ):
        return False
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    if host == "chatgpt.com":
        return _chatgpt_path(path)
    if host not in _GOOGLE_REDIRECT_HOSTS:
        return False
    return path.startswith("/r/") or path.startswith("/a/")


def _client_redirects(client_id: str) -> set[str] | None:
    if client_id == _CIMD_CLIENT:
        return {_CLAUDE_REDIRECT}
    with _lock:
        row = _load()["clients"].get(client_id)
    if not isinstance(row, dict):
        return None
    uris = row.get("redirect_uris") or []
    return {u for u in uris if isinstance(u, str)}


def _too_many_fails(ip: str) -> bool:
    now = time.time()
    with _lock:
        hits = [t for t in _fails.get(ip, []) if now - t < _FAIL_WINDOW]
        _fails[ip] = hits
        return len(hits) >= _MAX_FAILS


def _note_fail(ip: str) -> None:
    now = time.time()
    with _lock:
        hits = [t for t in _fails.get(ip, []) if now - t < _FAIL_WINDOW]
        hits.append(now)
        _fails[ip] = hits


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for") or ""
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    if request.client:
        return request.client.host
    return "unknown"


def _metadata(origin: str) -> dict[str, Any]:
    return {
        "issuer": origin,
        "authorization_response_iss_parameter_supported": True,
        "authorization_endpoint": origin + "/authorize",
        "token_endpoint": origin + "/token",
        "registration_endpoint": origin + "/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["logs"],
    }


def _protected_resource(origin: str) -> dict[str, Any]:
    return {
        "resource": resource_url(origin),
        "authorization_servers": [origin],
        "bearer_methods_supported": ["header"],
        "scopes_supported": ["logs"],
    }


def _json(body: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


async def protected_resource(request: Request) -> Response:
    return _json(_protected_resource(request_origin(request)))


async def authorization_server(request: Request) -> Response:
    return _json(_metadata(request_origin(request)))


def _form_page(fields: dict[str, str], message: str = "") -> HTMLResponse:
    hidden = "\n".join(
        f'<input type="hidden" name="{html.escape(k, quote=True)}" value="{html.escape(v, quote=True)}">'
        for k, v in fields.items()
    )
    note = f"<p class='err'>{html.escape(message)}</p>" if message else ""
    page = f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>اتصال MCP</title>
<style>
body {{ font-family: sans-serif; background:#111; color:#eee; margin:0; }}
main {{ max-width: 28rem; margin: 8vh auto; padding: 1.5rem; }}
input[type=password] {{ width:100%; box-sizing:border-box; padding:.6rem; margin:.4rem 0 1rem; }}
button {{ padding:.55rem 1.2rem; }}
.err {{ color:#f88; }}
p.en {{ direction:ltr; text-align:left; color:#aaa; font-size:.9rem; }}
</style>
</head>
<body>
<main>
<h1>اتصال MCP</h1>
<p>رمز MCP را وارد کنید تا اتصال برقرار شود.</p>
<p class="en">Enter the MCP shared secret. This page does not approve the connection by itself.</p>
{note}
<form method="post" action="/authorize" autocomplete="off">
{hidden}
<label>رمز / secret<br><input type="password" name="secret" autofocus required></label>
<button type="submit">اجازه / Allow</button>
</form>
</main>
</body>
</html>"""
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _hidden_from_query(request: Request) -> dict[str, str]:
    keys = (
        "response_type",
        "client_id",
        "redirect_uri",
        "code_challenge",
        "code_challenge_method",
        "state",
        "scope",
        "resource",
    )
    out: dict[str, str] = {}
    for key in keys:
        value = request.query_params.get(key)
        if value:
            out[key] = value
    return out


def _check_authorize_params(fields: dict[str, str], origin: str) -> str | None:
    if fields.get("response_type") != "code":
        return "response_type must be code"
    client_id = fields.get("client_id") or ""
    redirect = fields.get("redirect_uri") or ""
    allowed = _client_redirects(client_id)
    if allowed is None:
        return "unknown client_id"
    if redirect not in allowed or not _redirect_ok(redirect):
        return "redirect_uri is not allowed"
    if fields.get("code_challenge_method") != "S256" or not fields.get("code_challenge"):
        return "PKCE S256 is required"
    resource = fields.get("resource")
    if resource and resource != resource_url(origin):
        return "resource mismatch"
    if not fields.get("state"):
        return "state is required"
    return None


async def authorize(request: Request) -> Response:
    origin = request_origin(request)
    if request.method == "GET":
        fields = _hidden_from_query(request)
        err = _check_authorize_params(fields, origin)
        if err:
            return HTMLResponse(f"<p>{html.escape(err)}</p>", status_code=400)
        return _form_page(fields)
    form = await request.form()
    fields = {k: str(form.get(k) or "") for k in (
        "response_type",
        "client_id",
        "redirect_uri",
        "code_challenge",
        "code_challenge_method",
        "state",
        "scope",
        "resource",
    ) if form.get(k)}
    err = _check_authorize_params(fields, origin)
    if err:
        return HTMLResponse(f"<p>{html.escape(err)}</p>", status_code=400)
    ip = _client_ip(request)
    if _too_many_fails(ip):
        return _form_page(fields, "تلاش زیاد. چند دقیقه بعد دوباره.")
    secret = str(form.get("secret") or "")
    expected = (os.environ.get("MCP_AUTH_TOKEN") or "").strip()
    if not expected or not secrets.compare_digest(secret, expected):
        _note_fail(ip)
        return _form_page(fields, "رمز نادرست است.")
    code = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        dead = [k for k, row in _codes.items() if float(row["exp"]) <= now]
        for key in dead:
            _codes.pop(key, None)
        _codes[code] = {
            "exp": now + _CODE_TTL,
            "client_id": fields["client_id"],
            "redirect_uri": fields["redirect_uri"],
            "challenge": fields["code_challenge"],
            "resource": fields.get("resource") or resource_url(origin),
        }
    query = urlencode({"code": code, "state": fields["state"], "iss": origin})
    return RedirectResponse(fields["redirect_uri"] + "?" + query, status_code=302)


async def register(request: Request) -> Response:
    if request.method != "POST":
        return _json({"error": "method_not_allowed"}, 405)
    ip = _client_ip(request)
    if _too_many_fails(ip):
        return _json({"error": "slow_down"}, 429)
    try:
        body = await request.json()
    except Exception:
        return _json({"error": "invalid_client_metadata"}, 400)
    if not isinstance(body, dict):
        return _json({"error": "invalid_client_metadata"}, 400)
    raw_uris = body.get("redirect_uris")
    if not isinstance(raw_uris, list) or not 1 <= len(raw_uris) <= 8:
        return _json({"error": "invalid_redirect_uri"}, 400)
    uris: list[str] = []
    for uri in raw_uris:
        if not isinstance(uri, str) or not _redirect_ok(uri) or uri in uris:
            return _json({"error": "invalid_redirect_uri"}, 400)
        uris.append(uri)
    name = str(body.get("client_name") or "MCP")[:80]
    client_id = secrets.token_urlsafe(24)
    with _lock:
        data = _load()
        data["clients"][client_id] = {
            "redirect_uris": uris,
            "name": name,
        }
        _save(data)
    return _json(
        {
            "client_id": client_id,
            "client_name": name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
        201,
    )


def _issue(client_id: str) -> dict[str, Any]:
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    now = time.time()
    with _lock:
        data = _load()
        _prune(data, now)
        data["access"][_sha(access)] = now + _ACCESS_TTL
        data["refresh"][_sha(refresh)] = {
            "exp": now + _REFRESH_TTL,
            "client_id": client_id,
            "access": _sha(access),
        }
        _save(data)
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": _ACCESS_TTL,
        "refresh_token": refresh,
        "scope": "logs",
    }


async def token(request: Request) -> Response:
    if request.method != "POST":
        return _json({"error": "method_not_allowed"}, 405)
    form = await request.form()
    grant = str(form.get("grant_type") or "")
    client_id = str(form.get("client_id") or "")
    if _client_redirects(client_id) is None:
        return _json({"error": "invalid_client"}, 401)
    if grant == "authorization_code":
        code = str(form.get("code") or "")
        verifier = str(form.get("code_verifier") or "")
        redirect = str(form.get("redirect_uri") or "")
        with _lock:
            row = _codes.pop(code, None)
        if not row or float(row["exp"]) <= time.time():
            return _json({"error": "invalid_grant"}, 400)
        if redirect != row["redirect_uri"] or client_id != row["client_id"]:
            return _json({"error": "invalid_grant"}, 400)
        if not verifier or _b64(hashlib.sha256(verifier.encode()).digest()) != row["challenge"]:
            return _json({"error": "invalid_grant"}, 400)
        resource = str(form.get("resource") or "")
        if resource and resource != row["resource"]:
            return _json({"error": "invalid_grant"}, 400)
        return _json(_issue(client_id))
    if grant == "refresh_token":
        raw = str(form.get("refresh_token") or "")
        digest = _sha(raw) if raw else ""
        now = time.time()
        with _lock:
            data = _load()
            row = data["refresh"].get(digest)
            if not isinstance(row, dict) or float(row.get("exp", 0)) <= now:
                return _json({"error": "invalid_grant"}, 400)
            if row.get("client_id") != client_id:
                return _json({"error": "invalid_grant"}, 400)
            data["refresh"].pop(digest, None)
            old_access = row.get("access")
            if isinstance(old_access, str):
                data["access"].pop(old_access, None)
            _save(data)
        return _json(_issue(client_id))
    return _json({"error": "unsupported_grant_type"}, 400)


def is_oauth_path(path: str) -> bool:
    if path in {"/register", "/authorize", "/token"}:
        return True
    if path.startswith("/.well-known/oauth-protected-resource"):
        return True
    if path.startswith("/.well-known/oauth-authorization-server"):
        return True
    return path == "/.well-known/openid-configuration"


def oauth_app() -> Starlette:
    routes = [
        Route("/.well-known/oauth-protected-resource", protected_resource, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource/mcp", protected_resource, methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", authorization_server, methods=["GET"]),
        Route("/.well-known/openid-configuration", authorization_server, methods=["GET"]),
        Route("/register", register, methods=["POST"]),
        Route("/authorize", authorize, methods=["GET", "POST"]),
        Route("/token", token, methods=["POST"]),
    ]
    return Starlette(routes=routes)


class FrontDoor:
    """OAuth routes first; lifespan and everything else stay on the MCP app."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.oauth = oauth_app()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "lifespan" or not is_oauth_path(scope.get("path", "")):
            await self.inner(scope, receive, send)
            return
        await self.oauth(scope, receive, send)

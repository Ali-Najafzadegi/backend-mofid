#!/usr/bin/env python3
"""Verify a streamable-HTTP MCP endpoint and, when asked, open a new tunnel.

The bearer token is read from tools/mcp-logs/.mcp_token and stays in memory.
Nothing in this file prints that token. A URL is "verified" only after
initialize, notifications/initialized, and tools/list succeed, unauthenticated
calls are rejected, and OAuth metadata points at the host that was probed.

Anonymous tunnel hostnames are not permanent. https://neuraa.ir/mcp is the
stable name when that handshake succeeds. SSH being alive is not health:
localhost.run can return "502 no tunnel" until a new session is opened.

--fresh always opens another owned tunnel and prints it only when the
hostname differs and the handshake succeeds. A healthy tunnel already
owned by this script is left running. The shared bearer is sent only to
127.0.0.1, neuraa.ir, a tunnel process this run just started, or a host
already recorded as provisioned by this script. Other probe targets get
unauthenticated checks only, even if their OAuth JSON is self-consistent.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from oauth_gate import origin_from_host

DIR = Path(__file__).resolve().parent
TOKEN_FILE = DIR / ".mcp_token"
STABLE_MCP = "https://neuraa.ir/mcp"
LOCAL_MCP = "http://127.0.0.1:8765/mcp"
PUBLIC_URL_FILE = DIR / ".public_url"
VERIFIED_FILE = DIR / ".verified-mcp-url"
EPHEMERAL_FILE = DIR / ".ephemeral-mcp-url"
LOCK_FILE = DIR / ".recovery.lock"
SSH_LOG = DIR / ".recovery-tunnel.log"
SSH_PID = DIR / ".recovery-tunnel.pid"
SSH_KNOWN = DIR / ".recovery-known-hosts"
CF_LOG = DIR / ".recovery-cloudflared.log"
CF_PID = DIR / ".recovery-cloudflared.pid"
CURRENT_SLOT = DIR / ".recovery-current.json"
PREVIOUS_SLOT = DIR / ".recovery-previous.json"
CANDIDATE_ROOT = DIR / ".recovery-candidates"
STABLE_HOSTS = frozenset({"neuraa.ir", "www.neuraa.ir"})
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

TUNNEL_URL_RE = re.compile(
    r"https://[a-zA-Z0-9][a-zA-Z0-9.-]*\.(?:lhr\.life|trycloudflare\.com)\b"
)
META_RE = re.compile(r'resource_metadata="([^"]+)"', re.IGNORECASE)
PROTO = "2025-11-25"
ACCEPT = "application/json, text/event-stream"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


def load_token(path: Path = TOKEN_FILE) -> str:
    token = path.read_text().strip()
    if not token or any(ch.isspace() for ch in token):
        raise SystemExit(f"refusing empty token file {path.name}")
    return token


def scrub(text: str, token: str) -> str:
    if token and text:
        text = text.replace(token, "[redacted]")
    return text


def backoff_seconds(attempt: int, base: float = 1.0, cap: float = 8.0) -> float:
    step = max(1, attempt)
    return min(cap, base * (2 ** (step - 1)))


def plan(ok: bool, alive: bool, attempt: int, max_attempts: int) -> str:
    """What to do after one tunnel session fails the MCP handshake.

    A live process with a failed handshake is rotated (new session, new
    hostname). A dead process is restarted. Either stops at max_attempts.
    """
    if ok:
        return "use"
    if attempt >= max_attempts:
        return "give_up"
    if alive:
        return "rotate"
    return "restart"


def pidfile_action(state: str) -> str:
    if state == "foreign":
        return "refuse"
    if state == "ours":
        return "recheck"
    return "start"


def hostname_of(url: str) -> str:
    try:
        return (urlsplit(url.strip()).hostname or "").lower()
    except ValueError:
        return ""


def fresh_verdict(previous_url: str, candidate_url: str, candidate_ok: bool) -> str:
    """Promote a candidate only when it verified on a different hostname."""
    if not candidate_ok or not candidate_url:
        return "reject"
    new = hostname_of(candidate_url)
    old = hostname_of(previous_url)
    if not new:
        return "reject"
    if old and new == old:
        return "reject_same_host"
    return "promote"


def slots_after_promote(
    previous_pid: int | None,
    current_pid: int | None,
    new_pid: int,
) -> tuple[int | None, int | None, int]:
    """Keep the healthy current tunnel. Stop only an older third slot."""
    stop: int | None = None
    if previous_pid and current_pid and previous_pid not in {current_pid, new_pid}:
        stop = previous_pid
    kept_previous = current_pid if current_pid and current_pid != new_pid else None
    return stop, kept_previous, new_pid


def bearer_decision(url: str, *, mode: str = "auto", extra_hosts: set[str] | None = None) -> str:
    """Return send or withhold. `yes` is only for a tunnel this process just started."""
    if mode == "no":
        return "withhold"
    if mode == "yes":
        return "send"
    host = hostname_of(url)
    if host in LOCAL_HOSTS or host in STABLE_HOSTS:
        return "send"
    extras = {item.lower() for item in (extra_hosts or set())}
    if host and host in extras:
        return "send"
    if host and host in provisioned_hosts():
        return "send"
    return "withhold"


def normalize_mcp_url(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("url must be http(s) with a host")
    if parts.username or parts.password:
        raise ValueError("url must not carry credentials")
    path = parts.path or ""
    if path in {"", "/"}:
        path = "/mcp"
    elif path.rstrip("/") != "/mcp":
        path = path.rstrip("/") + "/mcp"
    else:
        path = "/mcp"
    host = parts.hostname
    default = (parts.scheme == "https" and parts.port in {None, 443}) or (
        parts.scheme == "http" and parts.port in {None, 80}
    )
    netloc = host if default else f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, path, "", ""))


def expected_origin(mcp: str) -> str:
    parts = urlsplit(mcp)
    host = parts.hostname or ""
    if parts.port and parts.port not in {80, 443}:
        host = f"{host}:{parts.port}"
    return origin_from_host(host)


def resolved_ips(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    return sorted({item[4][0] for item in infos})


def _headers(token: str, *, auth: bool, session: str | None, protocol: str | None, body: bool) -> dict[str, str]:
    headers = {"Accept": ACCEPT}
    if body:
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = "Bearer " + token
    if session:
        headers["mcp-session-id"] = session
    if protocol:
        headers["mcp-protocol-version"] = protocol
    return headers


def http_call(
    url: str,
    method: str,
    token: str,
    timeout: float,
    body: dict[str, Any] | None = None,
    *,
    auth: bool = False,
    session: str | None = None,
    protocol: str | None = None,
) -> tuple[int, dict[str, str], bytes, str]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers=_headers(token, auth=auth, session=session, protocol=protocol, body=body is not None),
    )
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(1_000_000)
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, raw, ""
    except urllib.error.HTTPError as exc:
        raw = exc.read(1_000_000)
        hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return exc.code, hdrs, raw, ""
    except Exception as exc:
        return 0, {}, b"", scrub(f"{type(exc).__name__}: {exc}", token)[:200]


def parse_messages(raw: bytes, content_type: str) -> list[Any]:
    text = raw.decode("utf-8", "replace")
    if "text/event-stream" in content_type or "\ndata:" in "\n" + text or text.startswith("data:"):
        messages = []
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            try:
                messages.append(json.loads(payload))
            except json.JSONDecodeError:
                messages.append({"_unparsed": True})
        return messages
    if not text.strip():
        return []
    try:
        return [json.loads(text)]
    except json.JSONDecodeError:
        return [{"_unparsed": True}]


def early_class(status: int, raw: bytes, content_type: str, err: str) -> str:
    if status == 0 or err:
        return "unreachable"
    sample = raw[:400].lower()
    if status == 502 or b"no tunnel" in sample:
        return "tunnel_dead"
    if status in {301, 302, 303, 307, 308}:
        return "redirect"
    if status in {530, 1033}:
        return "edge_unverified"
    if "text/html" in content_type or raw.lstrip()[:1] == b"<":
        return "not_mcp"
    if status >= 500:
        return "edge_unverified"
    return ""


def _metadata(headers: dict[str, str]) -> str:
    match = META_RE.search(headers.get("www-authenticate", ""))
    return match.group(1) if match else ""


def _resource(raw: bytes) -> str:
    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return ""
    if isinstance(body, dict) and isinstance(body.get("resource"), str):
        return body["resource"]
    return ""


def _result(messages: list[Any], req_id: int | None = None) -> dict[str, Any] | None:
    for message in messages:
        if not isinstance(message, dict) or "result" not in message:
            continue
        if req_id is not None and message.get("id") != req_id:
            continue
        result = message.get("result")
        if isinstance(result, dict):
            return result
    return None


def probe(url: str, token: str, timeout: float = 20.0, *, bearer: str = "auto") -> dict[str, Any]:
    """Handshake one MCP URL.

    Bearer is sent only after a matching 401 and only when `bearer` allows it.
    `auto` allows local, neuraa.ir, and hosts this script already provisioned.
    `yes` is for a tunnel process this invocation just started. `no` never sends it.
    """
    mcp = normalize_mcp_url(url)
    parts = urlsplit(mcp)
    origin = expected_origin(mcp)
    expected_meta = origin + "/.well-known/oauth-protected-resource/mcp"
    expected_resource = origin + "/mcp"
    base = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    out: dict[str, Any] = {
        "ok": False,
        "url": mcp,
        "class": "handshake_failed",
        "http": 0,
        "unauth": 0,
        "metadata": "",
        "resource": "",
        "protocol": "",
        "server": "",
        "session": False,
        "initialized": 0,
        "tools_http": 0,
        "tool_count": 0,
        "tools": [],
        "bad_protocol_rejected": False,
        "missing_session_rejected": False,
        "resolved": resolved_ips(parts.hostname or ""),
        "bearer_sent": False,
        "bearer_policy": "not_sent",
    }

    wk_status, wk_hdrs, wk_raw, wk_err = http_call(
        base + "/.well-known/oauth-protected-resource/mcp",
        "GET",
        token,
        timeout,
        auth=False,
    )
    out["http"] = wk_status
    kind = early_class(wk_status, wk_raw, wk_hdrs.get("content-type", ""), wk_err)
    if kind:
        out["class"] = kind
        return out
    out["resource"] = _resource(wk_raw)

    init_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTO,
            "capabilities": {},
            "clientInfo": {"name": "sarkhati-recover", "version": "1"},
        },
    }
    unauth, un_hdrs, un_raw, un_err = http_call(mcp, "POST", token, timeout, init_body, auth=False)
    out["unauth"] = unauth
    out["http"] = unauth
    kind = early_class(unauth, un_raw, un_hdrs.get("content-type", ""), un_err)
    if kind:
        out["class"] = kind
        return out
    out["metadata"] = _metadata(un_hdrs)
    if unauth != 401:
        out["class"] = "auth_not_enforced" if unauth in {200, 204} else "handshake_failed"
        return out
    if out["metadata"] != expected_meta or out["resource"] != expected_resource:
        out["class"] = "metadata_mismatch"
        return out
    decision = bearer_decision(mcp, mode=bearer)
    out["bearer_policy"] = decision
    if decision != "send":
        out["class"] = "bearer_withheld"
        return out

    status, hdrs, raw, err = http_call(mcp, "POST", token, timeout, init_body, auth=True)
    out["bearer_sent"] = True
    out["http"] = status
    kind = early_class(status, raw, hdrs.get("content-type", ""), err)
    if kind:
        out["class"] = kind
        return out
    messages = parse_messages(raw, hdrs.get("content-type", ""))
    result = _result(messages, 1)
    session = hdrs.get("mcp-session-id", "")
    out["session"] = bool(session)
    if isinstance(result, dict):
        out["protocol"] = str(result.get("protocolVersion") or "")
        info = result.get("serverInfo") if isinstance(result.get("serverInfo"), dict) else {}
        out["server"] = str(info.get("name") or "")
    if status != 200 or not session or out["server"] != "sarkhati-logs" or not out["protocol"]:
        out["class"] = "handshake_failed"
        _delete(mcp, token, timeout, session, out["protocol"])
        return out

    proto = out["protocol"]
    bad_status, _, _, _ = http_call(
        mcp,
        "POST",
        token,
        timeout,
        {"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}},
        auth=True,
        session=session,
        protocol="1999-01-01",
    )
    out["bad_protocol_rejected"] = bad_status == 400

    note_status, _, _, _ = http_call(
        mcp,
        "POST",
        token,
        timeout,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        auth=True,
        session=session,
        protocol=proto,
    )
    out["initialized"] = note_status

    tools_status, tools_hdrs, tools_raw, tools_err = http_call(
        mcp,
        "POST",
        token,
        timeout,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        auth=True,
        session=session,
        protocol=proto,
    )
    out["tools_http"] = tools_status
    out["http"] = tools_status
    kind = early_class(tools_status, tools_raw, tools_hdrs.get("content-type", ""), tools_err)
    names: list[str] = []
    if not kind:
        tool_result = _result(parse_messages(tools_raw, tools_hdrs.get("content-type", "")), 2)
        tools = tool_result.get("tools") if isinstance(tool_result, dict) else None
        if isinstance(tools, list):
            names = [str(item.get("name")) for item in tools if isinstance(item, dict) and item.get("name")]
    out["tools"] = names
    out["tool_count"] = len(names)

    missing, _, _, _ = http_call(
        mcp,
        "POST",
        token,
        timeout,
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        auth=True,
        protocol=proto,
    )
    out["missing_session_rejected"] = missing == 400
    _delete(mcp, token, timeout, session, proto)

    if kind:
        out["class"] = kind
        return out
    if (
        note_status in {200, 202}
        and tools_status == 200
        and "list_sources" in names
        and out["bad_protocol_rejected"]
        and out["missing_session_rejected"]
    ):
        out["ok"] = True
        out["class"] = "ok"
        return out
    if not out["bad_protocol_rejected"]:
        out["class"] = "protocol_not_enforced"
    elif not out["missing_session_rejected"]:
        out["class"] = "session_not_enforced"
    else:
        out["class"] = "handshake_failed"
    return out


def _delete(mcp: str, token: str, timeout: float, session: str, protocol: str) -> None:
    if not session:
        return
    http_call(mcp, "DELETE", token, timeout, auth=True, session=session, protocol=protocol or None)


def render(rows: list[tuple[str, str]], token: str) -> str:
    body = "\n".join(f"{key}={value}" for key, value in rows) + "\n"
    if token and token in body:
        raise SystemExit("refusing to print output that contains the auth token")
    return body


def _yn(flag: bool) -> str:
    return "yes" if flag else "no"


def report_probe(label: str, result: dict[str, Any], *, show_url_when_failed: bool) -> list[tuple[str, str]]:
    show_url = result.get("ok") or show_url_when_failed
    rows = [
        (f"{label}_ok", _yn(bool(result.get("ok")))),
        (f"{label}_class", str(result.get("class") or "")),
        (f"{label}_url", str(result.get("url") or "") if show_url else ""),
        (f"{label}_http", str(result.get("http", ""))),
        (f"{label}_bearer_sent", _yn(bool(result.get("bearer_sent")))),
    ]
    if not result.get("ok"):
        return rows
    tools = result.get("tools") or []
    rows.extend(
        [
            (f"{label}_unauth", str(result.get("unauth", ""))),
            (f"{label}_resource", str(result.get("resource") or "")),
            (f"{label}_metadata", str(result.get("metadata") or "")),
            (f"{label}_protocol", str(result.get("protocol") or "")),
            (f"{label}_server", str(result.get("server") or "")),
            (f"{label}_tools", ",".join(str(name) for name in tools)),
            (f"{label}_session_enforced", _yn(bool(result.get("missing_session_rejected")))),
            (f"{label}_protocol_enforced", _yn(bool(result.get("bad_protocol_rejected")))),
            (f"{label}_resolved", ",".join(result.get("resolved") or [])),
        ]
    )
    return rows


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text if text.endswith("\n") else text + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def service_state() -> str:
    try:
        done = subprocess.run(
            ["systemctl", "is-active", "sarkhati-logs-mcp.service"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return (done.stdout or done.stderr or "unknown").strip() or "unknown"


def cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", "replace")


def pid_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        state = stat.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    if state == "Z":
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        return False
    return True


def is_our_process(pid: int, marker: str, kind: str) -> bool:
    if pid <= 1 or not marker:
        return False
    cmd = cmdline(pid)
    if marker not in cmd:
        return False
    if kind == "ssh":
        return "nokey@localhost.run" in cmd and cmd.split(" ", 1)[0].endswith("ssh")
    if kind == "cloudflared":
        return "cloudflared" in cmd
    return False


def stop_pid(pid: int, marker: str, kind: str) -> bool:
    """Stop one process this script started. Never signals a foreign pid."""
    if not is_our_process(pid, marker, kind):
        return False
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return True
    try:
        if pgid == pid:
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError:
        return not pid_alive(pid)
    deadline = time.time() + 2
    while time.time() < deadline and pid_alive(pid):
        time.sleep(0.1)
    if pid_alive(pid):
        try:
            if pgid == pid:
                os.killpg(pgid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return not pid_alive(pid)


def read_pidfile(path: Path) -> int:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return 0


def pidfile_state(path: Path, marker: str, kind: str) -> tuple[str, int]:
    pid = read_pidfile(path)
    if pid <= 1 or not pid_alive(pid):
        return ("absent" if pid <= 0 else "dead"), pid
    if is_our_process(pid, marker, kind):
        return "ours", pid
    return "foreign", pid


def last_tunnel_url(log_path: Path) -> str | None:
    try:
        text = log_path.read_text(errors="replace")
    except OSError:
        return None
    found = TUNNEL_URL_RE.findall(text)
    return found[-1] if found else None


def wait_for_url(log_path: Path, pid: int, timeout: float) -> str | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = last_tunnel_url(log_path)
        if found:
            return found
        if not pid_alive(pid):
            return None
        time.sleep(0.4)
    return last_tunnel_url(log_path)


class LiveTunnel:
    def __init__(
        self,
        pid: int,
        url: str | None,
        kind: str,
        marker: str,
        *,
        alive_override: bool | None = None,
        home: str = "",
        log_path: str = "",
    ) -> None:
        self.pid = pid
        self.url = url
        self.kind = kind
        self.marker = marker
        self.home = home
        self.log_path = log_path
        self._alive_override = alive_override

    def alive(self) -> bool:
        if self._alive_override is not None:
            return self._alive_override
        return pid_alive(self.pid)


def run_recovery(
    start: Callable[[], LiveTunnel | None],
    probe_one: Callable[[LiveTunnel], dict[str, Any]],
    stop: Callable[[LiveTunnel], bool],
    *,
    max_sessions: int,
    probes_per: int,
    sleeper: Callable[[float], None],
) -> dict[str, Any]:
    stopped: list[int] = []
    last: dict[str, Any] = {"ok": False, "class": "not_started"}
    for attempt in range(1, max_sessions + 1):
        try:
            handle = start()
        except Exception as exc:
            last = {"ok": False, "class": "start_failed", "detail": type(exc).__name__}
            handle = None
        if handle is None:
            action = plan(False, False, attempt, max_sessions)
            if action == "give_up":
                return {"action": "give_up", "handle": None, "probe": last, "stopped": stopped}
            sleeper(backoff_seconds(attempt))
            continue
        ok = False
        for nth in range(1, probes_per + 1):
            try:
                last = probe_one(handle)
            except Exception as exc:
                last = {"ok": False, "class": "unreachable", "detail": type(exc).__name__}
            if last.get("ok"):
                ok = True
                break
            if nth < probes_per:
                sleeper(backoff_seconds(nth))
        if ok:
            return {"action": "use", "handle": handle, "probe": last, "stopped": stopped}
        alive = bool(handle.alive())
        action = plan(False, alive, attempt, max_sessions)
        if alive:
            if stop(handle):
                stopped.append(handle.pid)
            elif action != "give_up":
                return {
                    "action": "give_up",
                    "handle": None,
                    "probe": last,
                    "stopped": stopped,
                    "stop_refused": True,
                }
        if action == "give_up":
            return {"action": "give_up", "handle": None, "probe": last, "stopped": stopped}
        sleeper(backoff_seconds(attempt))
    return {"action": "give_up", "handle": None, "probe": last, "stopped": stopped}


def _popen_logged(cmd: list[str], log_path: Path) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=fd,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    finally:
        os.close(fd)
    os.chmod(log_path, 0o600)
    return proc.pid


def start_ssh_in(log_path: Path, known_path: Path, pid_path: Path | None) -> LiveTunnel | None:
    if not shutil_which("ssh"):
        return None
    marker = str(known_path)
    cmd = [
        "ssh",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"UserKnownHostsFile={marker}",
        "-o",
        "ServerAliveInterval=20",
        "-o",
        "ServerAliveCountMax=9",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "PreferredAuthentications=publickey,keyboard-interactive,password",
        "-o",
        "NumberOfPasswordPrompts=1",
        "-R",
        "80:127.0.0.1:8765",
        "nokey@localhost.run",
    ]
    pid = _popen_logged(cmd, log_path)
    if pid_path is not None:
        write_private(pid_path, str(pid))
    url = wait_for_url(log_path, pid, 25)
    if known_path.exists():
        os.chmod(known_path, 0o600)
    return LiveTunnel(
        pid,
        url,
        "ssh",
        marker,
        home=str(log_path.parent),
        log_path=str(log_path),
    )


def start_ssh() -> LiveTunnel | None:
    return start_ssh_in(SSH_LOG, SSH_KNOWN, SSH_PID)


def new_candidate_dir() -> Path:
    path = CANDIDATE_ROOT / os.urandom(4).hex()
    path.mkdir(parents=True, mode=0o700)
    os.chmod(CANDIDATE_ROOT, 0o700)
    os.chmod(path, 0o700)
    return path


def start_ssh_candidate() -> LiveTunnel | None:
    home = new_candidate_dir()
    return start_ssh_in(home / "tunnel.log", home / "known_hosts", home / "pid")


def shutil_which(name: str) -> str | None:
    from shutil import which

    return which(name)


def free_local_port(candidates: list[int]) -> int | None:
    for port in candidates:
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            continue
        finally:
            sock.close()
        return port
    return None


def start_cloudflared_in(log_path: Path, pid_path: Path) -> LiveTunnel | None:
    if not shutil_which("cloudflared"):
        return None
    marker = str(pid_path)
    cmd = [
        "cloudflared",
        "tunnel",
        "--no-autoupdate",
        "--loglevel",
        "info",
        "--pidfile",
        marker,
        "--protocol",
        "http2",
        "--ha-connections",
        "4",
        "--edge-ip-version",
        "4",
        "--region",
        "us",
        "--no-prechecks",
        "--url",
        "http://127.0.0.1:8765",
    ]
    port = free_local_port([20246, 20247, 20248])
    if port is not None:
        cmd.extend(["--metrics", f"127.0.0.1:{port}"])
    pid = _popen_logged(cmd, log_path)
    write_private(pid_path, str(pid))
    url = wait_for_url(log_path, pid, 45)
    return LiveTunnel(
        pid,
        url,
        "cloudflared",
        marker,
        home=str(log_path.parent),
        log_path=str(log_path),
    )


def start_cloudflared() -> LiveTunnel | None:
    return start_cloudflared_in(CF_LOG, CF_PID)


def start_cloudflared_candidate() -> LiveTunnel | None:
    home = new_candidate_dir()
    return start_cloudflared_in(home / "cloudflared.log", home / "cloudflared.pid")


def stop_handle(handle: LiveTunnel) -> bool:
    return stop_pid(handle.pid, handle.marker, handle.kind)


def discard_candidate(handle: LiveTunnel) -> bool:
    stopped = stop_handle(handle)
    home = Path(handle.home) if handle.home else None
    if home and CANDIDATE_ROOT in home.parents and not pid_alive(handle.pid):
        shutil.rmtree(home, ignore_errors=True)
    return stopped


def _read_slot(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        pid = int(data.get("pid") or 0)
    except (TypeError, ValueError):
        return None
    marker = str(data.get("marker") or "")
    kind = str(data.get("kind") or "")
    if pid <= 1 or not marker or kind not in {"ssh", "cloudflared"}:
        return None
    return {
        "pid": pid,
        "marker": marker,
        "kind": kind,
        "url": str(data.get("url") or ""),
        "log": str(data.get("log") or ""),
        "home": str(data.get("home") or ""),
    }


def _write_slot(path: Path, record: dict[str, Any] | None) -> None:
    if record is None:
        path.unlink(missing_ok=True)
        return
    payload = {key: record.get(key, "") for key in ("pid", "marker", "kind", "url", "log", "home")}
    write_private(path, json.dumps(payload))


def load_live_slot(path: Path) -> dict[str, Any] | None:
    record = _read_slot(path)
    if not record:
        return None
    if pid_alive(record["pid"]) and is_our_process(record["pid"], record["marker"], record["kind"]):
        return record
    return None


def legacy_current() -> dict[str, Any] | None:
    pid = read_pidfile(SSH_PID)
    marker = str(SSH_KNOWN)
    if not (pid_alive(pid) and is_our_process(pid, marker, "ssh")):
        return None
    url = ""
    try:
        url = EPHEMERAL_FILE.read_text().strip()
    except OSError:
        url = ""
    if not url:
        found = last_tunnel_url(SSH_LOG)
        url = f"{found}/mcp" if found else ""
    return {
        "pid": pid,
        "marker": marker,
        "kind": "ssh",
        "url": url,
        "log": str(SSH_LOG),
        "home": "",
    }


def load_current() -> dict[str, Any] | None:
    recorded = load_live_slot(CURRENT_SLOT)
    if recorded:
        return recorded
    return legacy_current()


def provisioned_hosts() -> set[str]:
    hosts: set[str] = set()
    for source in (load_current(), load_live_slot(PREVIOUS_SLOT)):
        if not source:
            continue
        host = hostname_of(str(source.get("url") or ""))
        if host:
            hosts.add(host)
    try:
        saved = EPHEMERAL_FILE.read_text().strip()
    except OSError:
        saved = ""
    host = hostname_of(saved)
    if host:
        hosts.add(host)
    return hosts


def ssh_pid_owner() -> str:
    state, pid = pidfile_state(SSH_PID, str(SSH_KNOWN), "ssh")
    if state != "foreign":
        return state
    for record in (load_current(), load_live_slot(PREVIOUS_SLOT)):
        if record and record["pid"] == pid:
            return "ours"
    return "foreign"


def _remove_home(record: dict[str, Any]) -> None:
    home = Path(str(record.get("home") or ""))
    if home and CANDIDATE_ROOT in home.parents:
        shutil.rmtree(home, ignore_errors=True)


def promote_tunnel(kept: dict[str, Any] | None, handle: LiveTunnel, url: str) -> None:
    """Record a verified tunnel. Leave `kept` running. Stop only an older third slot."""
    previous = load_live_slot(PREVIOUS_SLOT)
    stop_at, kept_previous, _new = slots_after_promote(
        int(previous["pid"]) if previous else None,
        int(kept["pid"]) if kept else None,
        handle.pid,
    )
    if stop_at and previous and int(previous["pid"]) == stop_at:
        if stop_pid(int(previous["pid"]), str(previous["marker"]), str(previous["kind"])):
            _remove_home(previous)
    if kept and kept_previous == int(kept["pid"]):
        _write_slot(PREVIOUS_SLOT, kept)
    else:
        _write_slot(PREVIOUS_SLOT, None)
    _write_slot(
        CURRENT_SLOT,
        {
            "pid": handle.pid,
            "marker": handle.marker,
            "kind": handle.kind,
            "url": url,
            "log": handle.log_path,
            "home": handle.home,
        },
    )
    mcp_url = url if url.endswith("/mcp") else url.rstrip("/") + "/mcp"
    write_private(EPHEMERAL_FILE, mcp_url)
    if ssh_pid_owner() != "foreign":
        write_private(SSH_PID, str(handle.pid))


def acquire_lock() -> int:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise SystemExit("another recover --fresh is already running; left it alone")
    return fd


def read_public_url() -> str:
    try:
        return PUBLIC_URL_FILE.read_text().strip()
    except OSError:
        return ""


def _failure(probe_result: dict[str, Any], previous_url: str, previous_pid: int) -> dict[str, Any]:
    failed = dict(probe_result)
    failed["ok"] = False
    failed.setdefault("class", "handshake_failed")
    failed["url"] = ""
    failed["previous_url"] = previous_url
    failed["previous_pid"] = previous_pid
    failed["reused"] = False
    failed["distinct"] = False
    return failed


def open_fresh(token: str, max_sessions: int, probes_per: int, *, require_new: bool) -> dict[str, Any]:
    """Open a tunnel without signaling processes this script did not start.

    require_new starts a parallel candidate and promotes it only after a
    verified distinct hostname. The previous healthy owned tunnel keeps running.
    """
    kept = load_current()
    owner = ssh_pid_owner()
    previous_url = str(kept.get("url") or "") if kept and require_new else ""
    previous_pid = int(kept["pid"]) if kept and require_new else 0
    if owner == "foreign" and not require_new:
        return {
            "ok": False,
            "class": "refused_foreign_pid",
            "pid": read_pidfile(SSH_PID),
            "provider": "",
            "url": "",
            "previous_url": previous_url,
            "previous_pid": previous_pid,
            "reused": False,
            "distinct": False,
        }
    if not require_new and kept and kept.get("url"):
        checked = probe(str(kept["url"]), token, timeout=15)
        if checked.get("ok"):
            checked["provider"] = kept["kind"]
            checked["pid"] = kept["pid"]
            checked["reused"] = True
            checked["distinct"] = False
            checked["previous_url"] = ""
            checked["previous_pid"] = 0
            return checked
        stop_pid(int(kept["pid"]), str(kept["marker"]), str(kept["kind"]))
        _remove_home(kept)
        kept = None

    def consider(handle: LiveTunnel) -> dict[str, Any]:
        if not handle.url:
            return {"ok": False, "class": "no_url", "http": 0, "url": "", "pid": handle.pid}
        # This URL was just printed by a process we started.
        result = probe(handle.url, token, timeout=15, bearer="yes")
        result["provider"] = handle.kind
        result["pid"] = handle.pid
        verdict = fresh_verdict(previous_url, str(result.get("url") or handle.url), bool(result.get("ok")))
        result["distinct"] = verdict == "promote"
        if require_new and result.get("ok") and verdict != "promote":
            result["ok"] = False
            result["class"] = "not_distinct"
            result["distinct"] = False
        return result

    starter = start_ssh_candidate if require_new else start_ssh
    stopper = discard_candidate if require_new else stop_handle
    ssh_run = run_recovery(
        starter,
        consider,
        stopper,
        max_sessions=max_sessions,
        probes_per=probes_per,
        sleeper=time.sleep,
    )
    if ssh_run["action"] == "use" and ssh_run["probe"].get("ok"):
        handle = ssh_run["handle"]
        url = str(ssh_run["probe"]["url"])
        promote_tunnel(kept if require_new else None, handle, url)
        ssh_run["probe"]["previous_url"] = previous_url
        ssh_run["probe"]["previous_pid"] = previous_pid
        ssh_run["probe"]["reused"] = False
        return ssh_run["probe"]

    if not require_new:
        cf_state, cf_pid = pidfile_state(CF_PID, str(CF_PID), "cloudflared")
        if pidfile_action(cf_state) == "refuse":
            return _failure(ssh_run["probe"], previous_url, previous_pid)
        if pidfile_action(cf_state) == "recheck":
            url = last_tunnel_url(CF_LOG)
            if url and pid_alive(cf_pid):
                checked = probe(url, token, timeout=15)
                if checked.get("ok"):
                    checked["provider"] = "cloudflared"
                    checked["pid"] = cf_pid
                    checked["reused"] = True
                    checked["distinct"] = False
                    checked["previous_url"] = previous_url
                    checked["previous_pid"] = previous_pid
                    return checked
            stop_pid(cf_pid, str(CF_PID), "cloudflared")

    cf_starter = start_cloudflared_candidate if require_new else start_cloudflared
    cf_stop = discard_candidate if require_new else stop_handle
    cf_run = run_recovery(
        cf_starter,
        consider,
        cf_stop,
        max_sessions=1,
        probes_per=max(probes_per, 4),
        sleeper=time.sleep,
    )
    if cf_run["action"] == "use" and cf_run["probe"].get("ok"):
        handle = cf_run["handle"]
        url = str(cf_run["probe"]["url"])
        promote_tunnel(kept if require_new else None, handle, url)
        cf_run["probe"]["previous_url"] = previous_url
        cf_run["probe"]["previous_pid"] = previous_pid
        cf_run["probe"]["reused"] = False
        return cf_run["probe"]
    return _failure(cf_run["probe"] or ssh_run["probe"], previous_url, previous_pid)


def cmd_probe(url: str, token: str) -> int:
    result = probe(url, token)
    text = render(report_probe("probe", result, show_url_when_failed=True), token)
    sys.stdout.write(text)
    return 0 if result["ok"] else 1


def cmd_recover(token: str, *, fresh: bool, check: str, max_sessions: int, probes_per: int) -> int:
    if check:
        return cmd_probe(check, token)

    rows: list[tuple[str, str]] = [
        ("mcp_service", service_state()),
        ("verified_on", "this host"),
        ("colleague_network", "not_tested"),
    ]
    local = probe(LOCAL_MCP, token, timeout=8)
    rows.extend(report_probe("local", local, show_url_when_failed=True))
    if not local["ok"]:
        rows.append(("verified_url", ""))
        rows.append(("kind", "none"))
        rows.append(("note", "local MCP handshake failed; tunnel not started"))
        sys.stdout.write(render(rows, token))
        return 1

    stable = probe(STABLE_MCP, token, timeout=25)
    rows.extend(report_probe("stable", stable, show_url_when_failed=True))
    previous = read_public_url()
    if previous and normalize_mcp_url(previous) != normalize_mcp_url(STABLE_MCP):
        stale = probe(previous, token, timeout=12)
        rows.extend(report_probe("previous_tunnel", stale, show_url_when_failed=True))
        rows.append(("previous_tunnel_process", "not stopped"))

    ephemeral: dict[str, Any] | None = None
    if fresh or not stable["ok"]:
        lock_fd = acquire_lock()
        try:
            ephemeral = open_fresh(token, max_sessions, probes_per, require_new=fresh)
        finally:
            os.close(lock_fd)
        previous_url = str(ephemeral.get("previous_url") or "")
        previous_pid = int(ephemeral.get("previous_pid") or 0)
        rows.extend(
            [
                ("ephemeral_ok", _yn(bool(ephemeral.get("ok")))),
                ("ephemeral_class", str(ephemeral.get("class") or "")),
                ("ephemeral_distinct", _yn(bool(ephemeral.get("distinct")))),
                ("ephemeral_provider", str(ephemeral.get("provider") or "")),
                ("ephemeral_url", str(ephemeral.get("url") or "") if ephemeral.get("ok") else ""),
                ("ephemeral_pid", str(ephemeral.get("pid") or "") if ephemeral.get("ok") else ""),
                ("previous_ephemeral_url", previous_url),
                ("previous_ephemeral_pid", str(previous_pid or "")),
                ("previous_ephemeral_kept", _yn(bool(previous_pid) and pid_alive(previous_pid))),
                (
                    "ephemeral_note",
                    "anonymous rotating hostname; not a permanent URL"
                    if ephemeral.get("ok")
                    else "fresh URL not published; previous owned tunnel left as it was",
                ),
            ]
        )
        if fresh:
            rows.append(("fresh", "published" if ephemeral.get("ok") else "failed"))

    if stable["ok"]:
        kind = "stable"
        verified = str(stable["url"])
        note = "use this hostname in Cursor; it does not rotate"
    elif ephemeral and ephemeral.get("ok"):
        kind = "ephemeral"
        verified = str(ephemeral["url"])
        note = "stable host failed; this tunnel hostname will change when the session is replaced"
    else:
        kind = "none"
        verified = ""
        note = "no verified HTTPS MCP URL"
    rows.extend(
        [
            ("verified_url", verified),
            ("kind", kind),
            ("note", note),
            ("cursor_header", "Authorization: Bearer <tools/mcp-logs/.mcp_token>"),
            (
                "supervisor",
                "sarkhati-logs-mcp.service already supervises the local server; "
                "anonymous tunnels are on-demand with bounded retries, not a second systemd unit",
            ),
            (
                "bearer_scope",
                "127.0.0.1, neuraa.ir, tunnels this script provisioned; other hosts are unauthenticated probes only",
            ),
        ]
    )
    if verified:
        write_private(VERIFIED_FILE, verified)
    if ephemeral and ephemeral.get("ok"):
        write_private(EPHEMERAL_FILE, str(ephemeral["url"]))
    sys.stdout.write(render(rows, token))
    fresh_failed = bool(fresh and not (ephemeral and ephemeral.get("ok")))
    if fresh_failed:
        return 2 if stable["ok"] else 1
    if kind == "none":
        return 1
    return 0


def _http_server(mode: str):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self._respond()

        def do_POST(self) -> None:  # noqa: N802
            self._respond()

        def _respond(self) -> None:
            if self.headers.get("Authorization"):
                Handler.saw_auth = True  # type: ignore[attr-defined]
            if mode == "502":
                body, code, ctype = b"no tunnel", 502, "text/plain"
            elif mode == "html":
                body, code, ctype = b"<html><body>warning only</body></html>", 200, "text/html"
            else:
                body = b'{"error":"unauthorized"}'
                code, ctype = 401, "application/json"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if mode == "evil":
                self.send_header(
                    "WWW-Authenticate",
                    'Bearer resource_metadata="https://evil.example/.well-known/oauth-protected-resource/mcp"',
                )
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    Handler.saw_auth = False  # type: ignore[attr-defined]
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    return server, Handler


def _assert(cond: bool, message: str) -> None:
    if not cond:
        raise AssertionError(message)


def _self_test_logic() -> None:
    _assert([backoff_seconds(i) for i in range(1, 6)] == [1, 2, 4, 8, 8], "backoff")
    _assert(plan(False, True, 1, 3) == "rotate", "rotate when process lives")
    _assert(plan(False, False, 1, 3) == "restart", "restart when process is dead")
    _assert(plan(False, True, 3, 3) == "give_up", "bounded give up")
    _assert(plan(True, True, 1, 3) == "use", "use when handshake works")
    _assert(pidfile_action("foreign") == "refuse", "foreign pid file")
    _assert(pidfile_action("ours") == "recheck", "our pid file")
    _assert(pidfile_action("dead") == "start", "dead pid file")
    old = "https://0d628841bd577a.app.lhr.life/mcp"
    new = "https://11111111111111.app.lhr.life/mcp"
    _assert(fresh_verdict(old, new, True) == "promote", "distinct verified host is promoted")
    _assert(fresh_verdict(old, old, True) == "reject_same_host", "same host is not a new URL")
    _assert(fresh_verdict(old, new, False) == "reject", "unhealthy candidate is not promoted")
    _assert(bearer_decision(STABLE_MCP) == "send", "stable host may receive bearer")
    _assert(bearer_decision(LOCAL_MCP) == "send", "local host may receive bearer")
    _assert(
        bearer_decision("https://evil.example/mcp") == "withhold",
        "self-consistent foreign host must not receive bearer",
    )
    _assert(bearer_decision("https://evil.example/mcp", mode="no") == "withhold", "explicit withhold")
    _assert(
        bearer_decision("https://evil.example/mcp", mode="yes") == "send",
        "provisioner mode is explicit",
    )
    stop_at, kept_prev, new_pid = slots_after_promote(None, 111, 222)
    _assert(stop_at is None and kept_prev == 111 and new_pid == 222, "healthy current stays")
    stop_at, kept_prev, new_pid = slots_after_promote(111, 222, 333)
    _assert(stop_at == 111 and kept_prev == 222 and new_pid == 333, "only the older third slot stops")

    calls = {"n": 0}

    def flaky_probe(_handle: LiveTunnel) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] < 2:
            return {"ok": False, "class": "tunnel_dead"}
        return {"ok": True, "class": "ok", "url": "https://example.app.lhr.life/mcp"}

    started: list[int] = []

    def start_ok() -> LiveTunnel:
        started.append(1)
        return LiveTunnel(41001, "https://example.app.lhr.life", "ssh", "marker", alive_override=True)

    same = run_recovery(
        start_ok,
        flaky_probe,
        lambda handle: True,
        max_sessions=3,
        probes_per=3,
        sleeper=lambda _s: None,
    )
    _assert(same["action"] == "use" and len(started) == 1, "recheck inside one session")

    sequence = iter(
        [
            LiveTunnel(810001, "https://one.app.lhr.life", "ssh", "m", alive_override=True),
            LiveTunnel(810002, "https://two.app.lhr.life", "ssh", "m", alive_override=True),
        ]
    )
    stopped: list[int] = []

    def start_two() -> LiveTunnel:
        return next(sequence)

    def fail_then_ok(handle: LiveTunnel) -> dict[str, Any]:
        if handle.pid == 810001:
            return {"ok": False, "class": "tunnel_dead"}
        return {"ok": True, "class": "ok", "url": handle.url or ""}

    rotated = run_recovery(
        start_two,
        fail_then_ok,
        lambda handle: stopped.append(handle.pid) or True,
        max_sessions=2,
        probes_per=1,
        sleeper=lambda _s: None,
    )
    _assert(rotated["action"] == "use" and stopped == [810001], "rotate then use")

    def always_bad(_handle: LiveTunnel) -> dict[str, Any]:
        return {"ok": False, "class": "tunnel_dead"}

    dead_ids = iter([810011, 810012])
    stopped_all: list[int] = []
    gave_up = run_recovery(
        lambda: LiveTunnel(next(dead_ids), None, "ssh", "m", alive_override=True),
        always_bad,
        lambda handle: stopped_all.append(handle.pid) or True,
        max_sessions=2,
        probes_per=1,
        sleeper=lambda _s: None,
    )
    _assert(gave_up["action"] == "give_up" and stopped_all == [810011, 810012], "bounded stop")

    launches = {"n": 0}

    def foreign_start() -> LiveTunnel:
        launches["n"] += 1
        return LiveTunnel(810042, "https://foreign.app.lhr.life", "ssh", "nope", alive_override=True)

    refused = run_recovery(
        foreign_start,
        always_bad,
        lambda _handle: False,
        max_sessions=3,
        probes_per=1,
        sleeper=lambda _s: None,
    )
    _assert(refused.get("stop_refused") is True and launches["n"] == 1, "do not keep launching")


def _self_test_http(token: str) -> None:
    import threading

    for mode, expect in (("502", "tunnel_dead"), ("html", "not_mcp"), ("evil", "metadata_mismatch")):
        server, handler = _http_server(mode)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            result = probe(f"http://127.0.0.1:{port}/mcp", token, timeout=3)
            _assert(result["class"] == expect, f"{mode} class {result['class']}")
            _assert(result["ok"] is False, f"{mode} must not verify")
            _assert(handler.saw_auth is False, f"{mode} saw bearer")
            blob = json.dumps(result)
            _assert(token not in blob, f"{mode} leaked token into result")
        finally:
            server.shutdown()
            server.server_close()


def _self_test_processes() -> None:
    _assert(stop_pid(1, str(SSH_KNOWN), "ssh") is False, "never signal pid 1")
    live = []
    marker = str(SSH_KNOWN)
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        cmd = cmdline(int(entry.name))
        if "nokey@localhost.run" in cmd and marker not in cmd:
            live.append(int(entry.name))
    for pid in live:
        _assert(stop_pid(pid, marker, "ssh") is False, f"refused foreign ssh {pid}")
        _assert(pid_alive(pid), f"foreign ssh still alive {pid}")

    decoy = subprocess.Popen(["sleep", "60"], start_new_session=True)
    # Real ssh argv shape, but ProxyCommand never opens a tunnel.
    fake = subprocess.Popen(
        [
            "ssh",
            "-o",
            f"UserKnownHostsFile={marker}",
            "-o",
            "ProxyCommand=sleep 60",
            "-o",
            "BatchMode=yes",
            "-N",
            "nokey@localhost.run",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.time() + 2
        while time.time() < deadline and marker not in cmdline(fake.pid):
            time.sleep(0.05)
        _assert(is_our_process(fake.pid, marker, "ssh"), "fake cmdline was not recognized")
        _assert(stop_pid(decoy.pid, marker, "ssh") is False, "decoy must not match")
        _assert(pid_alive(decoy.pid), "decoy still alive")
        _assert(stop_pid(fake.pid, marker, "ssh") is True, "owned fake tunnel should stop")
        _assert(not pid_alive(fake.pid), "fake tunnel exited")
        for pid in live:
            _assert(pid_alive(pid), "live tunnel survived self-test")
    finally:
        for proc in (decoy, fake):
            if pid_alive(proc.pid):
                try:
                    os.kill(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                proc.wait(timeout=2)


def _self_test_local(token: str) -> None:
    result = probe(LOCAL_MCP, token, timeout=8)
    blob = json.dumps({k: v for k, v in result.items() if k != "tools"})
    _assert(token not in blob, "local result leaked token")
    _assert(token not in "\n".join(result.get("tools") or []), "tool name leaked token")
    text = render(report_probe("local", result, show_url_when_failed=True), token)
    _assert(result["ok"] is True, f"local handshake {result.get('class')} http={result.get('http')}")
    _assert("list_sources" in result["tools"], "list_sources missing")
    _assert(result["resource"] == "https://neuraa.ir/mcp", "local metadata resource")
    _assert("neuraa.ir/.well-known/oauth-protected-resource/mcp" in result["metadata"], "local www-authenticate")
    _assert(result["missing_session_rejected"] is True, "session not enforced")
    _assert(result["bad_protocol_rejected"] is True, "protocol not enforced")
    _assert(token not in text, "report leaked token")
    withheld = probe(LOCAL_MCP, token, timeout=8, bearer="no")
    _assert(withheld["class"] == "bearer_withheld", "matching metadata is not enough")
    _assert(withheld["bearer_sent"] is False, "withheld probe sent bearer")
    _assert(withheld["unauth"] == 401, "withheld probe still checks 401")
    _assert(token not in json.dumps(withheld), "withheld result leaked token")
    sample = render(
        [("cursor_header", "Authorization: Bearer <tools/mcp-logs/.mcp_token>")],
        token,
    )
    _assert(sample.startswith("cursor_header=Authorization: Bearer <"), "header placeholder")


def cmd_self_test(token: str) -> int:
    try:
        _self_test_logic()
        _self_test_http(token)
        _self_test_processes()
        _self_test_local(token)
    except AssertionError as exc:
        sys.stdout.write(f"self-test=failed\nreason={exc}\n")
        return 1
    sys.stdout.write(
        "self-test=ok\n"
        "logic=backoff,rotate,recheck,bounded-stop,foreign-refuse,distinct-promote,bearer-withheld\n"
        "http=502,html,evil-metadata\n"
        "process=owned-only\n"
        "local=handshake\n"
    )
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="recover-mcp-url.sh")
    sub = parser.add_subparsers(dest="cmd", required=True)

    recover = sub.add_parser("recover")
    recover.add_argument("--fresh", action="store_true")
    recover.add_argument("--check", default="")
    recover.add_argument("--max-sessions", type=int, default=3)
    recover.add_argument("--probes", type=int, default=3)

    probe_cmd = sub.add_parser("probe")
    probe_cmd.add_argument("url")

    plan_cmd = sub.add_parser("plan")
    plan_cmd.add_argument("--ok", type=int, required=True)
    plan_cmd.add_argument("--alive", type=int, required=True)
    plan_cmd.add_argument("--attempt", type=int, required=True)
    plan_cmd.add_argument("--max", type=int, required=True)

    sub.add_parser("self-test")
    args = parser.parse_args(argv)
    token = load_token()
    if args.cmd == "plan":
        sys.stdout.write(plan(bool(args.ok), bool(args.alive), args.attempt, args.max) + "\n")
        return 0
    if args.cmd == "self-test":
        return cmd_self_test(token)
    if args.cmd == "probe":
        return cmd_probe(args.url, token)
    return cmd_recover(
        token,
        fresh=args.fresh,
        check=args.check,
        max_sessions=max(1, args.max_sessions),
        probes_per=max(1, args.probes),
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

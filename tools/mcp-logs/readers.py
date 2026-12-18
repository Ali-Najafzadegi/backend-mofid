"""Read-only log/report readers for the Cursor MCP logs server.

Never writes to logs/ or reports/. Never calls the broker or oms-history pull.
"""
from __future__ import annotations

import csv
import glob
import importlib.util
import io
import json
import math
import os
import re
import statistics
from pathlib import Path
from typing import Any, Iterable, Optional

DEFAULT_ROOT = Path(os.environ.get("FIRE_ROOT") or "/root/sarkhati-final-chanse")
DEFAULT_GATE = "08:45:00"
ZONE_MS = 1500
STAMP_LIMIT_MS = 5000
REJECTED = ("11000", "1003")
ACCT_RE = re.compile(r"^A[1-9][0-9]?$")
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9._\-]+(?:\.[A-Za-z0-9._\-]*)?")
BEARER_RE = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._\-+=/]+)")

_ft = None
_secret_cache: dict[str, list[str]] = {}
_PKG_ROOT = Path(__file__).resolve().parents[2]


def default_root(root: Optional[os.PathLike | str] = None) -> Path:
    return Path(root) if root is not None else DEFAULT_ROOT


def _fire_time():
    """Load scripts/fire-time.py read-only (tod_ms / gate_epoch_ms)."""
    global _ft
    if _ft is not None:
        return _ft
    path = _PKG_ROOT / "scripts" / "fire-time.py"
    if not path.is_file():
        path = DEFAULT_ROOT / "scripts" / "fire-time.py"
    spec = importlib.util.spec_from_file_location("mcp_logs_fire_time", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    _ft = mod
    return _ft


def _acct_key(name: str) -> tuple:
    m = re.fullmatch(r"A(\d+)", name or "")
    return (0, int(m.group(1))) if m else (1, name or "")


def _acct_from_path(path: Path) -> str:
    parent = path.parent.name
    if ACCT_RE.fullmatch(parent):
        return parent
    return ""


# Single-symbol reports have no `legs` array and no per-shot `leg`. Those rows
# keep leg=None so they stay distinct from leg 0 of a multi-leg report. isin
# and symbol then come from the shot, else size, else the log argv (--isin /
# --symbol), which is the plan that process was started with.
_ISIN_FLAG_RE = re.compile(r"--isin\s+(\S+)")
_SYMBOL_FLAG_RE = re.compile(r"--symbol\s+(\S+)")
_LINE_ISIN_RE = re.compile(r"(?:^|\s)isin=(\S+)")
_LINE_SYMBOL_RE = re.compile(r"(?:^|\s)symbol=(\S+)")


def _opt_str(value: Any) -> Optional[str]:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _leg_num(value: Any) -> Optional[int]:
    """Integer leg, or None when the report did not record one."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _report_legs(report: Optional[dict]) -> list[dict]:
    if not isinstance(report, dict):
        return []
    legs = report.get("legs")
    if not isinstance(legs, list):
        return []
    return [leg for leg in legs if isinstance(leg, dict)]


def _legs_by_num(report: Optional[dict]) -> dict[int, dict]:
    found: dict[int, dict] = {}
    for leg in _report_legs(report):
        number = _leg_num(leg.get("leg"))
        if number is not None and number not in found:
            found[number] = leg
    return found


def _size_identity(report: Optional[dict]) -> tuple[Optional[str], Optional[str]]:
    size = report.get("size") if isinstance(report, dict) and isinstance(report.get("size"), dict) else {}
    return _opt_str(size.get("isin")), _opt_str(size.get("symbol"))


def _argv_identity(text: str) -> tuple[Optional[str], Optional[str]]:
    isin = symbol = None
    match = _ISIN_FLAG_RE.search(text or "")
    if match:
        isin = match.group(1)
    match = _SYMBOL_FLAG_RE.search(text or "")
    if match:
        symbol = match.group(1)
    return isin, symbol


def _fill_identity(
    isin: Optional[str],
    symbol: Optional[str],
    report: Optional[dict],
    header: Optional[dict],
) -> tuple[Optional[str], Optional[str]]:
    size_isin, size_symbol = _size_identity(report)
    isin = isin or size_isin
    symbol = symbol or size_symbol
    if header:
        isin = isin or _opt_str(header.get("isin"))
        symbol = symbol or _opt_str(header.get("symbol"))
    return isin, symbol


def _shot_identity(shot: dict, report: Optional[dict], header: Optional[dict] = None) -> tuple[Optional[int], Optional[str], Optional[str]]:
    """(leg, isin, symbol). leg is None on a single-symbol shot."""
    leg = _leg_num(shot.get("leg"))
    isin = _opt_str(shot.get("isin"))
    symbol = _opt_str(shot.get("symbol"))
    rec = _legs_by_num(report).get(leg) if leg is not None else None
    if rec:
        isin = isin or _opt_str(rec.get("isin"))
        symbol = symbol or _opt_str(rec.get("symbol"))
    return (leg, *_fill_identity(isin, symbol, report, header))


def _log_beside(path: Path) -> Optional[Path]:
    """reports/<slot>/fire-<date>.json -> logs/<slot>/fire-<date>.log, when that file exists."""
    try:
        root = path.parent.parent.parent
        log = root / "logs" / path.parent.name / (path.stem + ".log")
    except (OSError, ValueError):
        return None
    return log if log.is_file() else None


def _header_for_report(path: Path) -> dict:
    return _read_header(_log_beside(path))


def _norm_token(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _match_instrument(row: dict, isin: Optional[str], symbol: Optional[str]) -> bool:
    if isin is not None and (row.get("isin") or "") != isin:
        return False
    if symbol is not None and (row.get("symbol") or "") != symbol:
        return False
    return True


def _norm_accounts(accounts: Optional[Iterable[str]]) -> Optional[set[str]]:
    if accounts is None:
        return None
    return {a.strip() for a in accounts if a and str(a).strip()}


def _load_json(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _iter_report_paths(root: Path, date: str) -> list[Path]:
    names = glob.glob(str(root / "reports" / f"fire-{date}.json"))
    names += glob.glob(str(root / "reports" / "A*" / f"fire-{date}.json"))
    # Prefer exact .json over .json* backups; keep stable account order.
    paths = [Path(n) for n in names if n.endswith(".json") and not n.endswith(".jsonl")]
    return sorted(paths, key=lambda p: (_acct_key(_acct_from_path(p) or p.name), str(p)))


def _best_rank(sits: Iterable[dict]) -> Optional[int]:
    ranks = []
    for sit in sits:
        if not isinstance(sit, dict):
            continue
        rank = sit.get("rank")
        if isinstance(rank, (int, float)) and not isinstance(rank, bool):
            ranks.append(int(rank))
    return min(ranks) if ranks else None


def _best_sit_rank(report: dict) -> Optional[int]:
    return _best_rank(s for s in (report.get("sits") or []) if isinstance(s, dict))


def _history_path(root: Path, date: str) -> Path:
    return root / "logs" / f"oms-history-{date}.jsonl"


def _read_history(root: Path, date: str) -> dict[str, dict]:
    path = _history_path(root, date)
    rows: dict[str, dict] = {}
    if not path.is_file():
        return rows
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return rows
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        oid = row.get("order_id")
        if oid:
            rows[oid] = row
    return rows


def _day_shots(root: Path, date: str, gate_ms: int) -> list[dict]:
    """Every shot of that day in reports/, with send/answer relative to gate (oms-history day_shots)."""
    ft = _fire_time()
    gate = ft.gate_epoch_ms(date, gate_ms)
    shots, seen = [], set()
    for path in _iter_report_paths(root, date):
        report = _load_json(path)
        if not report:
            continue
        for shot in report.get("shots") or []:
            if not isinstance(shot, dict):
                continue
            sent = shot.get("sent_local_ms") or shot.get("sent_ms")
            answered = shot.get("response_local_ms") or shot.get("response_ms")
            order_id = shot.get("order_id")
            leg, isin, symbol = _shot_identity(shot, report, None)
            # Single-symbol shots still dedupe by order id alone. A second leg
            # that reused an order id (or a different ISIN) is a different shot.
            if leg is None and not isin:
                seen_key = order_id
            else:
                seen_key = (order_id, leg, isin)
            if sent is None or not order_id or seen_key in seen:
                continue
            seen.add(seen_key)
            row = {
                "order_id": order_id,
                "index": shot.get("index"),
                "class": shot.get("class"),
                "sent_rel": sent - gate,
                "resp_rel": None if answered is None else answered - gate,
                "raw": report.get("raw_offset_ms"),
                "acct_from_path": _acct_from_path(path),
                "leg": leg,
            }
            if isin:
                row["isin"] = isin
            if symbol:
                row["symbol"] = symbol
            shots.append(row)
    return shots


def _joined(root: Path, date: str, gate_ms: int) -> list[dict]:
    history = _read_history(root, date)
    rows = []
    for shot in _day_shots(root, date, gate_ms):
        order = history.get(shot["order_id"])
        if not order:
            continue
        # History is one row per order id. When the shot names an ISIN, do not
        # attach a history row for a different instrument.
        shot_isin = shot.get("isin")
        order_isin = order.get("isin")
        if shot_isin and order_isin and shot_isin != order_isin:
            continue
        merged = {**order, **shot}
        if not merged.get("isin"):
            merged["isin"] = order_isin
        if not merged.get("symbol"):
            merged["symbol"] = shot.get("symbol")
        rows.append(merged)
    return sorted(rows, key=lambda r: (r["sent_rel"], r.get("leg") if isinstance(r.get("leg"), int) else -1))


def _result_word(error: str) -> str:
    if not error:
        return "accepted"
    if error in REJECTED:
        return "rejected " + error
    return "error " + error


def _gate_bracket(orders: Iterable[dict]) -> tuple[Optional[float], Optional[float], int]:
    near = [o for o in orders if o.get("side") == 0 and abs(o.get("create_rel_ms", 1e9)) <= ZONE_MS]
    rejected = [o["create_rel_ms"] for o in near if o.get("error") in REJECTED]
    accepted = [o["create_rel_ms"] for o in near if not o.get("error")]
    return (
        max(rejected) if rejected else None,
        min(accepted) if accepted else None,
        len(near),
    )


def _secret_replacements(root: Path) -> list[str]:
    """BROKER_USER / BROKER_PASS values from .env (never returned to callers)."""
    key = str(Path(root).resolve())
    if key in _secret_cache:
        return _secret_cache[key]
    values: list[str] = []
    env_path = Path(root) / ".env"
    if env_path.is_file():
        try:
            for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, val = line.partition("=")
                name = name.strip()
                if not (name == "BROKER_USER" or name == "BROKER_PASS"
                        or name.startswith("BROKER_USER_") or name.startswith("BROKER_PASS_")):
                    continue
                val = val.strip().strip("'").strip('"')
                if val:
                    values.append(val)
        except OSError:
            pass
    # Longest first so overlapping secrets redact fully.
    values.sort(key=len, reverse=True)
    _secret_cache[key] = values
    return values


def _redact_line(line: str, root: Path) -> str:
    out = JWT_RE.sub("[REDACTED_JWT]", line)
    out = BEARER_RE.sub(r"\1[REDACTED_BEARER]", out)
    for secret in _secret_replacements(root):
        if secret and secret in out:
            out = out.replace(secret, "[REDACTED]")
    return out


def _oms_clock_row(obj: dict) -> dict:
    accounts = obj.get("candidates")
    if not accounts and isinstance(obj.get("per_account"), dict):
        accounts = sorted(obj["per_account"].keys(), key=_acct_key)
    return {
        "measured_at": obj.get("measured_at"),
        "offset_ms": obj.get("offset_ms"),
        "bound_ms": obj.get("bound_ms"),
        "spread_ms": obj.get("spread_ms"),
        "rtt_min_ms": obj.get("rtt_min_ms"),
        "tcp_rtt_ms": obj.get("tcp_rtt_ms"),
        "ok": obj.get("ok"),
        "reason": obj.get("reason"),
        "accounts": accounts,
    }


# --------------------------------------------------------------------------- sources


def list_sources(root: Optional[os.PathLike | str] = None, since: Optional[str] = None) -> list[dict]:
    """Scan reports/ and logs/ for per-day source availability."""
    root = default_root(root)
    by_date: dict[str, dict] = {}

    def ensure(date: str) -> dict:
        row = by_date.get(date)
        if row is None:
            row = {
                "date": date,
                "reports": False,
                "oms_history": False,
                "fire_logs": False,
                "oms_clock": False,
                "clock": False,
            }
            by_date[date] = row
        return row

    for path in glob.glob(str(root / "reports" / "A*" / "fire-*.json")) + glob.glob(str(root / "reports" / "fire-*.json")):
        m = DATE_RE.search(Path(path).name)
        if m:
            ensure(m.group(1))["reports"] = True

    for path in glob.glob(str(root / "logs" / "oms-history-*.jsonl")):
        m = DATE_RE.search(Path(path).name)
        if m:
            ensure(m.group(1))["oms_history"] = True

    for path in glob.glob(str(root / "logs" / "A*" / "fire-*.log")) + glob.glob(str(root / "logs" / "fire-*.log")):
        m = DATE_RE.search(Path(path).name)
        if m:
            ensure(m.group(1))["fire_logs"] = True

    # Current measure applies to its measured_at date; dated logs mark that day.
    clock_json = root / "logs" / "oms-clock.json"
    if clock_json.is_file():
        obj = _load_json(clock_json) or {}
        measured = str(obj.get("measured_at") or "")
        if measured[:10]:
            ensure(measured[:10])["oms_clock"] = True
    for path in glob.glob(str(root / "logs" / "oms-clock-*.log")):
        m = DATE_RE.search(Path(path).name)
        if m:
            ensure(m.group(1))["oms_clock"] = True

    for path in glob.glob(str(root / "logs" / "clock-*.log")):
        m = DATE_RE.search(Path(path).name)
        if m:
            ensure(m.group(1))["clock"] = True

    rows = sorted(by_date.values(), key=lambda r: r["date"])
    if since:
        rows = [r for r in rows if r["date"] >= since]
    return rows


# --------------------------------------------------------------------------- fire reports


def _summary_base(acct: str, report: dict, drive: dict) -> dict:
    return {
        "acct": acct,
        "outcome": report.get("outcome"),
        "ok_count": report.get("ok_count"),
        "missed": drive.get("missed"),
        "raw_offset_ms": report.get("raw_offset_ms"),
        "plan_offset_ms": report.get("plan_offset_ms"),
        "plan_offset_measured_at": report.get("plan_offset_measured_at"),
        "rank": _best_sit_rank(report),
        "sits_n": len(report.get("sits") or []),
        "shots_n": len(report.get("shots") or []),
        "stop_reason": report.get("stop_reason"),
    }


def _summary_identity(report: dict, header: dict, leg: Optional[int], rec: Optional[dict]) -> tuple[Optional[str], Optional[str], Any, Any]:
    isin = _opt_str(rec.get("isin")) if rec else None
    symbol = _opt_str(rec.get("symbol")) if rec else None
    isin, symbol = _fill_identity(isin, symbol, report, header)
    qty = rec.get("qty") if rec and "qty" in rec else None
    if qty is None and not _report_legs(report):
        size = report.get("size") if isinstance(report.get("size"), dict) else {}
        qty = size.get("qty_each")
    dropped = rec.get("dropped_reason") if rec else None
    return isin, symbol, qty, dropped


def fire_summary(
    root: Optional[os.PathLike | str] = None,
    date: Optional[str] = None,
    accounts: Optional[Iterable[str]] = None,
    isin: Optional[str] = None,
    symbol: Optional[str] = None,
) -> list[dict]:
    """One row per account, or one row per leg when that report has several legs.

    Single-symbol reports (no ``legs``) keep the historical columns and add
    ``leg`` (null), ``isin``, ``symbol``, ``qty`` (``size.qty_each``), and
    ``dropped_reason`` (null). A report with several ``legs`` emits one row per
    leg, including a dropped leg that sent nothing. ``outcome``, ``ok_count``,
    ``stop_reason``, ``qty``, ``dropped_reason``, ``rank``, ``sits_n``, and
    ``shots_n`` are that leg's. Offset and ``missed`` stay process-level.
    """
    root = default_root(root)
    if not date:
        raise ValueError("date is required (YYYY-MM-DD)")
    want = _norm_accounts(accounts)
    want_isin = _norm_token(isin)
    want_symbol = _norm_token(symbol)
    rows = []
    for path in _iter_report_paths(root, date):
        acct = _acct_from_path(path) or Path(path).stem
        if want is not None and acct not in want:
            continue
        report = _load_json(path)
        if not report:
            continue
        drive = report.get("drive") if isinstance(report.get("drive"), dict) else {}
        shots = [s for s in (report.get("shots") or []) if isinstance(s, dict)]
        sits = [s for s in (report.get("sits") or []) if isinstance(s, dict)]
        legs = _report_legs(report)
        header = _header_for_report(path) if not legs or any(not _opt_str(leg.get("isin")) for leg in legs) else {}
        several = len(legs) > 1
        if not several:
            base = _summary_base(acct, report, drive)
            rec = legs[0] if len(legs) == 1 else None
            leg = _leg_num(rec.get("leg")) if rec else None
            isin_v, symbol_v, qty, dropped = _summary_identity(report, header, leg, rec)
            if len(legs) == 1 and rec:
                # One explicit leg: keep the process totals (they are that leg)
                # and attach the leg's own qty / dropped reason.
                if "qty" in rec:
                    qty = rec.get("qty")
                dropped = rec.get("dropped_reason")
            base.update({
                "leg": leg,
                "isin": isin_v,
                "symbol": symbol_v,
                "qty": qty,
                "dropped_reason": dropped,
            })
            rows.append(base)
            continue
        for rec in sorted(legs, key=lambda leg: _leg_num(leg.get("leg")) if _leg_num(leg.get("leg")) is not None else 10 ** 9):
            leg = _leg_num(rec.get("leg"))
            leg_shots = [s for s in shots if _leg_num(s.get("leg")) == leg]
            leg_sits = [s for s in sits if _leg_num(s.get("leg")) == leg]
            isin_v, symbol_v, qty, dropped = _summary_identity(report, header, leg, rec)
            rows.append({
                "acct": acct,
                "leg": leg,
                "isin": isin_v,
                "symbol": symbol_v,
                "outcome": rec.get("outcome"),
                "qty": qty if "qty" in rec else qty,
                "dropped_reason": dropped,
                "ok_count": rec.get("ok_count"),
                "missed": drive.get("missed"),
                "raw_offset_ms": report.get("raw_offset_ms"),
                "plan_offset_ms": report.get("plan_offset_ms"),
                "plan_offset_measured_at": report.get("plan_offset_measured_at"),
                "rank": _best_rank(leg_sits),
                "sits_n": len(leg_sits),
                "shots_n": len(leg_shots),
                "stop_reason": rec.get("stop_reason") if "stop_reason" in rec else report.get("stop_reason"),
            })
    if want_isin is not None or want_symbol is not None:
        rows = [r for r in rows if _match_instrument(r, want_isin, want_symbol)]
    return sorted(rows, key=lambda r: (
        _acct_key(r["acct"]),
        r["leg"] if isinstance(r.get("leg"), int) else -1,
        r.get("isin") or "",
    ))


def fire_shots(
    root: Optional[os.PathLike | str] = None,
    date: Optional[str] = None,
    accounts: Optional[Iterable[str]] = None,
    shot: Optional[int] = None,
    isin: Optional[str] = None,
    symbol: Optional[str] = None,
) -> list[dict]:
    """Flatten shots[] from each fire report for the date.

    Shots that share an index on different legs stay separate rows. ``leg`` is
    null on a single-symbol report. Optional ``isin`` / ``symbol`` keep only
    matching rows.
    """
    root = default_root(root)
    if not date:
        raise ValueError("date is required (YYYY-MM-DD)")
    want = _norm_accounts(accounts)
    want_isin = _norm_token(isin)
    want_symbol = _norm_token(symbol)
    rows = []
    for path in _iter_report_paths(root, date):
        acct = _acct_from_path(path) or Path(path).stem
        if want is not None and acct not in want:
            continue
        report = _load_json(path)
        if not report:
            continue
        header = _header_for_report(path)
        for s in report.get("shots") or []:
            if not isinstance(s, dict):
                continue
            idx = s.get("index")
            if shot is not None and idx != shot:
                continue
            scheduled = s.get("scheduled_ms")
            sent = s.get("sent_ms")
            late_us = None
            if isinstance(scheduled, (int, float)) and isinstance(sent, (int, float)):
                late_us = int(round((sent - scheduled) * 1000))
            leg, isin_v, symbol_v = _shot_identity(s, report, header)
            rows.append({
                "acct": acct,
                "leg": leg,
                "isin": isin_v,
                "symbol": symbol_v,
                "shot": idx,
                "class": s.get("class"),
                "conn_id": s.get("conn_id"),
                "scheduled_ms": scheduled,
                "sent_ms": sent,
                "response_ms": s.get("response_ms"),
                "late_us": late_us,
                "order_id": s.get("order_id"),
                "http_status": s.get("http_status"),
            })
    if want_isin is not None or want_symbol is not None:
        rows = [r for r in rows if _match_instrument(r, want_isin, want_symbol)]
    return sorted(rows, key=lambda r: (
        _acct_key(r["acct"]),
        r["shot"] if isinstance(r.get("shot"), int) else -1,
        r["leg"] if isinstance(r.get("leg"), int) else -1,
        r.get("isin") or "",
    ))


# --------------------------------------------------------------------------- OMS history


def oms_shots(
    root: Optional[os.PathLike | str] = None,
    date: Optional[str] = None,
    gate: str = DEFAULT_GATE,
    isin: Optional[str] = None,
    symbol: Optional[str] = None,
) -> list[dict]:
    """Join oms-history with report shots (oms-history.py report), near-gate only.

    Returns empty list if the history file is missing (never pulls from broker).
    Two shots of one account on different ISINs are both kept. ``isin`` falls
    back to the history row when the shot has none. ``leg`` is null for a
    single-symbol shot. Optional ``isin`` / ``symbol`` filter the joined rows.
    """
    root = default_root(root)
    if not date:
        raise ValueError("date is required (YYYY-MM-DD)")
    if not _history_path(root, date).is_file():
        return []
    ft = _fire_time()
    gate_ms = ft.tod_ms(gate)
    want_isin = _norm_token(isin)
    want_symbol = _norm_token(symbol)
    out = []
    for r in _joined(root, date, gate_ms):
        if abs(r["sent_rel"]) > ZONE_MS:
            continue
        create = r.get("create_rel_ms")
        if create is not None and abs(create - r["sent_rel"]) > STAMP_LIMIT_MS:
            create = None
        wait = None if create is None else round(create - r["sent_rel"], 4)
        back = None if create is None or r.get("resp_rel") is None else round(r["resp_rel"] - create, 4)
        out.append({
            "acct": r.get("acct"),
            "leg": r.get("leg"),
            "isin": r.get("isin"),
            "symbol": r.get("symbol"),
            "shot": r.get("index"),
            "sent": r.get("sent_rel"),
            "create": create,
            "answer": r.get("resp_rel"),
            "wait": wait,
            "back": back,
            "result": _result_word(r.get("error") or ""),
            "part": r.get("partition"),
        })
    if want_isin is not None or want_symbol is not None:
        out = [r for r in out if _match_instrument(r, want_isin, want_symbol)]
    return out


def oms_gate(
    root: Optional[os.PathLike | str] = None,
    date: Optional[str] = None,
    since: Optional[str] = None,
    isin: Optional[str] = None,
) -> list[dict]:
    """Per day (and isin): latest rejected / earliest accepted create_rel_ms near gate."""
    root = default_root(root)
    if date:
        dates = [date]
    else:
        dates = []
        for path in sorted(glob.glob(str(root / "logs" / "oms-history-*.jsonl"))):
            m = DATE_RE.search(Path(path).name)
            if not m:
                continue
            d = m.group(1)
            if since and d < since:
                continue
            dates.append(d)

    want_isin = _norm_token(isin)
    rows = []
    for d in dates:
        history = _read_history(root, d)
        if not history:
            continue
        by_symbol: dict[str, list] = {}
        for order in history.values():
            order_isin = order.get("isin") or ""
            if want_isin is not None and order_isin != want_isin:
                continue
            by_symbol.setdefault(order_isin, []).append(order)
        for isin, orders in sorted(by_symbol.items()):
            last_rejected, first_accepted, near = _gate_bracket(orders)
            if not near or (last_rejected is None and first_accepted is None):
                continue
            rows.append({
                "date": d,
                "isin": isin or None,
                "latest_rejected": last_rejected,
                "earliest_accepted": first_accepted,
                "n_near": near,
            })
    return rows


# --------------------------------------------------------------------------- OMS clock


def oms_clock(root: Optional[os.PathLike | str] = None, date: Optional[str] = None) -> list[dict]:
    """Read oms-clock.json and/or oms-clock-{date}.log lines."""
    root = default_root(root)
    rows: list[dict] = []
    seen_at: set[str] = set()

    def add(obj: Optional[dict]) -> None:
        if not obj:
            return
        row = _oms_clock_row(obj)
        key = str(row.get("measured_at") or "") + "|" + str(row.get("offset_ms"))
        if key in seen_at:
            return
        seen_at.add(key)
        rows.append(row)

    clock_json = root / "logs" / "oms-clock.json"
    if date is None:
        if clock_json.is_file():
            add(_load_json(clock_json))
        return rows

    log_path = root / "logs" / f"oms-clock-{date}.log"
    if log_path.is_file():
        try:
            for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    add(json.loads(line))
                except ValueError:
                    continue
        except OSError:
            pass

    if clock_json.is_file():
        obj = _load_json(clock_json)
        if obj and str(obj.get("measured_at") or "").startswith(date):
            add(obj)
    return rows


# --------------------------------------------------------------------------- fire logs grep


def _line_matches_instrument(line: str, file_isin: Optional[str], file_symbol: Optional[str],
                             isin: Optional[str], symbol: Optional[str]) -> bool:
    """True when a log line belongs to the requested instrument.

    An explicit ``isin=`` / ``symbol=`` (or ``--isin`` / ``--symbol``) on the
    line decides. A line with neither token belongs to the process argv
    instrument, which is how single-symbol logs are filtered.
    """
    line_isin = None
    line_symbol = None
    match = _LINE_ISIN_RE.search(line)
    if match:
        line_isin = match.group(1)
    else:
        match = _ISIN_FLAG_RE.search(line)
        if match:
            line_isin = match.group(1)
    match = _LINE_SYMBOL_RE.search(line)
    if match:
        line_symbol = match.group(1)
    else:
        match = _SYMBOL_FLAG_RE.search(line)
        if match:
            line_symbol = match.group(1)
    got_isin = line_isin if line_isin is not None else file_isin
    got_symbol = line_symbol if line_symbol is not None else file_symbol
    if isin is not None and (got_isin or "") != isin:
        return False
    if symbol is not None and (got_symbol or "") != symbol:
        return False
    return True


def fire_log_grep(
    root: Optional[os.PathLike | str] = None,
    date: Optional[str] = None,
    pattern: Optional[str] = None,
    accounts: Optional[Iterable[str]] = None,
    limit: int = 200,
    isin: Optional[str] = None,
    symbol: Optional[str] = None,
) -> list[dict]:
    """Grep logs/A*/fire-{date}.log (and logs/fire-{date}.log); secrets redacted.

    Optional ``isin`` / ``symbol`` keep lines for that instrument. Lines
    without an instrument token use the process ``--isin`` / ``--symbol``.
    """
    root = default_root(root)
    if not date:
        raise ValueError("date is required (YYYY-MM-DD)")
    if pattern is None or pattern == "":
        raise ValueError("pattern is required")
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise ValueError(f"invalid pattern: {e}") from e

    want = _norm_accounts(accounts)
    want_isin = _norm_token(isin)
    want_symbol = _norm_token(symbol)
    limit = max(0, int(limit))
    paths: list[tuple[str, Path]] = []
    for path in sorted(glob.glob(str(root / "logs" / "A*" / f"fire-{date}.log")), key=lambda p: _acct_key(Path(p).parent.name)):
        acct = Path(path).parent.name
        if want is not None and acct not in want:
            continue
        paths.append((acct, Path(path)))
    top = root / "logs" / f"fire-{date}.log"
    if top.is_file() and (want is None or "" in want or "root" in want):
        paths.append(("", top))

    rows = []
    filtering = want_isin is not None or want_symbol is not None
    for acct, path in paths:
        if len(rows) >= limit:
            break
        try:
            with path.open(encoding="utf-8", errors="replace") as fh:
                file_isin = file_symbol = None
                if filtering:
                    # The argv line is the first line; read it without consuming
                    # the rest of the iteration by peeking the whole text only
                    # when a filter is set.
                    fh.close()
                    text = path.read_text(encoding="utf-8", errors="replace")
                    file_isin, file_symbol = _argv_identity(text)
                    lines = text.splitlines()
                    iterator = enumerate(lines, 1)
                else:
                    iterator = enumerate(fh, 1)
                for line_no, line in iterator:
                    if not rx.search(line):
                        continue
                    if filtering and not _line_matches_instrument(
                        line, file_isin, file_symbol, want_isin, want_symbol
                    ):
                        continue
                    rows.append({
                        "acct": acct or None,
                        "line_no": line_no,
                        "line": _redact_line(line.rstrip("\n"), root),
                    })
                    if len(rows) >= limit:
                        break
        except OSError:
            continue
    return rows


# --------------------------------------------------------------------------- shot / day parameters
#
# Broker clock follows scripts/fire-time.py load_days: a local epoch is on the
# broker clock at (epoch - gate_epoch_ms) + raw_offset_ms. The engine runs with
# --offset-ms 0, so sent_ms is still the local clock and the measured raw offset
# has to be added back. plan_offset_ms is the earlier launcher stamp baked into
# burst-start; it is recorded and used only when a run has no raw offset.
# OMS create_datetime is already a +03:30 broker wall time (oms-history.create_rel_ms).

GATE_TOD = "08:45:00"
PROD_LO_TOD = "08:40:00"
PROD_HI_TOD = "08:50:00"
LAST_REJECT_WINDOW_MS = 60.0  # fire-time learn: "answer to the last rejected shots"
SUCCESS_RANK_LT = 500
_SLOT_RE = re.compile(r"^A[1-9][0-9]?(?:-[A-Za-z0-9_-]+)?$")
_RUN_RE = re.compile(r"^fire-(\d{4}-\d{2}-\d{2})(?:-\d+)?\.(json|log)$")
_CORE_RE = re.compile(r"(?:^|\s)core=(\S+)")
_IO_RE = re.compile(r"(?:^|\s)io_core=(\S+)")
_PACK_RE = re.compile(r"(?:^|\s)pack=(\S+)")
_BURST_FLAG_RE = re.compile(r"--burst-start\s+(\S+)")
_READ_DELAY_RE = re.compile(r"--read-delay-ms\s+(\S+)")
_BURST_LINE_RE = re.compile(r"^burst_start\s+(\d{2}:\d{2}:\d{2}(?:\.\d+)?)")
_ENGINE_RE = re.compile(r"^engine_build=(\S+)")
_CLOCK_RAW_RE = re.compile(r"\braw=([+-]?\d+(?:\.\d+)?)ms")
_TOD_RE = re.compile(r"(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?")
_KNOWN_CLASSES = ("11000", "ok", "missed", "post-sit", "13021", "unknown", "held")
_LAG_BINS = ("before", "0_10", "10_50", "50_150", "150")

# scope, name, unit, one-line definition. Row builders emit these names in order.
_PARAMS: list[tuple[str, str, str, str]] = [
    ("shot", "date", "date", "Session date (YYYY-MM-DD, Tehran) taken from the fire-YYYY-MM-DD file name."),
    ("shot", "account", "id", "Account id A<N>. A directory A<N>-AB is reported as account A<N>."),
    ("shot", "slot", "id", "Report/log directory name, A<N> or A<N>-AB, so the AB layout stays distinguishable."),
    ("shot", "leg", "index", "0-based leg on a multi-leg report (legs[] / --leg). Null on a single-symbol report, which has no legs array and no per-shot leg. Not the same as leg 0."),
    ("shot", "isin", "text", "Instrument ISIN. From the shot, else that leg's legs[] row, else size.isin, else the log argv --isin. Null when none of those recorded one."),
    ("shot", "symbol", "text", "Symbol token beside isin, from the same sources (shot, legs[], size.symbol, log argv --symbol)."),
    ("shot", "run", "text", "File stem: fire-<date> or fire-<date>-HHMM for an extra run the same day."),
    ("shot", "source", "text", "report when the row comes from reports/...json; log when only the JSON embedded in the fire log was available."),
    ("shot", "shot", "index", "Shot index 0..3 inside that run. On a multi-leg report this is the deadline rung: legs share an index and are kept apart by leg."),
    ("shot", "class", "text", "Engine class: 11000 (rejected, group closed), ok (accepted sit), missed (never sent), post-sit, 13021, unknown, or held (multi-leg rung skipped, nothing sent). Other classes such as 7002, saturated, and transport are kept as text and counted in n_other."),
    ("shot", "order_id", "id", "Broker order id as stored on the report, passed through like fire_shots. JWTs, bearer tokens, and broker passwords are redacted."),
    ("shot", "scheduled_ms", "epoch ms", "Local epoch millisecond the shot was scheduled. Null when the engine did not record it."),
    ("shot", "scheduled_tod", "HH:MM:SS.mmm", "scheduled_ms as Tehran wall time (UTC+3:30), the same clock fire-time.tod_text uses."),
    ("shot", "sent_ms", "epoch ms", "Local epoch millisecond the request left the engine. Null for a missed shot that was never sent."),
    ("shot", "sent_tod", "HH:MM:SS.mmm", "sent_ms as Tehran wall time."),
    ("shot", "response_ms", "epoch ms", "Local epoch millisecond the broker answer was received. Null when there is no answer."),
    ("shot", "response_tod", "HH:MM:SS.mmm", "response_ms as Tehran wall time."),
    ("shot", "flush_ms", "ms", "sent_ms - scheduled_ms. Positive when the send left after its scheduled time."),
    ("shot", "late_us", "us", "Per-shot late_us written by new engine builds. Null when the report has no late_us field (not computed from flush)."),
    ("shot", "miss_branch", "text", "Per-shot miss_branch written by new engine builds. Null when the field is absent."),
    ("shot", "rt_ms", "ms", "response_ms - sent_ms. Answer latency. For a 11000 this is the broker pipeline wait observed at that send."),
    ("shot", "plan_offset_ms", "ms", "Launcher oms-clock offset baked into burst-start (broker minus local; negative means the broker clock is behind). Not added into sent_gate_ms."),
    ("shot", "plan_offset_measured_at", "timestamp", "When plan_offset_ms was measured, as written on the report."),
    ("shot", "raw_offset_ms", "ms", "Engine CLOCK-barrage raw offset for this run, milliseconds, same sign as plan_offset_ms. This is the offset added to local time."),
    ("shot", "sent_gate_ms", "ms", "Send time on the broker clock relative to 08:45:00.000. Negative is before the gate. (sent_ms - gate_epoch_ms) + raw_offset_ms, or plan_offset_ms when raw is missing. gate_epoch_ms is fire-time.gate_epoch_ms(date, 08:45:00) in Asia/Tehran."),
    ("shot", "create_gate_ms", "ms", "OMS create time relative to 08:45:00.000 on the broker clock. Class ok only. Parsed from oms_create_datetime (+03:30, already broker time), else oms_create_us, else oms-history when that stamp is within STAMP_LIMIT_MS of the local send. Null for rejects and when no stamp exists."),
    ("shot", "wait_ms", "ms", "create_gate_ms - sent_gate_ms. Broker-clock pipeline wait of an accepted order (OMS create minus broker-clock send)."),
    ("shot", "rank", "rank", "Queue place read about 30 s after the burst. 0 means the read captured no place, not first place. Null when the shot has no sit."),
    ("shot", "rank_early", "rank", "First rank read. 0 means that read captured no place."),
    ("shot", "volume_ahead", "shares", "Share volume ahead of the order at the rank read."),
    ("shot", "qty", "shares", "Order quantity on the sit."),
    ("shot", "rank_captured", "bool", "True when rank > 0."),
    ("shot", "success", "bool", "True when 0 < rank < 500."),
    ("shot", "is_first_sit_of_account", "bool", "True for the earliest class-ok shot of that account and ISIN on that date in this result, ordered by sent_ms, then shot index, then leg. A single-symbol row has a null ISIN, so this is still the earliest ok of the account."),
    ("shot", "core", "text", "Launcher scheduler core from the log header (core=)."),
    ("shot", "io_core", "text", "Launcher io_core from the log header."),
    ("shot", "pack", "text", "Launcher pack mode from the log header (for example shared_io)."),
    ("shot", "burst_start", "HH:MM:SS.mmm", "Burst start in Tehran time from the log (resolved burst_start line, else --burst-start)."),
    ("shot", "read_delay_ms", "ms", "Launcher --read-delay-ms."),
    ("shot", "engine_build", "text", "engine_build from the report, else from the log header."),
    ("shot", "late_limit_us", "us", "drive.late_limit_us on new builds. Null when the report has no such field."),
    ("shot", "sent_late", "text", "drive.sent_late on new builds. Null when absent."),
    ("shot", "enter_ahead_us", "us", "drive.enter_ahead_us on new builds. Null when absent."),
    ("shot", "scheduler_policy", "text", "drive.scheduler_policy on new builds. Null when absent."),
    ("shot", "pump", "text", "drive.pump on new builds. Null when absent."),
    ("shot", "io_cpus", "list", "drive.io_cpus on new builds. Null when absent."),
    ("day", "date", "date", "Session date (YYYY-MM-DD, Tehran). One row per date when every shot is single-symbol or one ISIN. One row per ISIN when a report that day has several legs."),
    ("day", "isin", "text", "ISIN of this row. When a day has several legs, one row per ISIN and this is that ISIN. On an unsplit day it is set only when every selected shot carries the same ISIN (often the log argv --isin); otherwise null."),
    ("day", "symbol", "text", "Symbol token beside isin, when every shot in the row shares one. Null on a mixed or single-symbol day that did not record one symbol."),
    ("day", "outcome", "text", "Per-leg outcome (sit, hard, stopped, window_end, dropped) when every shot in the row is that one leg. Null on a single-symbol day aggregate and when several legs or accounts are mixed."),
    ("day", "qty", "shares", "That leg's qty when outcome is per-leg. Null on a single-symbol day aggregate."),
    ("day", "dropped_reason", "text", "Why that leg was dropped, when the row is one dropped or partial leg. Null when the leg was not dropped or the row mixes instruments."),
    ("day", "n_accounts", "count", "Distinct account ids with at least one selected shot in this row."),
    ("day", "n_shots", "count", "Selected shot rows that day."),
    ("day", "n_11000", "count", "Shots with class 11000."),
    ("day", "n_ok", "count", "Shots with class ok."),
    ("day", "n_missed", "count", "Miss count: shots with class missed. Matches drive.missed on these reports."),
    ("day", "n_post_sit", "count", "Shots with class post-sit."),
    ("day", "n_13021", "count", "Shots with class 13021."),
    ("day", "n_unknown", "count", "Shots with class unknown."),
    ("day", "n_held", "count", "Shots with class held: a multi-leg rung skipped for that leg, nothing sent. Zero on single-symbol days."),
    ("day", "n_other", "count", "Shots whose class is none of 11000, ok, missed, post-sit, 13021, unknown, or held."),
    ("day", "last_reject_sent_gate_ms", "ms", "Latest class-11000 sent_gate_ms (broker clock, relative to 08:45:00.000)."),
    ("day", "first_ok_sent_gate_ms", "ms", "Earliest class-ok sent_gate_ms (broker clock, relative to 08:45:00.000)."),
    ("day", "n_inversions", "count", "Pairs (ok shot, 11000 shot) whose ok was sent earlier on the broker clock (ok sent_gate_ms < 11000 sent_gate_ms)."),
    ("day", "gate_open_lo_ms", "ms", "Latest class-11000 response on the broker clock, relative to 08:45:00.000: max of (response_ms - gate_epoch_ms) + the same offset used for sent_gate_ms. The group was still closed when that answer was received."),
    ("day", "gate_open_hi_ms", "ms", "Earliest class-ok create_gate_ms. The group was open by the time OMS stamped that order."),
    ("day", "gate_open_ms", "ms", "Midpoint (gate_open_lo_ms + gate_open_hi_ms) / 2, the point estimate of the open used by ideal_sent_gate_ms."),
    ("day", "boundary_sent_gate_ms", "ms", "Midpoint of last_reject_sent_gate_ms and first_ok_sent_gate_ms. The probe line is evaluated here. Negative when the earliest ok was sent before the latest 11000."),
    ("day", "boundary_wait_ms", "ms", "Median wait_ms of class-ok shots whose create_gate_ms is within fire-time CREATE_NEAR_MS (20 ms) of the earliest ok create. An even count averages the two central values. This is the wait subtracted in ideal_sent_gate_ms."),
    ("day", "boundary_reject_rt_ms", "ms", "Median rt_ms of class-11000 shots with sent_gate_ms within 60 ms of last_reject_sent_gate_ms (the window fire-time learn uses for the last rejected shots). An even count averages the two central values."),
    ("day", "probe_rt_slope", "ms/ms", "OLS slope of rt_ms versus sent_gate_ms over every class-11000 shot that has both. Milliseconds of answer latency per millisecond later on the broker clock."),
    ("day", "probe_rt_at_boundary_ms", "ms", "That fitted line evaluated at boundary_sent_gate_ms."),
    ("day", "probe_rt_n", "count", "Number of class-11000 shots in the probe fit."),
    ("day", "best_rank", "rank", "Smallest rank among shots with rank > 0. Null when no rank was captured."),
    ("day", "n_success", "count", "Shots with 0 < rank < 500."),
    ("day", "n_rank_captured", "count", "Shots with rank > 0. Rank 0 is not captured."),
    ("day", "ideal_sent_gate_ms", "ms", "Broker-clock send, relative to 08:45:00.000, that would have been created at gate_open_ms: gate_open_ms - boundary_wait_ms. Does not widen when sends are inverted; see n_inversions."),
    ("day", "ideal_uncertainty_ms", "ms", "Half the open bracket, abs(gate_open_hi_ms - gate_open_lo_ms) / 2. Moving the open inside the bracket moves the ideal send by the same amount."),
    ("day", "rank_lag_before_n", "count", "Captured ranks whose create lag (create_gate_ms - gate_open_lo_ms) is negative."),
    ("day", "rank_lag_before_median", "rank", "Median of those ranks. An even count averages the two central ranks, so the median need not equal an observed rank. Null when the count is 0."),
    ("day", "rank_lag_0_10_n", "count", "Captured ranks with create lag in [0, 10) ms after gate_open_lo_ms."),
    ("day", "rank_lag_0_10_median", "rank", "Median rank in that bin. Null when the count is 0."),
    ("day", "rank_lag_10_50_n", "count", "Captured ranks with create lag in [10, 50) ms."),
    ("day", "rank_lag_10_50_median", "rank", "Median rank in that bin. Null when the count is 0."),
    ("day", "rank_lag_50_150_n", "count", "Captured ranks with create lag in [50, 150) ms."),
    ("day", "rank_lag_50_150_median", "rank", "Median rank in that bin. Null when the count is 0."),
    ("day", "rank_lag_150_n", "count", "Captured ranks with create lag >= 150 ms."),
    ("day", "rank_lag_150_median", "rank", "Median rank in that bin. Null when the count is 0."),
    ("day", "plan_offset_ms", "ms", "Median plan_offset_ms across runs (each run once). An even count averages the two central values."),
    ("day", "raw_offset_ms", "ms", "Median raw_offset_ms across runs (even count averages the two central values). This is the day broker offset fire-time load_days stores as day['raw']."),
    ("day", "raw_offset_spread_ms", "ms", "max(raw_offset_ms) - min(raw_offset_ms) across runs. 0 when one run has a raw offset; null when none do. Per-shot sent_gate_ms uses each run's own raw, so accounts can disagree by this much."),
    ("day", "flush_ms_p50", "ms", "50th percentile of flush_ms over shots that were sent, linear between ranks at index (n-1)*0.50."),
    ("day", "flush_ms_p90", "ms", "90th percentile of flush_ms, same interpolation at (n-1)*0.90."),
]


def param_glossary() -> list[dict]:
    """Definitions of every shot_params and day_params column."""
    return [
        {"scope": scope, "name": name, "unit": unit, "definition": definition}
        for scope, name, unit, definition in _PARAMS
    ]


def _param_names(scope: str) -> list[str]:
    return [name for s, name, _, _ in _PARAMS if s == scope]


def _order_row(scope: str, row: dict) -> dict:
    names = _param_names(scope)
    missing = [name for name in names if name not in row]
    if missing:
        raise RuntimeError(f"{scope} row missing {missing}")
    return {name: row[name] for name in names}


def _as_bool(value: Any, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"", "default"}:
            return default
        if text in {"1", "true", "yes", "y"}:
            return True
        if text in {"0", "false", "no", "n"}:
            return False
    return bool(value)


def _require_date(name: str, value: Optional[str]) -> str:
    if value is None or str(value).strip() == "":
        raise ValueError(f"{name} is required (YYYY-MM-DD)")
    text = str(value).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError(f"{name} must be YYYY-MM-DD, got {value!r}")
    return text


def _optional_date(name: str, value: Optional[str]) -> Optional[str]:
    if value is None or str(value).strip() == "":
        return None
    return _require_date(name, value)


def _num(value: Any, nd: int = 4) -> Any:
    """Round a millisecond measurement. Whole numbers stay ints."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    rounded = round(number, nd)
    if abs(rounded - round(rounded)) <= 10 ** (-(nd + 2)):
        return int(round(rounded))
    return rounded


def _as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _as_epoch(value: Any) -> Optional[int | float]:
    number = _as_float(value)
    if number is None:
        return None
    if number.is_integer():
        return int(number)
    return number


def _as_count(value: Any) -> Any:
    number = _as_float(value)
    if number is None:
        return None
    if number.is_integer():
        return int(number)
    return _num(number)


def _median(values: Iterable[Any]) -> Any:
    xs = [v for v in values if v is not None]
    if not xs:
        return None
    return _num(statistics.median(xs))


def _percentile(values: Iterable[Any], p: float) -> Any:
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return None
    if len(xs) == 1:
        return _num(xs[0])
    k = (len(xs) - 1) * p
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return _num(xs[lo])
    return _num(xs[lo] * (hi - k) + xs[hi] * (k - lo))


def _ols(pairs: list[tuple[float, float]]) -> Optional[tuple[float, float]]:
    """Ordinary least squares of y on x. Returns (slope, intercept) or None."""
    if len(pairs) < 2:
        return None
    n = len(pairs)
    mx = sum(x for x, _ in pairs) / n
    my = sum(y for _, y in pairs) / n
    varx = sum((x - mx) ** 2 for x, _ in pairs)
    if varx == 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in pairs) / varx
    return slope, my - slope * mx


def _gate_pair(date: str) -> tuple[int, int]:
    ft = _fire_time()
    gate_ms = ft.tod_ms(GATE_TOD)
    return gate_ms, ft.gate_epoch_ms(date, gate_ms)


def _prod_bounds() -> tuple[int, int]:
    ft = _fire_time()
    return ft.tod_ms(PROD_LO_TOD), ft.tod_ms(PROD_HI_TOD)


def _normalize_tod(text: str) -> Optional[str]:
    match = _TOD_RE.fullmatch(text.strip())
    if not match:
        return None
    frac = (match.group(4) or "0")[:3].ljust(3, "0")
    return f"{match.group(1)}:{match.group(2)}:{match.group(3)}.{frac}"


def _burst_in_production(text: Optional[str]) -> Optional[bool]:
    """True/False when the burst time parses, None when it is missing."""
    if not text:
        return None
    normal = _normalize_tod(text)
    if normal is None:
        return None
    ms = _fire_time().tod_ms(normal)
    lo, hi = _prod_bounds()
    return lo <= ms <= hi


def _epoch_tod(epoch: Any, gate_ms: int, gate_epoch: int) -> Optional[str]:
    if epoch is None:
        return None
    return _fire_time().tod_text(gate_ms + (float(epoch) - gate_epoch))


def _epoch_in_production(epoch: Any, date: str) -> bool:
    if epoch is None:
        return False
    gate_ms, gate_epoch = _gate_pair(date)
    tod = gate_ms + (float(epoch) - gate_epoch)
    lo, hi = _prod_bounds()
    return lo <= tod <= hi


def _create_gate_ms(create: Any, gate_ms: int) -> Optional[float]:
    """Broker-clock ms after the gate from an OMS create_datetime.

    Same split as scripts/oms-history.py create_rel_ms (characters after the
    date, drop a +offset or Z). Fractional seconds are converted digit-wise so
    08:45:00.0922265 stays 92.2265 ms.
    """
    if not isinstance(create, str) or len(create) < 19:
        return None
    clock = create[11:].split("+")[0].rstrip("Z")
    match = _TOD_RE.fullmatch(clock)
    if not match:
        return None
    frac = match.group(4) or ""
    frac_ms = (int(frac) * 1000 / (10 ** len(frac))) if frac else 0.0
    tod = (
        int(match.group(1)) * 3600000
        + int(match.group(2)) * 60000
        + int(match.group(3)) * 1000
        + frac_ms
    )
    return tod - gate_ms


def _public_order_id(value: Any, root: Path) -> Optional[str]:
    if value is None:
        return None
    text = str(value)
    if not text:
        return None
    return _redact_line(text, root)


def _iter_runs(root: Path, since: str, until: Optional[str]) -> list[dict]:
    found: dict[tuple[str, str], dict] = {}
    for kind, folder in (("report", "reports"), ("log", "logs")):
        base = root / folder
        if not base.is_dir():
            continue
        try:
            children = list(base.iterdir())
        except OSError:
            continue
        for slot_dir in children:
            if not slot_dir.is_dir() or not _SLOT_RE.fullmatch(slot_dir.name):
                continue
            try:
                files = list(slot_dir.iterdir())
            except OSError:
                continue
            for path in files:
                if not path.is_file():
                    continue
                match = _RUN_RE.fullmatch(path.name)
                if not match:
                    continue
                date = match.group(1)
                if date < since or (until is not None and date > until):
                    continue
                ext = path.suffix  # .json / .log
                stem = path.name[: -len(ext)]
                rec = found.setdefault((slot_dir.name, stem), {
                    "date": date,
                    "slot": slot_dir.name,
                    "account": slot_dir.name.split("-", 1)[0],
                    "stem": stem,
                    "report": None,
                    "log": None,
                })
                rec[kind] = path
    return [
        found[key]
        for key in sorted(
            found,
            key=lambda k: (found[k]["date"], _acct_key(found[k]["account"]), found[k]["slot"], found[k]["stem"]),
        )
    ]


def _read_header(path: Optional[Path]) -> dict:
    header = {
        "core": None,
        "io_core": None,
        "pack": None,
        "burst_start": None,
        "read_delay_ms": None,
        "engine_build": None,
        "raw_offset_ms": None,
        "isin": None,
        "symbol": None,
    }
    if path is None or not path.is_file():
        return header
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return header
    for line in lines:
        if line == "{":
            break
        if header["core"] is None:
            match = _CORE_RE.search(line)
            if match:
                header["core"] = match.group(1)
        if header["io_core"] is None:
            match = _IO_RE.search(line)
            if match:
                header["io_core"] = match.group(1)
        if header["pack"] is None:
            match = _PACK_RE.search(line)
            if match:
                header["pack"] = match.group(1)
        match = _BURST_LINE_RE.match(line)
        if match:
            header["burst_start"] = match.group(1)
        elif header["burst_start"] is None:
            match = _BURST_FLAG_RE.search(line)
            if match:
                header["burst_start"] = match.group(1)
        if header["read_delay_ms"] is None:
            match = _READ_DELAY_RE.search(line)
            if match:
                raw = match.group(1)
                header["read_delay_ms"] = int(raw) if raw.isdigit() else raw
        if header["engine_build"] is None:
            match = _ENGINE_RE.match(line)
            if match:
                header["engine_build"] = match.group(1)
        if header["raw_offset_ms"] is None and line.startswith("CLOCK "):
            match = _CLOCK_RAW_RE.search(line)
            if match:
                header["raw_offset_ms"] = float(match.group(1))
        if header["isin"] is None or header["symbol"] is None:
            isin, symbol = _argv_identity(line)
            if header["isin"] is None and isin:
                header["isin"] = isin
            if header["symbol"] is None and symbol:
                header["symbol"] = symbol
    return header


def _json_from_log(path: Path) -> Optional[dict]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for index, line in enumerate(lines):
        if line != "{":
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode("\n".join(lines[index:]))
        except ValueError:
            return None
        return obj if isinstance(obj, dict) else None
    return None


def _load_run_report(run: dict) -> tuple[Optional[dict], str]:
    report = _load_json(run["report"]) if run.get("report") else None
    if isinstance(report, dict) and isinstance(report.get("shots"), list):
        return report, "report"
    log_path = run.get("log")
    if log_path:
        embedded = _json_from_log(log_path)
        if isinstance(embedded, dict) and isinstance(embedded.get("shots"), list):
            return embedded, "log"
    return None, ""


def _history_create(
    root: Path,
    cache: dict[str, dict],
    date: str,
    order_id: Any,
    sent_ms: Any,
    gate_ms: int,
    gate_epoch: int,
) -> Optional[float]:
    if not order_id or sent_ms is None:
        return None
    if date not in cache:
        cache[date] = _read_history(root, date)
    row = cache[date].get(order_id)
    if not row or (row.get("error") or ""):
        return None
    create = _create_gate_ms(row.get("create"), gate_ms)
    if create is None:
        return None
    if abs(create - (float(sent_ms) - gate_epoch)) > float(getattr(_fire_time(), "STAMP_LIMIT_MS", 5000)):
        return None
    return create


def _sit_create(sit: Optional[dict], gate_ms: int, gate_epoch: int) -> Optional[float]:
    if not sit:
        return None
    if sit.get("oms_create_datetime"):
        create = _create_gate_ms(sit.get("oms_create_datetime"), gate_ms)
        if create is not None:
            return create
    us = _as_float(sit.get("oms_create_us"))
    if us is None:
        return None
    return us / 1000.0 - gate_epoch


def _drive_value(drive: dict, key: str) -> Any:
    if key not in drive:
        return None
    return drive.get(key)


def _rows_from_report(
    root: Path,
    run: dict,
    report: dict,
    source: str,
    header: dict,
    hist_cache: dict[str, dict],
) -> list[dict]:
    date = run["date"]
    gate_ms, gate_epoch = _gate_pair(date)
    raw = _as_float(report.get("raw_offset_ms"))
    if raw is None:
        raw = _as_float(header.get("raw_offset_ms"))
    plan = _as_float(report.get("plan_offset_ms"))
    raw_r = _num(raw) if raw is not None else None
    plan_r = _num(plan) if plan is not None else None
    offset = raw_r if raw_r is not None else plan_r
    drive = report.get("drive") if isinstance(report.get("drive"), dict) else {}
    engine = report.get("engine_build") or header.get("engine_build")
    measured = report.get("plan_offset_measured_at")
    sits = [s for s in (report.get("sits") or []) if isinstance(s, dict)]
    # Key sits by (index, leg) and (order id, leg). A single-symbol sit has
    # leg None, so (index, None) matches today's index join. Two legs that
    # share an index, or that reused one order id, must not take each other's sit.
    by_index_leg: dict[tuple, dict] = {}
    by_oid_leg: dict[tuple, dict] = {}
    by_oid: dict[Any, dict] = {}
    oid_legs: dict[Any, set] = {}
    for sit in sits:
        leg = _leg_num(sit.get("leg"))
        idx = sit.get("index")
        if idx is not None and (idx, leg) not in by_index_leg:
            by_index_leg[(idx, leg)] = sit
        oid = sit.get("order_id")
        if oid:
            if (oid, leg) not in by_oid_leg:
                by_oid_leg[(oid, leg)] = sit
            oid_legs.setdefault(oid, set()).add(leg)
            if oid not in by_oid:
                by_oid[oid] = sit
    leg_recs = _legs_by_num(report)

    rows = []
    for shot in report.get("shots") or []:
        if not isinstance(shot, dict):
            continue
        idx = shot.get("index")
        raw_oid = shot.get("order_id")
        leg, isin_v, symbol_v = _shot_identity(shot, report, header)
        sit = by_index_leg.get((idx, leg))
        if sit is None and raw_oid:
            sit = by_oid_leg.get((raw_oid, leg))
        if sit is None and raw_oid and leg is None:
            legs_for_oid = oid_legs.get(raw_oid) or set()
            if legs_for_oid <= {None}:
                sit = by_oid.get(raw_oid)
        rec = leg_recs.get(leg) if leg is not None else None
        scheduled = _as_epoch(shot.get("scheduled_ms"))
        sent = _as_epoch(shot.get("sent_local_ms"))
        if sent is None:
            sent = _as_epoch(shot.get("sent_ms"))
        response = _as_epoch(shot.get("response_local_ms"))
        if response is None:
            response = _as_epoch(shot.get("response_ms"))
        cls = str(shot.get("class") or "")
        sent_gate = None
        if sent is not None and offset is not None:
            sent_gate = _num((float(sent) - gate_epoch) + float(offset))
        create = None
        if cls == "ok":
            create = _sit_create(sit, gate_ms, gate_epoch)
            if create is None:
                create = _history_create(root, hist_cache, date, raw_oid, sent, gate_ms, gate_epoch)
        create_r = _num(create) if create is not None else None
        wait = _num(create_r - sent_gate) if create_r is not None and sent_gate is not None else None
        rank = _as_count(sit.get("rank")) if sit else None
        rank_early = _as_count(sit.get("rank_early")) if sit else None
        captured = isinstance(rank, (int, float)) and not isinstance(rank, bool) and rank > 0
        late = shot.get("late_us") if "late_us" in shot else None
        if isinstance(late, float) and late.is_integer():
            late = int(late)
        rows.append({
            "date": date,
            "account": run["account"],
            "slot": run["slot"],
            "leg": leg,
            "isin": isin_v,
            "symbol": symbol_v,
            "leg_outcome": rec.get("outcome") if rec else None,
            "leg_qty": rec.get("qty") if rec and "qty" in rec else None,
            "leg_dropped_reason": rec.get("dropped_reason") if rec else None,
            "run": run["stem"],
            "source": source,
            "shot": idx if isinstance(idx, int) else _as_count(idx),
            "class": cls,
            "order_id": _public_order_id(raw_oid, root),
            "scheduled_ms": scheduled,
            "scheduled_tod": _epoch_tod(scheduled, gate_ms, gate_epoch),
            "sent_ms": sent,
            "sent_tod": _epoch_tod(sent, gate_ms, gate_epoch),
            "response_ms": response,
            "response_tod": _epoch_tod(response, gate_ms, gate_epoch),
            "flush_ms": _num(float(sent) - float(scheduled)) if sent is not None and scheduled is not None else None,
            "late_us": late,
            "miss_branch": shot.get("miss_branch") if "miss_branch" in shot else None,
            "rt_ms": _num(float(response) - float(sent)) if response is not None and sent is not None else None,
            "plan_offset_ms": plan_r,
            "plan_offset_measured_at": measured if isinstance(measured, str) else (None if measured is None else str(measured)),
            "raw_offset_ms": raw_r,
            "sent_gate_ms": sent_gate,
            "create_gate_ms": create_r,
            "wait_ms": wait,
            "rank": rank,
            "rank_early": rank_early,
            "volume_ahead": _as_count(sit.get("volume_ahead")) if sit else None,
            "qty": _as_count(sit.get("qty")) if sit else None,
            "rank_captured": captured,
            "success": bool(captured and rank < SUCCESS_RANK_LT),
            "is_first_sit_of_account": False,
            "core": header.get("core"),
            "io_core": header.get("io_core"),
            "pack": header.get("pack"),
            "burst_start": header.get("burst_start"),
            "read_delay_ms": header.get("read_delay_ms"),
            "engine_build": engine,
            "late_limit_us": _drive_value(drive, "late_limit_us"),
            "sent_late": _drive_value(drive, "sent_late"),
            "enter_ahead_us": _drive_value(drive, "enter_ahead_us"),
            "scheduler_policy": _drive_value(drive, "scheduler_policy"),
            "pump": _drive_value(drive, "pump"),
            "io_cpus": _drive_value(drive, "io_cpus"),
        })
    return rows


def _mark_first_sits(rows: list[dict]) -> None:
    """Earliest ok per (date, account, isin).

    Single-symbol rows share a null ISIN, so the winner is still the earliest
    ok of that account. A multi-leg account gets one winner per instrument.
    """
    best: dict[tuple, tuple] = {}
    for i, row in enumerate(rows):
        row["is_first_sit_of_account"] = False
        if row.get("class") != "ok" or row.get("sent_ms") is None:
            continue
        shot = row["shot"] if isinstance(row.get("shot"), int) else 10 ** 9
        leg = row["leg"] if isinstance(row.get("leg"), int) else -1
        cand = (row["sent_ms"], shot, leg, i)
        # Single-symbol rows (leg is null) stay grouped by account only, even
        # when the log argv filled an ISIN, so the winner does not move.
        isin_key = (row.get("isin") or "") if row.get("leg") is not None else ""
        key = (row["date"], row["account"], isin_key)
        prev = best.get(key)
        if prev is None or cand < prev:
            best[key] = cand
    for (_key, (_sent, _shot, _leg, i)) in best.items():
        rows[i]["is_first_sit_of_account"] = True


def _run_touches_production(rows: list[dict], date: str) -> bool:
    for row in rows:
        for key in ("scheduled_ms", "sent_ms", "response_ms"):
            if _epoch_in_production(row.get(key), date):
                return True
    return False


def _collect_shot_rows(
    root: Path,
    since: str,
    until: Optional[str],
    accounts: Optional[Iterable[str]],
    production_only: bool,
    isin: Optional[str] = None,
    symbol: Optional[str] = None,
) -> list[dict]:
    """Shot rows before column ordering. Carries leg_outcome for day_params."""
    want = _norm_accounts(accounts)
    want_isin = _norm_token(isin)
    want_symbol = _norm_token(symbol)
    hist_cache: dict[str, dict] = {}
    rows: list[dict] = []
    for run in _iter_runs(root, since, until):
        if want is not None and run["account"] not in want and run["slot"] not in want:
            continue
        header = _read_header(run.get("log"))
        in_window = _burst_in_production(header.get("burst_start"))
        if production_only and in_window is False:
            continue
        report, source = _load_run_report(run)
        if report is None:
            continue
        built = _rows_from_report(root, run, report, source, header, hist_cache)
        if not built:
            continue
        if production_only and in_window is None and not _run_touches_production(built, run["date"]):
            continue
        if want_isin is not None or want_symbol is not None:
            built = [r for r in built if _match_instrument(r, want_isin, want_symbol)]
        rows.extend(built)
    _mark_first_sits(rows)
    rows.sort(key=lambda r: (
        r["date"],
        _acct_key(r["account"]),
        r["slot"],
        r["run"],
        r["shot"] if isinstance(r.get("shot"), int) else -1,
        r["leg"] if isinstance(r.get("leg"), int) else -1,
    ))
    return rows


def shot_params(
    root: Optional[os.PathLike | str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    accounts: Optional[Iterable[str]] = None,
    production_only: bool = True,
    isin: Optional[str] = None,
    symbol: Optional[str] = None,
) -> list[dict]:
    """One row per shot for production morning fires (burst 08:40–08:50 Tehran).

    ``production_only=False`` also returns afternoon and other off-window runs.
    ``.prev-*`` leftovers are ignored. Reports are preferred; the JSON object
    embedded in the fire log is used when the report file is missing.
    Shots that share an index on different legs are separate rows. ``leg`` is
    null on a single-symbol report. Optional ``isin`` / ``symbol`` filter rows.
    """
    root = default_root(root)
    since = _require_date("since", since)
    until = _optional_date("until", until)
    if until is not None and until < since:
        raise ValueError("until is before since")
    production_only = _as_bool(production_only, default=True)
    rows = _collect_shot_rows(root, since, until, accounts, production_only, isin, symbol)
    return [_order_row("shot", row) for row in rows]


def _lag_bin(lag: float) -> str:
    if lag < 0:
        return "before"
    if lag < 10:
        return "0_10"
    if lag < 50:
        return "10_50"
    if lag < 150:
        return "50_150"
    return "150"


def _offset_used(row: dict) -> Any:
    if row.get("raw_offset_ms") is not None:
        return row["raw_offset_ms"]
    return row.get("plan_offset_ms")


def _shared_value(rows: list[dict], key: str):
    """The one non-empty value of key, or None when the rows do not all share it."""
    vals = [row.get(key) for row in rows]
    nonempty = [v for v in vals if v not in (None, "")]
    if not nonempty:
        return None
    if any(v in (None, "") for v in vals):
        return None
    first = nonempty[0]
    if all(v == first for v in nonempty):
        return first
    return None


def _leg_facts(rows: list[dict]) -> tuple[Any, Any, Any]:
    """(outcome, qty, dropped_reason) when the rows are one account's one leg."""
    if not rows or any(row.get("leg") is None for row in rows):
        return None, None, None
    if len({row.get("account") for row in rows}) != 1 or len({row.get("leg") for row in rows}) != 1:
        return None, None, None
    return (
        _shared_value(rows, "leg_outcome"),
        _shared_value(rows, "leg_qty"),
        _shared_value(rows, "leg_dropped_reason"),
    )


def _day_groups(day_rows: list[dict]) -> list[tuple[Optional[str], list[dict]]]:
    """One group for a single-symbol day. One group per ISIN when several legs fired."""
    multi_isins = {(row.get("isin") or "") for row in day_rows if row.get("leg") is not None}
    if len(multi_isins) <= 1:
        return [(_shared_value(day_rows, "isin"), day_rows)]
    groups: dict[str, list[dict]] = {}
    for row in day_rows:
        groups.setdefault(row.get("isin") or "", []).append(row)
    return [(key or None, groups[key]) for key in sorted(groups)]


def _days_from_shots(rows: list[dict]) -> list[dict]:
    by_date: dict[str, list[dict]] = {}
    for row in rows:
        by_date.setdefault(row["date"], []).append(row)
    out = []
    near_ms = float(getattr(_fire_time(), "CREATE_NEAR_MS", 20.0))
    for date in sorted(by_date):
        for group_isin, day_rows in _day_groups(by_date[date]):
            out.append(_aggregate_day(date, day_rows, group_isin, near_ms))
    return out


def _aggregate_day(date: str, day_rows: list[dict], group_isin: Optional[str], near_ms: float) -> dict:
        counts = {name: 0 for name in _KNOWN_CLASSES}
        other = 0
        for row in day_rows:
            if row["class"] in counts:
                counts[row["class"]] += 1
            else:
                other += 1
        rejects = [r for r in day_rows if r["class"] == "11000" and r.get("sent_gate_ms") is not None]
        oks = [r for r in day_rows if r["class"] == "ok" and r.get("sent_gate_ms") is not None]
        last_reject = max((r["sent_gate_ms"] for r in rejects), default=None)
        first_ok = min((r["sent_gate_ms"] for r in oks), default=None)
        n_inv = sum(1 for ok in oks for rej in rejects if ok["sent_gate_ms"] < rej["sent_gate_ms"])
        _, gate_epoch = _gate_pair(date)
        resp_gates = []
        for row in day_rows:
            if row["class"] != "11000" or row.get("response_ms") is None:
                continue
            offset = _offset_used(row)
            if offset is None:
                continue
            resp_gates.append((float(row["response_ms"]) - gate_epoch) + float(offset))
        gate_lo = _num(max(resp_gates)) if resp_gates else None
        creates = [r["create_gate_ms"] for r in day_rows if r["class"] == "ok" and r.get("create_gate_ms") is not None]
        gate_hi = _num(min(creates)) if creates else None
        gate_open = _num((gate_lo + gate_hi) / 2.0) if gate_lo is not None and gate_hi is not None else None
        boundary_sent = _num((last_reject + first_ok) / 2.0) if last_reject is not None and first_ok is not None else None
        if gate_hi is not None:
            cohort = [
                r["wait_ms"] for r in day_rows
                if r["class"] == "ok" and r.get("wait_ms") is not None and r.get("create_gate_ms") is not None
                and r["create_gate_ms"] <= gate_hi + near_ms
            ]
        else:
            cohort = []
        boundary_wait = _median(cohort)
        if last_reject is not None:
            near_rt = [
                r["rt_ms"] for r in day_rows
                if r["class"] == "11000" and r.get("rt_ms") is not None and r.get("sent_gate_ms") is not None
                and r["sent_gate_ms"] >= last_reject - LAST_REJECT_WINDOW_MS
            ]
        else:
            near_rt = []
        boundary_rt = _median(near_rt)
        points = [
            (float(r["sent_gate_ms"]), float(r["rt_ms"]))
            for r in day_rows
            if r["class"] == "11000" and r.get("sent_gate_ms") is not None and r.get("rt_ms") is not None
        ]
        fit = _ols(points)
        slope = at = None
        if fit is not None:
            slope = _num(fit[0])
            if boundary_sent is not None:
                at = _num(fit[1] + fit[0] * boundary_sent)
        if gate_open is not None and boundary_wait is not None:
            ideal = _num(gate_open - boundary_wait)
        else:
            ideal = None
        uncertainty = _num(abs(gate_hi - gate_lo) / 2.0) if gate_lo is not None and gate_hi is not None else None
        bins: dict[str, list] = {name: [] for name in _LAG_BINS}
        if gate_lo is not None:
            for row in day_rows:
                if row["class"] != "ok" or not row.get("rank_captured") or row.get("create_gate_ms") is None:
                    continue
                bins[_lag_bin(float(row["create_gate_ms"]) - float(gate_lo))].append(row["rank"])
        ranks = [r["rank"] for r in day_rows if r.get("rank_captured")]
        runs: dict[tuple, dict] = {}
        for row in day_rows:
            runs.setdefault((row["slot"], row["run"]), row)
        raws = [r["raw_offset_ms"] for r in runs.values() if r.get("raw_offset_ms") is not None]
        plans = [r["plan_offset_ms"] for r in runs.values() if r.get("plan_offset_ms") is not None]
        if len(raws) >= 2:
            spread = _num(max(raws) - min(raws))
        elif len(raws) == 1:
            spread = 0
        else:
            spread = None
        flushes = [r["flush_ms"] for r in day_rows if r.get("flush_ms") is not None]
        outcome, qty, dropped = _leg_facts(day_rows)
        day = {
            "date": date,
            "isin": group_isin,
            "symbol": _shared_value(day_rows, "symbol"),
            "outcome": outcome,
            "qty": qty,
            "dropped_reason": dropped,
            "n_accounts": len({r["account"] for r in day_rows}),
            "n_shots": len(day_rows),
            "n_11000": counts["11000"],
            "n_ok": counts["ok"],
            "n_missed": counts["missed"],
            "n_post_sit": counts["post-sit"],
            "n_13021": counts["13021"],
            "n_unknown": counts["unknown"],
            "n_held": counts["held"],
            "n_other": other,
            "last_reject_sent_gate_ms": _num(last_reject) if last_reject is not None else None,
            "first_ok_sent_gate_ms": _num(first_ok) if first_ok is not None else None,
            "n_inversions": n_inv,
            "gate_open_lo_ms": gate_lo,
            "gate_open_hi_ms": gate_hi,
            "gate_open_ms": gate_open,
            "boundary_sent_gate_ms": boundary_sent,
            "boundary_wait_ms": boundary_wait,
            "boundary_reject_rt_ms": boundary_rt,
            "probe_rt_slope": slope,
            "probe_rt_at_boundary_ms": at,
            "probe_rt_n": len(points),
            "best_rank": min(ranks) if ranks else None,
            "n_success": sum(1 for rank in ranks if rank < SUCCESS_RANK_LT),
            "n_rank_captured": len(ranks),
            "ideal_sent_gate_ms": ideal,
            "ideal_uncertainty_ms": uncertainty,
            "plan_offset_ms": _median(plans),
            "raw_offset_ms": _median(raws),
            "raw_offset_spread_ms": spread,
            "flush_ms_p50": _percentile(flushes, 0.50),
            "flush_ms_p90": _percentile(flushes, 0.90),
        }
        for name in _LAG_BINS:
            day[f"rank_lag_{name}_n"] = len(bins[name])
            day[f"rank_lag_{name}_median"] = _median(bins[name])
        return _order_row("day", day)


def day_params(
    root: Optional[os.PathLike | str] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    production_only: bool = True,
    isin: Optional[str] = None,
    symbol: Optional[str] = None,
) -> list[dict]:
    """One row per date, or per ISIN when a report that day has several legs.

    Gate, wait, probe slope, and rank bins are defined in param_glossary.
    A single-symbol day stays one row. Optional ``isin`` / ``symbol`` keep
    only shots of that instrument before the aggregate.
    """
    root = default_root(root)
    since = _require_date("since", since)
    until = _optional_date("until", until)
    if until is not None and until < since:
        raise ValueError("until is before since")
    production_only = _as_bool(production_only, default=True)
    rows = _collect_shot_rows(
        root, since, until, accounts=None, production_only=production_only,
        isin=isin, symbol=symbol,
    )
    return _days_from_shots(rows)


# --------------------------------------------------------------------------- format helpers


def to_markdown_table(rows: list[dict], columns: Optional[list[str]] = None) -> str:
    if not rows:
        cols = columns or []
        if not cols:
            return "(no rows)"
        header = "| " + " | ".join(cols) + " |"
        sep = "| " + " | ".join("---" for _ in cols) + " |"
        return header + "\n" + sep
    cols = columns or list(rows[0].keys())
    def cell(v: Any) -> str:
        if v is None:
            return ""
        s = str(v)
        return s.replace("|", "\\|").replace("\n", " ")
    lines = [
        "| " + " | ".join(cols) + " |",
        "| " + " | ".join("---" for _ in cols) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(cell(row.get(c)) for c in cols) + " |")
    return "\n".join(lines)


def to_csv(rows: list[dict]) -> str:
    if not rows:
        return ""
    cols = list(rows[0].keys())
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({c: row.get(c) for c in cols})
    return buf.getvalue()


def to_jsonl(rows: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows)


def paginate(
    rows: list[dict],
    offset: int = 0,
    limit: int = 5000,
    max_rows: int = 5000,
) -> tuple[list[dict], dict]:
    offset = max(0, int(offset))
    max_rows = max(0, int(max_rows))
    limit = max(0, min(int(limit), max_rows))
    n = len(rows)
    sliced = rows[offset: offset + limit]
    meta = {
        "n_rows": n,
        "offset": offset,
        "limit": limit,
        "truncated": offset + len(sliced) < n,
    }
    return sliced, meta


def write_export(root: Optional[os.PathLike | str], name: str, content: str) -> Path:
    """Write content under {root}/exports/{name}. Never writes to logs/ or reports/."""
    root = default_root(root)
    safe = Path(name).name  # no path traversal
    if not safe:
        raise ValueError("export name is required")
    out_dir = root / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / safe
    path.write_text(content, encoding="utf-8")
    return path

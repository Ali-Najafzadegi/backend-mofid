#!/usr/bin/env python3
"""Offline fire-engine report analyzer. No network, no broker, stdlib + pandas."""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import pandas as pd

TEHRAN = timezone(timedelta(hours=3, minutes=30))
ACCEPTED = frozenset({"ok", "post-sit"})
DATE_RE = re.compile(r"fire-(\d{4}-\d{2}-\d{2})\.json$", re.I)


def real_unix_ms(
    sent_ms: Optional[float],
    offset_ms: float,
    sent_local_ms: Optional[float] = None,
) -> Optional[float]:
    """Wall-clock Unix ms. Prefer patched sent_local_ms; else undo offset."""
    if sent_local_ms is not None:
        return float(sent_local_ms)
    if sent_ms is None:
        return None
    return float(sent_ms) - float(offset_ms)


def tehran_hms(unix_ms: Optional[float]) -> Optional[str]:
    if unix_ms is None:
        return None
    dt = datetime.fromtimestamp(unix_ms / 1000.0, tz=TEHRAN)
    return f"{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}.{dt.microsecond // 1000:03d}"


def parse_order_place_snippet(snippet: Any) -> dict[str, dict[str, Optional[int]]]:
    """Map orderId -> {rank, volume_ahead} from sits[].order_place_snippet JSON text."""
    out: dict[str, dict[str, Optional[int]]] = {}
    if not snippet:
        return out
    if isinstance(snippet, dict):
        body = snippet
    else:
        text = str(snippet).strip()
        if not text:
            return out
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            return out
    rows = body.get("orderPlaces") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        if isinstance(body, dict) and (
            "orderPlace" in body or "volumeAhead" in body or "orderId" in body
        ):
            rows = [body]
        else:
            return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        oid = row.get("orderId") or row.get("order_id")
        if oid is None:
            continue
        oid_s = str(oid)
        rank = row.get("orderPlace")
        vol = row.get("volumeAhead")
        try:
            rank_i = int(rank) if rank is not None else None
        except (TypeError, ValueError):
            rank_i = None
        try:
            vol_i = int(vol) if vol is not None else None
        except (TypeError, ValueError):
            vol_i = None
        out[oid_s] = {"rank": rank_i, "volume_ahead": vol_i}
    return out


def median_int(values: list[float]) -> Optional[float]:
    if not values:
        return None
    return float(statistics.median(values))


def spacing_inferred_ms(shots: list[dict[str, Any]]) -> Optional[float]:
    sched = [
        float(s["scheduled_ms"])
        for s in shots
        if s.get("scheduled_ms") is not None
    ]
    if len(sched) < 2:
        return None
    # Already in report order; consecutive scheduled gaps (O(n)).
    gaps = [b - a for a, b in zip(sched, sched[1:]) if b >= a]
    return median_int(gaps)


def max_sent_gap_ms(shots: list[dict[str, Any]]) -> Optional[float]:
    sent = [float(s["sent_ms"]) for s in shots if s.get("sent_ms") is not None]
    if len(sent) < 2:
        return None
    return max(b - a for a, b in zip(sent, sent[1:]))


def transport_conn_ages(shots: list[dict[str, Any]]) -> list[float]:
    ages: list[float] = []
    for s in shots:
        if s.get("class") != "transport":
            continue
        t = s.get("transport")
        if isinstance(t, dict) and t.get("conn_age_ms") is not None:
            try:
                ages.append(float(t["conn_age_ms"]))
            except (TypeError, ValueError):
                pass
    return ages


def extract_date(path: Path, report: dict[str, Any]) -> str:
    m = DATE_RE.search(path.name)
    if m:
        return m.group(1)
    for key in ("date", "day", "trading_day"):
        if key in report and report[key]:
            return str(report[key])[:10]
    # Fallback: first sent_ms → Tehran calendar date.
    for s in report.get("shots") or []:
        if s.get("sent_ms") is not None:
            offset = float(report.get("offset_ms") or 0.0)
            real = real_unix_ms(s.get("sent_ms"), offset, s.get("sent_local_ms"))
            if real is not None:
                return datetime.fromtimestamp(real / 1000.0, tz=TEHRAN).date().isoformat()
    return path.stem


def account_of(path: Path) -> str:
    parent = path.parent.name
    if len(parent) >= 2 and parent.startswith("A") and parent[1:].isdigit():
        return parent
    return "legacy"


def extract_symbol(report: dict[str, Any]) -> Optional[str]:
    for key in ("symbol", "symbol_name"):
        if report.get(key):
            return str(report[key])
    size = report.get("size")
    if isinstance(size, dict):
        for key in ("symbol", "symbol_name", "isin"):
            if size.get(key):
                return str(size[key])
    return None


@dataclass
class AcceptedOrder:
    date: str
    order_id: str
    real_send_ms: Optional[float]
    real_send_tehran: Optional[str]
    class_: str
    rtt_ms: Optional[float]
    rank: Optional[int]
    volume_ahead: Optional[int]


@dataclass
class DayReport:
    date: str
    path: str
    symbol: Optional[str]
    engine_build: Optional[str]
    offset_ms: float
    offset_source: Optional[str]
    spacing_inferred_ms: Optional[float]
    counts: dict[str, int] = field(default_factory=dict)
    first_accept_tehran: Optional[str] = None
    first_accept_real_ms: Optional[float] = None
    first_accept_response_tehran: Optional[str] = None
    first_accept_rtt_ms: Optional[float] = None
    last_13021_before_tehran: Optional[str] = None
    last_13021_before_real_ms: Optional[float] = None
    gate_interval_ms: Optional[float] = None
    best_rank: Optional[int] = None
    count_13021: int = 0
    count_429: int = 0
    count_transport: int = 0
    count_saturated: int = 0
    count_missed: int = 0
    transport_conn_age_min: Optional[float] = None
    transport_conn_age_median: Optional[float] = None
    transport_conn_age_max: Optional[float] = None
    max_sent_gap_ms: Optional[float] = None
    accepted_orders: list[AcceptedOrder] = field(default_factory=list)
    verdict: str = ""
    host: str = "server2-asiatech"
    account: str = "legacy"


def _count_classes(shots: list[dict[str, Any]], report: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    raw = report.get("counts")
    if isinstance(raw, dict):
        for k, v in raw.items():
            try:
                counts[str(k)] = int(v)
            except (TypeError, ValueError):
                pass
    if counts:
        return counts
    for s in shots:
        c = str(s.get("class") or "unknown")
        counts[c] = counts.get(c, 0) + 1
    return counts


def analyze_report(path: Path, report: dict[str, Any]) -> DayReport:
    shots: list[dict[str, Any]] = list(report.get("shots") or [])
    offset = float(report.get("offset_ms") or 0.0)
    date = extract_date(path, report)
    counts = _count_classes(shots, report)

    day = DayReport(
        date=date,
        path=str(path),
        symbol=extract_symbol(report),
        engine_build=(
            str(report["engine_build"]) if report.get("engine_build") is not None else None
        ),
        offset_ms=offset,
        offset_source=(
            str(report["offset_source"]) if report.get("offset_source") is not None else None
        ),
        spacing_inferred_ms=spacing_inferred_ms(shots),
        counts=counts,
        count_13021=int(counts.get("13021", 0)),
        count_429=int(counts.get("http_429", 0) + counts.get("429", 0)),
        count_transport=int(counts.get("transport", 0)),
        count_saturated=int(counts.get("saturated", 0)),
        count_missed=int(counts.get("missed", 0)),
        max_sent_gap_ms=max_sent_gap_ms(shots),
        host="server2-asiatech",
        account=account_of(path),
    )

    ages = transport_conn_ages(shots)
    if ages:
        day.transport_conn_age_min = min(ages)
        day.transport_conn_age_median = median_int(ages)
        day.transport_conn_age_max = max(ages)

    # Rank map from sits snippets (union) + sit-level rank fields as fallback.
    rank_by_id: dict[str, dict[str, Optional[int]]] = {}
    for sit in report.get("sits") or []:
        if not isinstance(sit, dict):
            continue
        for oid, meta in parse_order_place_snippet(sit.get("order_place_snippet")).items():
            rank_by_id[oid] = meta
        oid = sit.get("order_id")
        if oid and str(oid) not in rank_by_id:
            rank = sit.get("rank")
            vol = sit.get("volume_ahead")
            try:
                rank_i = int(rank) if rank is not None else None
            except (TypeError, ValueError):
                rank_i = None
            try:
                vol_i = int(vol) if vol is not None else None
            except (TypeError, ValueError):
                vol_i = None
            rank_by_id[str(oid)] = {"rank": rank_i, "volume_ahead": vol_i}

    first_accept_idx: Optional[int] = None
    first_accept: Optional[dict[str, Any]] = None
    for i, s in enumerate(shots):
        if s.get("class") in ACCEPTED and s.get("sent_ms") is not None:
            first_accept_idx = i
            first_accept = s
            break

    if first_accept is not None and first_accept_idx is not None:
        real_send = real_unix_ms(
            first_accept.get("sent_ms"),
            offset,
            first_accept.get("sent_local_ms"),
        )
        day.first_accept_real_ms = real_send
        day.first_accept_tehran = tehran_hms(real_send)

        resp = first_accept.get("response_ms")
        sent = first_accept.get("sent_ms")
        if resp is not None and sent is not None:
            day.first_accept_rtt_ms = float(resp) - float(sent)
            # Response wall clock: prefer response_local_ms, else undo offset on response_ms.
            real_resp = real_unix_ms(
                float(resp),
                offset,
                first_accept.get("response_local_ms"),
            )
            day.first_accept_response_tehran = tehran_hms(real_resp)

        last_rej: Optional[dict[str, Any]] = None
        for s in shots[:first_accept_idx]:
            if s.get("class") == "13021" and s.get("sent_ms") is not None:
                last_rej = s
        if last_rej is not None:
            real_rej = real_unix_ms(
                last_rej.get("sent_ms"),
                offset,
                last_rej.get("sent_local_ms"),
            )
            day.last_13021_before_real_ms = real_rej
            day.last_13021_before_tehran = tehran_hms(real_rej)
            if real_send is not None and real_rej is not None:
                day.gate_interval_ms = real_send - real_rej

    # Accepted orders table (unique order_ids, first appearance).
    seen: set[str] = set()
    ranks_seen: list[int] = []
    for s in shots:
        if s.get("class") not in ACCEPTED:
            continue
        oid = s.get("order_id")
        if not oid or str(oid) in seen:
            continue
        oid_s = str(oid)
        seen.add(oid_s)
        real_send = real_unix_ms(s.get("sent_ms"), offset, s.get("sent_local_ms"))
        rtt = None
        if s.get("response_ms") is not None and s.get("sent_ms") is not None:
            rtt = float(s["response_ms"]) - float(s["sent_ms"])
        meta = rank_by_id.get(oid_s, {})
        rank = meta.get("rank")
        if rank is not None:
            ranks_seen.append(int(rank))
        day.accepted_orders.append(
            AcceptedOrder(
                date=date,
                order_id=oid_s,
                real_send_ms=real_send,
                real_send_tehran=tehran_hms(real_send),
                class_=str(s.get("class")),
                rtt_ms=rtt,
                rank=rank if isinstance(rank, int) else (int(rank) if rank is not None else None),
                volume_ahead=meta.get("volume_ahead"),
            )
        )

    if ranks_seen:
        # Best rank = lowest positive queue place; 0 means not queued — ignore for "best".
        queued = [r for r in ranks_seen if r > 0]
        day.best_rank = min(queued) if queued else min(ranks_seen)

    day.verdict = build_verdict(day)
    return day


def build_verdict(day: DayReport) -> str:
    parts: list[str] = []
    if day.count_429 == 0:
        parts.append("under the 429 wall (no http_429)")
    else:
        parts.append(f"hit 429 wall ({day.count_429} http_429)")

    total_bad = day.count_transport + day.count_saturated + day.count_missed
    if day.count_transport > 0 and day.count_transport >= max(day.count_429, 1) and (
        day.count_transport >= day.count_13021 * 0.2 or day.count_transport >= 50
    ):
        parts.append("transport errors significant")
    elif total_bad == 0:
        parts.append("no transport/saturated/missed noise")
    else:
        parts.append(
            f"noise transport={day.count_transport} saturated={day.count_saturated} missed={day.count_missed}"
        )

    if day.first_accept_tehran is None:
        parts.append("no accepted order")
    elif day.gate_interval_ms is not None:
        if day.gate_interval_ms >= 0:
            parts.append(
                f"winner after last-13021 by {day.gate_interval_ms:.0f}ms (gate in between)"
            )
        else:
            parts.append("first accept earlier than last pre-accept 13021 (odd ordering)")
    else:
        parts.append("first accept with no preceding 13021")

    if day.best_rank is not None:
        parts.append(f"best rank={day.best_rank}")

    return "; ".join(parts) + "."


def discover_reports(inputs: Iterable[Path]) -> list[Path]:
    found: list[Path] = []
    for p in inputs:
        p = p.expanduser().resolve()
        if p.is_file() and p.suffix.lower() == ".json":
            found.append(p)
        elif p.is_dir():
            found.extend(sorted(p.glob("fire-*.json")))
            found.extend(sorted(p.glob("*/fire-*.json")))
            # Ad-hoc JSON in the same dir (not nested), excluding already matched.
            for extra in sorted(p.glob("*.json")):
                if extra not in found and extra.name.startswith("fire"):
                    found.append(extra)
        else:
            raise FileNotFoundError(p)
    # Stable unique
    seen: set[Path] = set()
    out: list[Path] = []
    for f in found:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: root must be a JSON object")
    return data


def format_table(days: list[DayReport]) -> str:
    cols = [
        "date",
        "symbol",
        "build",
        "spacing-inferred",
        "first-accept(real)",
        "first-accept RTT",
        "gate-interval",
        "best rank",
        "13021",
        "429",
        "transport",
        "saturated",
        "missed",
    ]
    rows: list[list[str]] = []
    for d in days:
        rows.append(
            [
                d.date,
                d.symbol or "-",
                d.engine_build or "-",
                f"{d.spacing_inferred_ms:.1f}" if d.spacing_inferred_ms is not None else "-",
                d.first_accept_tehran or "-",
                f"{d.first_accept_rtt_ms:.1f}" if d.first_accept_rtt_ms is not None else "-",
                f"{d.gate_interval_ms:.1f}" if d.gate_interval_ms is not None else "-",
                str(d.best_rank) if d.best_rank is not None else "-",
                str(d.count_13021),
                str(d.count_429),
                str(d.count_transport),
                str(d.count_saturated),
                str(d.count_missed),
            ]
        )
    widths = [len(c) for c in cols]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    def fmt(row: list[str]) -> str:
        return " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))
    lines = [fmt(cols), "-+-".join("-" * w for w in widths)]
    lines.extend(fmt(r) for r in rows)
    return "\n".join(lines)


def summary_records(days: list[DayReport]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for d in days:
        rec: dict[str, Any] = {
            "date": d.date,
            "host": d.host,
            "account": d.account,
            "path": d.path,
            "symbol": d.symbol,
            "engine_build": d.engine_build,
            "offset_ms": d.offset_ms,
            "offset_source": d.offset_source,
            "spacing_inferred_ms": d.spacing_inferred_ms,
            "first_accept_tehran": d.first_accept_tehran,
            "first_accept_real_ms": d.first_accept_real_ms,
            "first_accept_response_tehran": d.first_accept_response_tehran,
            "first_accept_rtt_ms": d.first_accept_rtt_ms,
            "last_13021_before_tehran": d.last_13021_before_tehran,
            "last_13021_before_real_ms": d.last_13021_before_real_ms,
            "gate_interval_ms": d.gate_interval_ms,
            "best_rank": d.best_rank,
            "count_13021": d.count_13021,
            "count_429": d.count_429,
            "count_transport": d.count_transport,
            "count_saturated": d.count_saturated,
            "count_missed": d.count_missed,
            "transport_conn_age_min": d.transport_conn_age_min,
            "transport_conn_age_median": d.transport_conn_age_median,
            "transport_conn_age_max": d.transport_conn_age_max,
            "max_sent_gap_ms": d.max_sent_gap_ms,
            "verdict": d.verdict,
        }
        for k, v in sorted(d.counts.items()):
            rec[f"count_{k}"] = v
        records.append(rec)
    return records


def write_outputs(days: list[DayReport], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary_path = out_dir / "summary.csv"
    orders_path = out_dir / "orders.csv"

    df = pd.DataFrame(summary_records(days))
    df.to_csv(summary_path, index=False)

    order_rows: list[dict[str, Any]] = []
    for d in days:
        for o in d.accepted_orders:
            order_rows.append(
                {
                    "date": o.date,
                    "order_id": o.order_id,
                    "real_send_tehran": o.real_send_tehran,
                    "real_send_ms": o.real_send_ms,
                    "class": o.class_,
                    "rtt_ms": o.rtt_ms,
                    "rank": o.rank,
                    "volumeAhead": o.volume_ahead,
                }
            )
    orders_df = pd.DataFrame(order_rows)
    if not orders_df.empty:
        for col in ("rank", "volumeAhead"):
            if col in orders_df.columns:
                orders_df[col] = orders_df[col].astype("Int64")
    orders_df.to_csv(orders_path, index=False)

    verdict_path = out_dir / "verdicts.txt"
    with verdict_path.open("w", encoding="utf-8") as fh:
        for d in days:
            fh.write(f"{d.date}: {d.verdict}\n")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline comparison of fire-engine report JSON files."
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="Report JSON files and/or directories containing fire-YYYY-MM-DD.json",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("analysis"),
        help="Output directory for CSV/verdicts (default: analysis/)",
    )
    args = parser.parse_args(argv)

    paths = discover_reports(args.inputs)
    if not paths:
        print("No report JSON files found.", file=sys.stderr)
        return 2

    days: list[DayReport] = []
    for path in paths:
        try:
            days.append(analyze_report(path, load_json(path)))
        except Exception as exc:  # noqa: BLE001 — surface file-level errors
            print(f"FAIL {path}: {exc}", file=sys.stderr)
            return 1

    days.sort(key=lambda d: d.date)
    print(format_table(days))
    print()
    for d in days:
        print(f"{d.date}: {d.verdict}")

    write_outputs(days, args.out)
    print()
    print(f"wrote {args.out / 'summary.csv'}")
    print(f"wrote {args.out / 'orders.csv'}")
    print(f"wrote {args.out / 'verdicts.txt'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

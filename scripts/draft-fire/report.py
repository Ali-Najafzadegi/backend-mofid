"""JSON reports for draft-fire shots. Schema draft-fire/v2."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from redact import scrub_obj

TEHRAN = ZoneInfo("Asia/Tehran")
SCHEMA = "draft-fire/v2"


def report_path(report_dir: str | Path, account: str, day: datetime | None = None) -> Path:
    day = day or datetime.now(TEHRAN)
    date_s = day.strftime("%Y-%m-%d")
    return Path(report_dir) / date_s / f"{account}.json"


def empty_report(account: str, *, mode: str = "sequential", dry_run: bool = True) -> dict[str, Any]:
    return {
        "account": account,
        "mode": mode,
        "dry_run": dry_run,
        "created_at": datetime.now(TEHRAN).isoformat(),
        "shots": [],
        "meta": {
            "schema": SCHEMA,
            "fields": [
                "index",
                "slot",
                "account",
                "group",
                "symbol_isin",
                "symbol_name",
                "draft_id",
                "mode",
                "scheduled_ms",
                "sent_ms",
                "response_ms",
                "http_status",
                "class",
                "order_id",
                "accepted_draft_ids",
                "rank",
                "rank_captured",
                "volume_ahead",
                "note",
            ],
        },
    }


def shot_record(
    *,
    index: int,
    account: str,
    group: str,
    symbol_isin: str,
    symbol_name: str,
    draft_id: str | None,
    mode: str,
    scheduled_ms: int | None = None,
    sent_ms: int | None = None,
    response_ms: int | None = None,
    http_status: int | None = None,
    cls: str | None = None,
    order_id: str | None = None,
    rank: int | None = None,
    note: str | None = None,
    slot: str | None = None,
    accepted_draft_ids: list[str] | None = None,
    rank_captured: bool = False,
    volume_ahead: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "index": index,
        "slot": slot,
        "account": account,
        "group": group,
        "symbol_isin": symbol_isin,
        "symbol_name": symbol_name,
        "draft_id": draft_id,
        "mode": mode,
        "scheduled_ms": scheduled_ms,
        "sent_ms": sent_ms,
        "response_ms": response_ms,
        "http_status": http_status,
        "class": cls,
        "order_id": order_id,
        "accepted_draft_ids": accepted_draft_ids,
        "rank": rank,
        "rank_captured": rank_captured,
        "volume_ahead": volume_ahead,
        "note": note,
    }
    if extra:
        rec.update(extra)
    return rec


def sort_shots(shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort by sent_ms, then rank, then index. Missing times sort last."""

    def key(s: dict[str, Any]) -> tuple:
        sent = s.get("sent_ms")
        rank = s.get("rank")
        index = s.get("index")
        return (
            sent if isinstance(sent, (int, float)) and not isinstance(sent, bool) else 1 << 62,
            rank if isinstance(rank, (int, float)) and not isinstance(rank, bool) else 1 << 30,
            index if isinstance(index, int) and not isinstance(index, bool) else 0,
        )

    return sorted(shots, key=key)


def write_report(path: Path, report: dict[str, Any], token: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = dict(report)
    shots = body.get("shots")
    if isinstance(shots, list):
        body["shots"] = sort_shots(list(shots))
    safe = scrub_obj(body, token)
    path.write_text(json.dumps(safe, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def ensure_skeleton(
    report_dir: str | Path,
    account: str,
    *,
    mode: str = "sequential",
    dry_run: bool = True,
) -> Path:
    path = report_path(report_dir, account)
    if path.is_file():
        return path
    return write_report(path, empty_report(account, mode=mode, dry_run=dry_run))

"""Idempotent morning ledger for the OMS-radar backtest.

One JSON object per line, one line per date. Re-running replaces a date
instead of appending a second copy. The file is rewritten atomically.

No sockets, no broker, no credentials.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable, Mapping


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _read_existing(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    rows: dict[str, dict] = {}
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{line_no} is not JSON") from exc
        date = row.get("date")
        if not isinstance(date, str) or not date:
            raise ValueError(f"{path}:{line_no} has no date")
        rows[date] = row
    return rows


def write_ledger(path: Path | str, rows: Iterable[Mapping]) -> Path:
    """Merge ``rows`` by date and rewrite ``path``. Last row wins for a date.

    Existing dates that this call does not mention are kept. A date passed
    more than once is stored once. Returns the path written.
    """
    dest = Path(path)
    merged = _read_existing(dest)
    for row in rows:
        date = row.get("date")
        if not isinstance(date, str) or not date:
            raise ValueError("ledger row missing date")
        merged[date] = dict(row)
    lines = [
        json.dumps(merged[date], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for date in sorted(merged)
    ]
    text = ("\n".join(lines) + "\n") if lines else ""
    _atomic_write(dest, text)
    return dest

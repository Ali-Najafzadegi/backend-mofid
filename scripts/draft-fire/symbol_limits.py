#!/usr/bin/env python3
"""Read-only broker caps for draft qty/price. POST marketdata + symbols/some (no orders)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Run as scripts/draft-fire/symbol_limits.py from repo root or from this dir.
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from auth import load_token_cache  # noqa: E402
from draft_client import DEFAULT_HOST, DraftClient  # noqa: E402

MARKETDATA_PATH = "/symbols/api/marketdata"
SYMBOLS_SOME_PATH = "/symbols/api/symbols/some"


def _u64(v: object) -> int | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return max(0, v)
    if isinstance(v, float):
        return max(0, int(v))
    if isinstance(v, str) and v.isdigit():
        return int(v)
    return None


def fetch_limits(client: DraftClient, isin: str) -> dict[str, object]:
    query = (
        "query {marketData(request: { isins: [\""
        + isin
        + "\"] }) { symbolIsin symbolName highAllowedPrice lowAllowedPrice }}"
    )
    md = client.request("POST", MARKETDATA_PATH, {"query": query}).json()
    row = md.get("data", {}).get("marketData", [{}])[0] if isinstance(md, dict) else {}
    if not isinstance(row, dict):
        row = {}
    high = _u64(row.get("highAllowedPrice")) or 0
    name = row.get("symbolName") if isinstance(row.get("symbolName"), str) else ""

    some = client.request("POST", SYMBOLS_SOME_PATH, {"isins": [isin]}).json()
    sym = {}
    if isinstance(some, dict):
        syms = some.get("symbols")
        if isinstance(syms, list) and syms and isinstance(syms[0], dict):
            sym = syms[0]
    max_buy = _u64(sym.get("maxValidBuyVolume")) or 0
    if not name and isinstance(sym.get("symbolName"), str):
        name = sym["symbolName"]

    return {
        "isin": isin,
        "symbol_name": name,
        "highAllowedPrice": high,
        "maxValidBuyVolume": max_buy,
    }


def main() -> int:
    p = argparse.ArgumentParser(description="Fetch maxValidBuyVolume and highAllowedPrice (read-only).")
    p.add_argument(
        "--token-cache",
        default="draft-accounts/mine/token-cache",
        help="Path to Bearer token-cache JSON",
    )
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("isins", nargs="+", help="Symbol ISINs")
    args = p.parse_args()

    root = Path.cwd()
    cache = Path(args.token_cache)
    if not cache.is_file():
        cache = root / args.token_cache
    session = load_token_cache(cache)

    out = []
    with DraftClient(session, host=args.host) as client:
        for isin in args.isins:
            out.append(fetch_limits(client, isin.strip()))

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
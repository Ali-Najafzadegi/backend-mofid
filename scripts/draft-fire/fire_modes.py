"""Build the two order bodies. This module does not open sockets."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from config import AppConfig
from redact import prefix_id
from schedule import ShotPlan

BATCH_CREATE_PATH = "/core/api/order/batchCreate"
ORDER_V2_PATH = "/core/api/v2/order"
RANK_PATH = "/core/api/order"
ORDER_FROM = 34
ORDER_MODEL_TYPE = 2
# Engine 1 lab buy (src/buy.rs). Draft-spread v2 stays on ORDER_MODEL_TYPE.
ENGINE1_COMMISSION = 0.003632
ENGINE1_ORDER_MODEL_TYPE = 1
_TEHRAN = ZoneInfo("Asia/Tehran")

# Live posting is decided in run.py by the lab gate. The intent note stays
# "not armed" so a printed plan is never a live send by itself.
SEQUENTIAL_ARMED = False

V2_KEYS = (
    "id",
    "symbolIsin",
    "symbolName",
    "price",
    "quantity",
    "side",
    "validityType",
    "validityDate",
    "orderFrom",
    "orderModelType",
)


@dataclass
class SendIntent:
    mode: str
    method: str
    path: str
    body: dict[str, Any]
    account: str
    group: str
    draft_ids: list[str]
    note: str = ""


def resolved_validity(plan: ShotPlan, cfg: AppConfig) -> int:
    if plan.draft.validity_type is not None:
        return int(plan.draft.validity_type)
    return int(cfg.validity_type)


def resolved_side(plan: ShotPlan, cfg: AppConfig) -> int:
    if plan.draft.side is not None:
        return int(plan.draft.side)
    return int(cfg.side)


def refuse_week_month(plans: list[ShotPlan], cfg: AppConfig) -> str | None:
    for plan in plans:
        vt = resolved_validity(plan, cfg)
        if vt in (5, 6):
            return (
                f"refused: validityType {vt} on slot {plan.slot} "
                "(week/month date is not guessed)"
            )
    return None


def v2_order_dict(plan: ShotPlan, cfg: AppConfig) -> dict[str, Any]:
    """Allowlisted order object. validityDate is omitted when we have no date."""
    vt = resolved_validity(plan, cfg)
    if vt in (5, 6):
        raise ValueError(
            f"refused: validityType {vt} on slot {plan.slot} "
            "(week/month date is not guessed)"
        )
    order: dict[str, Any] = {
        "id": plan.draft_id,
        "symbolIsin": plan.draft.symbol_isin,
        "symbolName": plan.draft.symbol_name,
        "price": plan.draft.price,
        "quantity": int(plan.draft.quantity),
        "side": resolved_side(plan, cfg),
        "validityType": vt,
        "orderFrom": ORDER_FROM,
        "orderModelType": ORDER_MODEL_TYPE,
    }
    extra = set(order) - set(V2_KEYS)
    if extra:
        raise RuntimeError(f"v2 order widened with {sorted(extra)}")
    return order


def v2_body(plan: ShotPlan, cfg: AppConfig) -> dict[str, Any]:
    return {"order": v2_order_dict(plan, cfg)}


def order_create_datetime(when: datetime) -> str:
    """Tehran stamp from src/buy.rs `order_create_datetime`.

    `M/D/YYYY, h:mm:ss AM/PM`: month, day, and hour are not zero-padded.
    Subseconds are dropped. Hour 0 and 12 both print as 12.
    """
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("createDateTime requires an aware Asia/Tehran datetime")
    dt = when.astimezone(_TEHRAN)
    h12 = dt.hour % 12
    if h12 == 0:
        h12 = 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return (
        f"{dt.month}/{dt.day}/{dt.year}, "
        f"{h12}:{dt.minute:02d}:{dt.second:02d} {ampm}"
    )


def engine1_total_value(price: int, quantity: int) -> int:
    """int(round(price * qty * (1 + 0.003632))), matching calc_total_value."""
    return int(round(float(price) * float(quantity) * (1.0 + ENGINE1_COMMISSION)))


def engine1_order(
    price: int,
    quantity: int,
    isin: str,
    symbol_name: str,
    when: datetime,
) -> dict[str, Any]:
    """Engine 1 buy body. No draft id. orderModelType is 1."""
    order: dict[str, Any] = {
        "price": int(price),
        "quantity": int(quantity),
        "side": 0,
        "validityType": 0,
        "createDateTime": order_create_datetime(when),
        "commission": ENGINE1_COMMISSION,
        "symbolIsin": isin,
        "symbolName": symbol_name,
        "orderModelType": ENGINE1_ORDER_MODEL_TYPE,
        "totalValue": engine1_total_value(int(price), int(quantity)),
        "orderFrom": ORDER_FROM,
    }
    if "id" in order:
        raise RuntimeError("engine1 order must not include id")
    return {"order": order}


def engine1_order_bytes(
    price: int,
    quantity: int,
    isin: str,
    symbol_name: str,
    when: datetime,
) -> bytes:
    """Sorted compact JSON, the same bytes serde_json writes."""
    body = engine1_order(price, quantity, isin, symbol_name, when)
    return json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def batch_body(draft_ids: list[str]) -> dict[str, Any]:
    return {
        "draftIds": list(draft_ids),
        "removeDraftAfterCreate": True,
        "orderFrom": ORDER_FROM,
    }


def sequential_intent(plan: ShotPlan, cfg: AppConfig) -> SendIntent:
    body = v2_body(plan, cfg)
    note = (
        "not armed: live POST /core/api/v2/order needs --live --confirm, "
        "dry_run=false, and DRAFT_FIRE_LAB=LAB-SEND-1"
    )
    did = plan.draft_id
    return SendIntent(
        mode="sequential",
        method="POST",
        path=ORDER_V2_PATH,
        body=body,
        account=plan.account,
        group=plan.group,
        draft_ids=[did] if did else [],
        note=note,
    )


def require_single_isin(plans: list[ShotPlan]) -> None:
    """batchCreate accepts one symbol per HTTP request; mixed ISINs get HTTP 200 []."""
    if not plans:
        return
    isins = {p.draft.symbol_isin for p in plans}
    if len(isins) > 1:
        group = plans[0].group
        labels = ", ".join(sorted({f"{p.draft.symbol_name} ({p.draft.symbol_isin})" for p in plans}))
        raise ValueError(
            f"batchCreate group {group!r}: one symbol_isin per batch "
            f"(got {len(isins)}: {labels})"
        )


def batch_create_intent(plans: list[ShotPlan], cfg: AppConfig) -> SendIntent:
    if len({(p.account, p.group_ordinal) for p in plans}) > 1:
        raise ValueError("batch body would include drafts from another group")
    require_single_isin(plans)
    ids = [p.draft_id for p in plans if p.draft_id]
    body = batch_body(ids)
    return SendIntent(
        mode="batchCreate",
        method="POST",
        path=BATCH_CREATE_PATH,
        body=body,
        account=plans[0].account if plans else "",
        group=plans[0].group if plans else "",
        draft_ids=ids,
        note="one batchCreate for this group's mapped draft ids",
    )


def describe_intent(intent: SendIntent) -> str:
    ids = ",".join(prefix_id(i) for i in intent.draft_ids) or "(none)"
    return (
        f"[{intent.mode}] {intent.method} {intent.path} "
        f"account={intent.account} group={intent.group} drafts=[{ids}] "
        f"— {intent.note}"
    )


def refuse_live_batch(*, live: bool, confirm: bool, dry_run: bool) -> str | None:
    """Return an error when the flag pair is incomplete. Lab is checked separately."""
    if dry_run or not live:
        return "refused: send-batch needs --live (and dry_run=false) plus --confirm"
    if not confirm:
        return "refused: send-batch live requires --confirm"
    return None


def refuse_live_sequential(*, live: bool, dry_run: bool) -> str | None:
    if dry_run or not live:
        return None
    if not SEQUENTIAL_ARMED:
        return (
            "not armed: sequential live send needs --live --confirm, "
            "dry_run=false, and DRAFT_FIRE_LAB=LAB-SEND-1"
        )
    return None


def is_loopback_host(host: str) -> bool:
    name = (urlparse(host).hostname or "").lower()
    return name in {"127.0.0.1", "localhost", "::1"}


def lab_batch_block(groups: list[list[ShotPlan]]) -> str | None:
    """LAB-BATCH-1 shape. Call only after the flag gate, before any order socket."""
    present = [g for g in groups if g]
    if len(present) != 1:
        return "LAB-BATCH-1 requires exactly one group"
    plans = present[0]
    if len(plans) != 2:
        return "LAB-BATCH-1 requires exactly two mapped drafts"
    if any(not p.draft_id for p in plans):
        return "LAB-BATCH-1 requires both drafts to be mapped"
    if any(int(p.draft.quantity) != 1 for p in plans):
        return "LAB-BATCH-1 requires quantity 1 on both drafts"
    return None


def lab_send_block(plans: list[ShotPlan], cfg: AppConfig) -> str | None:
    """LAB-SEND-1 shape. Broker hosts are exactly one draft.

    127.0.0.1 may send a rapid series of qty-1 validity-0 drafts so the
    loopback mock can show a later OMS rejection. A broker host cannot.
    """
    if not plans:
        return "LAB-SEND-1 requires exactly one mapped draft"
    for plan in plans:
        if not plan.draft_id:
            return f"LAB-SEND-1: slot {plan.slot} is not mapped"
        if int(plan.draft.quantity) != 1:
            return "LAB-SEND-1 requires quantity 1"
        if resolved_validity(plan, cfg) != 0:
            return "LAB-SEND-1 requires validityType 0"
    if len(plans) != 1 and not is_loopback_host(cfg.host):
        return "LAB-SEND-1 requires exactly one draft"
    return None

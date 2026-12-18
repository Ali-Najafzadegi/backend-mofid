#!/usr/bin/env python3
"""draft-fire CLI. Create and delete are explicit. Orders stay behind the lab gate.

A live order POST needs all of: --live, --confirm, dry_run=false, and
DRAFT_FIRE_LAB exactly LAB-BATCH-1 (send-batch) or LAB-SEND-1 (send-sequential).
Config confirm=true does not count. There is no --force-live.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
from zoneinfo import ZoneInfo

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from auth import load_token_cache
from config import (
    AppConfig,
    default_id_map_path,
    drop_draft_id,
    load_config,
    load_id_map,
    remember_draft,
    save_id_map,
)
from draft_client import DraftClient, HttpResult, summarize_draft
from fire_modes import (
    RANK_PATH,
    V2_KEYS,
    batch_create_intent,
    describe_intent,
    lab_batch_block,
    lab_send_block,
    refuse_week_month,
    sequential_intent,
)
from redact import prefix_id
from report import empty_report, report_path, shot_record, write_report
from schedule import (
    ShotPlan,
    build_shot_plans,
    due_delta,
    format_plan_line,
    parse_fire_at,
    send_style,
    wait_until,
)


def _die(msg: str, code: int = 2) -> None:
    print(msg, file=sys.stderr)
    raise SystemExit(code)


def _map_path(cfg: AppConfig, args: argparse.Namespace) -> Path:
    raw = getattr(args, "id_map", None)
    if raw:
        return Path(raw)
    return default_id_map_path(cfg)


def _default_factory(cfg: AppConfig) -> Callable[[str], DraftClient]:
    def factory(account_name: str) -> DraftClient:
        acct = cfg.account_map().get(account_name)
        if not acct:
            _die(f"account not in config: {account_name}")
        sess = load_token_cache(acct.token_cache)
        if not sess.is_valid():
            print(f"warn: token-cache may be expired for {account_name}", file=sys.stderr)
        return DraftClient(sess, host=cfg.host)

    return factory


def _gate(args: argparse.Namespace, cfg: AppConfig, expected_lab: str) -> str:
    """Return 'live', 'dry', or 'blocked'. Exits before any order socket when refused."""
    if getattr(args, "allow_past", False) and getattr(args, "live", False):
        _die("refused: --allow-past cannot be combined with --live", 2)
    live = bool(getattr(args, "live", False))
    confirm = bool(getattr(args, "confirm", False))
    if live and confirm and not cfg.dry_run:
        lab = __import__("os").environ.get("DRAFT_FIRE_LAB", "")
        if lab != expected_lab:
            _die(f"refused: DRAFT_FIRE_LAB must be exactly {expected_lab}", 2)
        return "live"
    if live or confirm:
        return "blocked"
    return "dry"


def _parse_now(value: str, tz: ZoneInfo) -> datetime:
    text = value.strip()
    if "T" in text:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt
    return parse_fire_at(text, tz=tz)


def _clock(
    args: argparse.Namespace,
    tz_name: str,
    now_fn: Callable[[], datetime] | None,
) -> tuple[Callable[[], datetime], bool]:
    tz = ZoneInfo(tz_name)
    if now_fn is not None:
        return now_fn, True
    stamp = getattr(args, "now", None)
    if stamp:
        frozen = _parse_now(str(stamp), tz)
        return (lambda: frozen), True
    return (lambda: datetime.now(tz)), False


def _await_fire(
    target: datetime,
    now_fn: Callable[[], datetime],
    frozen: bool,
    allow_past: bool,
    sleep_fn: Callable[[float], None],
) -> None:
    delta = due_delta(target, now_fn())
    if delta < 0:
        if not allow_past:
            _die(f"fire_at already past ({target.isoformat()}); not sending", 2)
        return
    if delta == 0:
        return
    if frozen:
        _die(
            f"fire_at is in the future relative to --now ({target.isoformat()}); not sending",
            2,
        )
    print(f"waiting until {target.isoformat()}")
    wait_until(target, now_fn=now_fn, sleep_fn=sleep_fn)


def _selected_plans(cfg: AppConfig, args: argparse.Namespace) -> list[ShotPlan]:
    id_map = load_id_map(_map_path(cfg, args))
    plans = build_shot_plans(
        cfg.groups,
        tz_name=cfg.timezone,
        id_by_key=dict(id_map.get("by_slot") or {}),
    )
    slots = set(args.slot) if getattr(args, "slot", None) else None
    chosen: list[ShotPlan] = []
    for plan in plans:
        if getattr(args, "account", None) and plan.account != args.account:
            continue
        if getattr(args, "group", None) and plan.group != args.group:
            continue
        if slots is not None and plan.slot not in slots:
            continue
        chosen.append(plan)
    return chosen


def _buckets(plans: list[ShotPlan]) -> list[list[ShotPlan]]:
    order: list[tuple[str, str]] = []
    boxes: dict[tuple[str, str], list[ShotPlan]] = {}
    for plan in plans:
        key = (plan.account, plan.group)
        if key not in boxes:
            order.append(key)
            boxes[key] = []
        boxes[key].append(plan)
    out: list[list[ShotPlan]] = []
    for key in order:
        rows = boxes[key]
        rows.sort(key=lambda p: p.index)
        out.append(rows)
    return out


def _clusters(plans: list[ShotPlan], mode: str) -> list[dict[str, Any]]:
    clusters: list[dict[str, Any]] = []
    for plan in plans:
        style = send_style(plan.schedule, mode)
        key = (plan.account, plan.group)
        if (
            clusters
            and style == "rapid"
            and clusters[-1]["style"] == "rapid"
            and clusters[-1]["key"] == key
        ):
            clusters[-1]["plans"].append(plan)
            continue
        clusters.append({"style": style, "key": key, "plans": [plan]})
    return clusters


def _scheduled_ms(plan: ShotPlan) -> int:
    return int(plan.fire_at_dt.timestamp() * 1000)


def _dry_shot(plan: ShotPlan, mode: str) -> dict[str, Any]:
    return shot_record(
        index=plan.index,
        slot=plan.slot,
        account=plan.account,
        group=plan.group,
        symbol_isin=plan.draft.symbol_isin,
        symbol_name=plan.draft.symbol_name,
        draft_id=plan.draft_id,
        mode=mode,
        scheduled_ms=_scheduled_ms(plan),
        sent_ms=None,
        response_ms=None,
        http_status=None,
        cls="dry_run",
        order_id=None,
        rank=None,
        accepted_draft_ids=None,
        rank_captured=False,
        note="dry_run",
    )


def _flush_reports(
    cfg: AppConfig,
    shots: list[dict[str, Any]],
    *,
    mode: str,
    dry_run: bool,
) -> None:
    by_account: dict[str, list[dict[str, Any]]] = {}
    for shot in shots:
        by_account.setdefault(str(shot.get("account") or ""), []).append(shot)
    for account, rows in by_account.items():
        if not account:
            continue
        path = report_path(cfg.report_dir, account)
        if path.is_file():
            try:
                prev = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                prev = None
            if isinstance(prev, dict) and isinstance(prev.get("shots"), list):
                prev["shots"].extend(rows)
                prev["mode"] = mode
                prev["dry_run"] = bool(dry_run) and bool(prev.get("dry_run", True))
                meta = prev.get("meta") if isinstance(prev.get("meta"), dict) else {}
                meta["schema"] = "draft-fire/v2"
                prev["meta"] = meta
                write_report(path, prev)
                print(f"report → {path}")
                continue
        report = empty_report(account, mode=mode, dry_run=dry_run)
        report["shots"] = rows
        write_report(path, report)
        print(f"report → {path}")


def _oms_class(data: Any) -> str:
    if not isinstance(data, dict):
        return "error"
    err = data.get("omsError")
    if isinstance(err, str) and err.strip():
        head = err.split()[0]
        if head.isdigit():
            return head
        return "rejected"
    if isinstance(data.get("isSuccessful")) is False:
        return "rejected"
    return "error"


def _lookup_rank(client: Any, order_id: str) -> tuple[int | None, bool, int | None]:
    path = f"{RANK_PATH}?orderId={quote(order_id, safe='')}"
    try:
        result = client.request("GET", path)
        data = result.json()
    except (OSError, ValueError, ConnectionError):
        return None, False, None
    if result.status >= 400 or not isinstance(data, dict):
        return None, False, None
    rank = data.get("rank")
    if isinstance(rank, bool) or not isinstance(rank, int):
        return None, False, None
    ahead = data.get("volumeAhead")
    volume = ahead if isinstance(ahead, int) and not isinstance(ahead, bool) else None
    return rank, True, volume


def _check_v2_body(body: dict[str, Any]) -> None:
    order = body.get("order")
    if not isinstance(order, dict):
        _die("internal: v2 body missing order", 2)
    extra = set(order) - set(V2_KEYS)
    if extra:
        _die(f"internal: v2 body widened ({', '.join(sorted(extra))})", 2)
    if order.get("orderFrom") != 34 or order.get("orderModelType") != 2:
        _die("internal: v2 orderFrom/orderModelType mismatch", 2)
    if "validityDate" in order and order["validityDate"] is None:
        _die("internal: null validityDate must be omitted", 2)


def _check_batch_body(body: dict[str, Any]) -> None:
    if set(body) != {"draftIds", "removeDraftAfterCreate", "orderFrom"}:
        _die("internal: batch body is not the verified shape", 2)
    if body.get("removeDraftAfterCreate") is not True or body.get("orderFrom") != 34:
        _die("internal: batch body values mismatch", 2)
    if not isinstance(body.get("draftIds"), list):
        _die("internal: draftIds missing", 2)


def _post_v2(
    client: Any,
    plan: ShotPlan,
    cfg: AppConfig,
    id_map: dict[str, Any],
    id_path: Path,
    shots: list[dict[str, Any]],
) -> int:
    """POST one allowlisted order. DELETE the draft only after isSuccessful true.

    Returns 0 on full success, 2 when the order was refused or the draft remains.
    """
    intent = sequential_intent(plan, cfg)
    _check_v2_body(intent.body)
    print(describe_intent(intent))
    sent_ms = int(time.time() * 1000)
    result: HttpResult = client.request("POST", intent.path, intent.body)
    response_ms = sent_ms + max(int(result.elapsed_ms), 0)
    code = 0
    order_id = None
    rank = None
    captured = False
    volume = None
    try:
        data = result.json()
    except ValueError as exc:
        data = None
        cls = "error"
        note = str(exc)
        code = 2
    else:
        oms_id = None
        if (
            result.status < 400
            and isinstance(data, dict)
            and data.get("isSuccessful") is True
            and isinstance(data.get("id"), str)
            and data.get("id")
        ):
            oms_id = str(data["id"])
        if oms_id:
            order_id = oms_id
            delete_result = client.delete_draft(plan.draft_id)
            if delete_result.status < 400:
                drop_draft_id(id_map, str(plan.draft_id))
                id_map["updated_at"] = datetime.now().isoformat()
                save_id_map(id_path, id_map)
                cls = "ok"
                note = "v2 accepted; draft deleted"
            else:
                cls = "ok"
                note = f"v2 accepted but draft DELETE status={delete_result.status}; map kept"
                code = 2
            rank, captured, volume = _lookup_rank(client, oms_id)
        else:
            cls = _oms_class(data) if result.status < 400 else "http_error"
            note = f"v2 not accepted status={result.status} class={cls}; draft kept"
            code = 2
    shots.append(
        shot_record(
            index=plan.index,
            slot=plan.slot,
            account=plan.account,
            group=plan.group,
            symbol_isin=plan.draft.symbol_isin,
            symbol_name=plan.draft.symbol_name,
            draft_id=plan.draft_id,
            mode="sequential",
            scheduled_ms=_scheduled_ms(plan),
            sent_ms=sent_ms,
            response_ms=response_ms,
            http_status=result.status,
            cls=cls,
            order_id=order_id,
            rank=rank,
            accepted_draft_ids=None,
            rank_captured=captured,
            volume_ahead=volume,
            note=note,
        )
    )
    print(
        f"  class={cls} http={result.status} slot={plan.slot} "
        f"draft={prefix_id(plan.draft_id)} order={prefix_id(order_id)}"
    )
    return code


def _post_batch(
    client: Any,
    plans: list[ShotPlan],
    cfg: AppConfig,
    id_map: dict[str, Any],
    id_path: Path,
    shots: list[dict[str, Any]],
) -> int:
    intent = batch_create_intent(plans, cfg)
    _check_batch_body(intent.body)
    print(describe_intent(intent))
    sent_ms = int(time.time() * 1000)
    result: HttpResult = client.request("POST", intent.path, intent.body)
    response_ms = sent_ms + max(int(result.elapsed_ms), 0)
    accepted: list[str] | None = None
    note = ""
    code = 0
    try:
        data = result.json()
    except ValueError as exc:
        data = None
        note = str(exc)
        code = 2
    if code == 0:
        if result.status >= 400 or not isinstance(data, list) or any(not isinstance(x, str) for x in data):
            note = "batchCreate response was not a JSON list of draft ids; deleted nothing"
            code = 2
        else:
            accepted = list(data)
            expected = len(intent.draft_ids)
            if len(accepted) == 0:
                note = (
                    "batchCreate rejected all drafts (HTTP 200 empty list); drafts kept"
                )
                code = 2
            elif len(accepted) < expected:
                note = (
                    f"batchCreate partial accept {len(accepted)}/{expected}; "
                    "unaccepted drafts kept"
                )
                code = 2
            else:
                note = "batchCreate accepted list"
    accepted_set = set(accepted or [])
    if accepted is not None:
        for plan in plans:
            if plan.draft_id in accepted_set:
                drop_draft_id(id_map, str(plan.draft_id))
        if accepted_set:
            id_map["updated_at"] = datetime.now().isoformat()
            save_id_map(id_path, id_map)
    for plan in plans:
        if accepted is None:
            cls = "error"
        elif plan.draft_id in accepted_set:
            cls = "accepted"
        elif not accepted_set:
            cls = "rejected"
        else:
            cls = "partial"
        shots.append(
            shot_record(
                index=plan.index,
                slot=plan.slot,
                account=plan.account,
                group=plan.group,
                symbol_isin=plan.draft.symbol_isin,
                symbol_name=plan.draft.symbol_name,
                draft_id=plan.draft_id,
                mode="batchCreate",
                scheduled_ms=_scheduled_ms(plan),
                sent_ms=sent_ms,
                response_ms=response_ms,
                http_status=result.status,
                cls=cls,
                order_id=None,
                rank=None,
                accepted_draft_ids=accepted,
                rank_captured=False,
                note=note,
            )
        )
    shown = ",".join(prefix_id(x) for x in (accepted or [])) or "(none)"
    row_cls = "error" if accepted is None or code != 0 else "batch"
    print(f"  class={row_cls} http={result.status} accepted=[{shown}]")
    if code != 0 and note:
        print(f"  note: {note}", file=sys.stderr)
    return code


def _open_account(pool: dict[str, Any], factory: Callable[[str], Any], account: str) -> Any:
    if account not in pool:
        client = factory(account).__enter__()
        pool[account] = client
        client.warmup()
    return pool[account]


def _close_pool(pool: dict[str, Any]) -> None:
    for client in pool.values():
        try:
            client.__exit__(None, None, None)
        except Exception:
            try:
                client.close()
            except Exception:
                pass


def cmd_list(
    cfg: AppConfig,
    args: argparse.Namespace,
    *,
    client_factory: Callable[[str], Any] | None = None,
) -> int:
    try:
        accounts = cfg.resolve_account(getattr(args, "account", None))
    except KeyError as exc:
        _die(str(exc))
    if not accounts:
        _die("no accounts in config")
    factory = client_factory or _default_factory(cfg)
    for acct in accounts:
        with factory(acct.name) as client:
            client.warmup()
            drafts = client.list_drafts()
        print(f"== {acct.name}: {len(drafts)} draft(s) ==")
        for row in drafts:
            summary = summarize_draft(row)
            print(
                f"  {summary['id']}  {summary['isin']}  {summary['name']}  "
                f"px={summary['price']} qty={summary['qty']} side={summary['side']}"
            )
    return 0


def cmd_create(
    cfg: AppConfig,
    args: argparse.Namespace,
    *,
    client_factory: Callable[[str], Any] | None = None,
) -> int:
    id_path = _map_path(cfg, args)
    id_map = load_id_map(id_path)
    rows: list[tuple[Any, Any, int]] = []
    for group in cfg.groups:
        if getattr(args, "group", None) and group.name != args.group:
            continue
        if getattr(args, "account", None) and group.account != args.account:
            continue
        for index, draft in enumerate(group.drafts):
            if getattr(args, "slot", None) and draft.slot not in set(args.slot):
                continue
            rows.append((group, draft, index))
    if not rows:
        _die("create: no drafts selected")
    if not getattr(args, "commit_create", False):
        for group, draft, _index in rows:
            mapped = (id_map.get("by_slot") or {}).get(draft.slot or "")
            if mapped:
                print(f"skip mapped slot={draft.slot} draft={prefix_id(mapped)}")
            else:
                print(
                    f"dry-run create slot={draft.slot} {draft.symbol_isin} "
                    f"qty={draft.quantity} px={draft.price}"
                )
        print("dry-run: no create POST (pass --commit-create)")
        return 0

    by_account: dict[str, list[tuple[Any, Any, int]]] = {}
    for group, draft, index in rows:
        by_account.setdefault(group.account, []).append((group, draft, index))
    factory = client_factory or _default_factory(cfg)
    for account, pending in by_account.items():
        todo = [
            item
            for item in pending
            if (item[1].slot or "") not in (id_map.get("by_slot") or {})
        ]
        for group, draft, _index in pending:
            mapped = (id_map.get("by_slot") or {}).get(draft.slot or "")
            if mapped:
                print(f"skip mapped slot={draft.slot} draft={prefix_id(mapped)}")
        if not todo:
            continue
        with factory(account) as client:
            client.warmup()
            for group, draft, index in todo:
                if (draft.slot or "") in (id_map.get("by_slot") or {}):
                    print(f"skip mapped slot={draft.slot}")
                    continue
                side = draft.side if draft.side is not None else cfg.side
                validity = draft.validity_type if draft.validity_type is not None else cfg.validity_type
                response = client.create_draft(
                    symbol_isin=draft.symbol_isin,
                    symbol_name=draft.symbol_name,
                    price=draft.price,
                    quantity=draft.quantity,
                    side=side,
                    validity_type=validity,
                    order_model_type=2,
                )
                draft_id = str(response["id"])
                remember_draft(
                    id_path,
                    id_map,
                    {
                        "slot": draft.slot,
                        "account": account,
                        "group": group.name,
                        "index": index,
                        "draft_id": draft_id,
                        "symbol_isin": draft.symbol_isin,
                        "symbol_name": draft.symbol_name,
                        "price": draft.price,
                        "quantity": draft.quantity,
                        "side": side,
                        "created_at": datetime.now().isoformat(),
                    },
                )
                print(f"created slot={draft.slot} draft={prefix_id(draft_id)}")
    print(f"id-map → {id_path}")
    return 0


def _delete_targets(
    cfg: AppConfig, args: argparse.Namespace, id_map: dict[str, Any]
) -> list[tuple[str, str, str | None]]:
    explicit = bool(getattr(args, "account", None) or getattr(args, "group", None) or getattr(args, "slot", None))
    ids = [str(x) for x in (getattr(args, "ids", None) or [])]
    if not explicit and not ids:
        _die("delete needs --account, --group, --slot, or --ids", 2)
    found: list[tuple[str, str, str | None]] = []
    if explicit:
        wanted_slots = set(args.slot) if getattr(args, "slot", None) else None
        for group in cfg.groups:
            if getattr(args, "account", None) and group.account != args.account:
                continue
            if getattr(args, "group", None) and group.name != args.group:
                continue
            for draft in group.drafts:
                if wanted_slots is not None and draft.slot not in wanted_slots:
                    continue
                mapped = (id_map.get("by_slot") or {}).get(draft.slot or "")
                if not mapped:
                    print(f"no mapped id for slot={draft.slot}")
                    continue
                found.append((group.account, mapped, draft.slot))
    for draft_id in ids:
        slot = (id_map.get("by_id") or {}).get(draft_id)
        account = None
        for record in id_map.get("drafts") or []:
            if isinstance(record, dict) and record.get("draft_id") == draft_id:
                account = record.get("account")
                break
        if not account:
            account = getattr(args, "account", None)
        if not account:
            _die(f"delete id {prefix_id(draft_id)} is not in the map; pass --account", 2)
        found.append((str(account), draft_id, slot if isinstance(slot, str) else None))
    uniq: list[tuple[str, str, str | None]] = []
    seen: set[tuple[str, str]] = set()
    for account, draft_id, slot in found:
        key = (account, draft_id)
        if key in seen:
            continue
        seen.add(key)
        uniq.append((account, draft_id, slot))
    return uniq


def cmd_delete(
    cfg: AppConfig,
    args: argparse.Namespace,
    *,
    client_factory: Callable[[str], Any] | None = None,
) -> int:
    id_path = _map_path(cfg, args)
    id_map = load_id_map(id_path)
    targets = _delete_targets(cfg, args, id_map)
    if not targets:
        print("nothing to delete")
        return 0
    if not getattr(args, "commit_delete", False):
        for account, draft_id, slot in targets:
            print(
                f"dry-run delete account={account} slot={slot or '-'} draft={prefix_id(draft_id)}"
            )
        print("dry-run: no DELETE (pass --commit-delete)")
        return 0
    by_account: dict[str, list[tuple[str, str | None]]] = {}
    for account, draft_id, slot in targets:
        by_account.setdefault(account, []).append((draft_id, slot))
    factory = client_factory or _default_factory(cfg)
    changed = False
    for account, rows in by_account.items():
        with factory(account) as client:
            client.warmup()
            draft_ids = [draft_id for draft_id, _slot in rows]
            if getattr(args, "batch", False) and len(draft_ids) > 1:
                result = client.delete_batch(draft_ids)
                print(
                    f"{account}: batch-delete n={len(draft_ids)} status={result.status} "
                    f"ids={[prefix_id(x) for x in draft_ids]}"
                )
                if result.status < 400:
                    for draft_id in draft_ids:
                        drop_draft_id(id_map, draft_id)
                        changed = True
                else:
                    print(f"{account}: non-2xx; id-map kept", file=sys.stderr)
                continue
            for draft_id, slot in rows:
                result = client.delete_draft(draft_id)
                print(
                    f"{account}: delete slot={slot or '-'} draft={prefix_id(draft_id)} "
                    f"status={result.status}"
                )
                if result.status < 400:
                    drop_draft_id(id_map, draft_id)
                    changed = True
                else:
                    print(
                        f"{account}: status={result.status}; keeping map row for {prefix_id(draft_id)}",
                        file=sys.stderr,
                    )
    if changed:
        id_map["updated_at"] = datetime.now().isoformat()
        save_id_map(id_path, id_map)
    print(f"id-map → {id_path}")
    return 0


def cmd_arm(
    cfg: AppConfig,
    args: argparse.Namespace,
    *,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    id_map = load_id_map(_map_path(cfg, args))
    plans = build_shot_plans(
        cfg.groups,
        tz_name=cfg.timezone,
        id_by_key=dict(id_map.get("by_slot") or {}),
    )
    print(f"schedule ({len(plans)} shot(s), mode={cfg.mode}, dry_run={cfg.dry_run}):")
    for plan in plans:
        print(f"  [{send_style(plan.schedule, cfg.mode)}] {format_plan_line(plan)}")
    if not getattr(args, "wait", False):
        return 0
    clock, frozen = _clock(args, cfg.timezone, now_fn)
    pause = sleep_fn or time.sleep
    if cfg.mode == "batchCreate":
        for bucket in _buckets(plans):
            _await_fire(bucket[0].fire_at_dt, clock, frozen, False, pause)
            intent = batch_create_intent([p for p in bucket if p.draft_id], cfg)
            print(describe_intent(intent))
            print("  arm does not send orders")
        return 0
    for cluster in _clusters(plans, cfg.mode):
        if cluster["style"] == "rapid":
            _await_fire(cluster["plans"][0].fire_at_dt, clock, frozen, False, pause)
            for plan in cluster["plans"]:
                _print_single_intent(plan, cfg)
                print("  arm does not send orders")
        else:
            for plan in cluster["plans"]:
                _await_fire(plan.fire_at_dt, clock, frozen, False, pause)
                _print_single_intent(plan, cfg)
                print("  arm does not send orders")
    return 0


def _print_single_intent(plan: ShotPlan, cfg: AppConfig) -> None:
    try:
        print(describe_intent(sequential_intent(plan, cfg)))
    except ValueError as exc:
        print(f"  refused slot={plan.slot}: {exc}")


def cmd_send_batch(
    cfg: AppConfig,
    args: argparse.Namespace,
    *,
    client_factory: Callable[[str], Any] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    if cfg.mode != "batchCreate":
        _die("send-batch requires mode batchCreate", 2)
    decision = _gate(args, cfg, "LAB-BATCH-1")
    plans = _selected_plans(cfg, args)
    buckets: list[list[ShotPlan]] = []
    for bucket in _buckets(plans):
        for plan in bucket:
            if not plan.draft_id:
                print(f"skip unmapped slot={plan.slot}")
        mapped = [plan for plan in bucket if plan.draft_id]
        if mapped:
            buckets.append(mapped)
    if decision == "live":
        week = refuse_week_month([p for bucket in buckets for p in bucket], cfg)
        if week:
            _die(week, 2)
        shape = lab_batch_block(buckets)
        if shape:
            _die(shape, 2)
    clock, frozen = _clock(args, cfg.timezone, now_fn)
    pause = sleep_fn or time.sleep
    allow_past = bool(getattr(args, "allow_past", False))
    shots: list[dict[str, Any]] = []
    if decision != "live":
        for bucket in buckets:
            _await_fire(bucket[0].fire_at_dt, clock, frozen, allow_past, pause)
            print(describe_intent(batch_create_intent(bucket, cfg)))
            print("  dry-run: not sending")
            for plan in bucket:
                shots.append(_dry_shot(plan, "batchCreate"))
        if shots:
            _flush_reports(cfg, shots, mode="batchCreate", dry_run=True)
        if decision == "blocked":
            print(
                "not live: need --live and --confirm with dry_run=false "
                "and DRAFT_FIRE_LAB=LAB-BATCH-1",
                file=sys.stderr,
            )
            return 2
        print("dry-run: no order POST")
        return 0

    id_path = _map_path(cfg, args)
    id_map = load_id_map(id_path)
    factory = client_factory or _default_factory(cfg)
    pool: dict[str, Any] = {}
    code = 0
    try:
        for bucket in buckets:
            _await_fire(bucket[0].fire_at_dt, clock, frozen, allow_past, pause)
            client = _open_account(pool, factory, bucket[0].account)
            code = max(code, _post_batch(client, bucket, cfg, id_map, id_path, shots))
    finally:
        _close_pool(pool)
    if shots:
        _flush_reports(cfg, shots, mode="batchCreate", dry_run=False)
    return code


def cmd_send_sequential(
    cfg: AppConfig,
    args: argparse.Namespace,
    *,
    client_factory: Callable[[str], Any] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    if cfg.mode == "batchCreate":
        _die(
            "send-sequential refuses mode batchCreate "
            "(that group is one batchCreate, not many single orders)",
            2,
        )
    decision = _gate(args, cfg, "LAB-SEND-1")
    plans = _selected_plans(cfg, args)
    for plan in plans:
        if not plan.draft_id:
            print(f"skip unmapped slot={plan.slot}")
    mapped = [plan for plan in plans if plan.draft_id]
    if decision == "live":
        week = refuse_week_month(mapped, cfg)
        if week:
            _die(week, 2)
        shape = lab_send_block(mapped, cfg)
        if shape:
            _die(shape, 2)
    clock, frozen = _clock(args, cfg.timezone, now_fn)
    pause = sleep_fn or time.sleep
    allow_past = bool(getattr(args, "allow_past", False))
    clusters = _clusters(mapped, cfg.mode)
    shots: list[dict[str, Any]] = []
    if decision != "live":
        for cluster in clusters:
            if cluster["style"] == "rapid":
                _await_fire(cluster["plans"][0].fire_at_dt, clock, frozen, allow_past, pause)
            for plan in cluster["plans"]:
                if cluster["style"] != "rapid":
                    _await_fire(plan.fire_at_dt, clock, frozen, allow_past, pause)
                _print_single_intent(plan, cfg)
                print("  dry-run: not sending")
                shots.append(_dry_shot(plan, "sequential"))
        if shots:
            _flush_reports(cfg, shots, mode="sequential", dry_run=True)
        if decision == "blocked":
            print(
                "not live: need --live and --confirm with dry_run=false "
                "and DRAFT_FIRE_LAB=LAB-SEND-1",
                file=sys.stderr,
            )
            return 2
        print("dry-run: no order POST")
        return 0

    id_path = _map_path(cfg, args)
    id_map = load_id_map(id_path)
    factory = client_factory or _default_factory(cfg)
    pool: dict[str, Any] = {}
    code = 0
    try:
        for cluster in clusters:
            if cluster["style"] == "rapid":
                _await_fire(cluster["plans"][0].fire_at_dt, clock, frozen, allow_past, pause)
                for index, plan in enumerate(cluster["plans"]):
                    client = _open_account(pool, factory, plan.account)
                    code = max(code, _post_v2(client, plan, cfg, id_map, id_path, shots))
                    if index + 1 < len(cluster["plans"]) and plan.spacing_ms > 0:
                        pause(plan.spacing_ms / 1000.0)
            else:
                for plan in cluster["plans"]:
                    _await_fire(plan.fire_at_dt, clock, frozen, allow_past, pause)
                    client = _open_account(pool, factory, plan.account)
                    code = max(code, _post_v2(client, plan, cfg, id_map, id_path, shots))
    finally:
        _close_pool(pool)
    if shots:
        _flush_reports(cfg, shots, mode="sequential", dry_run=False)
    return code


def cmd_report(cfg: AppConfig, args: argparse.Namespace) -> int:
    account = getattr(args, "account", None)
    if not account:
        if len(cfg.accounts) != 1:
            _die("report needs --account")
        account = cfg.accounts[0].name
    path = report_path(cfg.report_dir, account)
    if not path.is_file():
        _die(f"no report at {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    schema = (data.get("meta") or {}).get("schema") if isinstance(data.get("meta"), dict) else None
    shots = data.get("shots") if isinstance(data.get("shots"), list) else []
    print(f"report schema={schema} account={account} shots={len(shots)}")
    for shot in shots:
        accepted = shot.get("accepted_draft_ids") or []
        shown = ",".join(prefix_id(x) for x in accepted) if accepted else "-"
        print(
            f"  class={shot.get('class')} slot={shot.get('slot')} "
            f"draft={prefix_id(shot.get('draft_id'))} order={prefix_id(shot.get('order_id'))} "
            f"rank={shot.get('rank')} accepted=[{shown}]"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="draft-fire",
        description="Separate draft → order motor. Does not start the Rust engine.",
    )
    parser.add_argument("-c", "--config", required=True, help="TOML or JSON config")
    parser.add_argument("--id-map", default=None, help="slot ↔ draft id JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    cmd = sub.add_parser("list", help="GET drafts for one account")
    cmd.add_argument("--account", default=None)

    cmd = sub.add_parser("create", help="POST drafts only with --commit-create")
    cmd.add_argument("--group", default=None)
    cmd.add_argument("--account", default=None)
    cmd.add_argument("--slot", action="append", default=None)
    cmd.add_argument("--commit-create", action="store_true")

    cmd = sub.add_parser("delete", help="DELETE mapped slot ids only with --commit-delete")
    cmd.add_argument("--account", default=None)
    cmd.add_argument("--group", default=None)
    cmd.add_argument("--slot", action="append", default=None)
    cmd.add_argument("--ids", nargs="*", default=None)
    cmd.add_argument("--commit-delete", action="store_true")
    cmd.add_argument("--batch", action="store_true")

    cmd = sub.add_parser("arm", aliases=["schedule"], help="print the schedule; never POSTs an order")
    cmd.add_argument("--wait", action="store_true")
    cmd.add_argument("--now", default=None, help="frozen clock HH:MM:SS.mmm or ISO")

    cmd = sub.add_parser("send-batch", help="one batchCreate per group at that group's fire_at")
    cmd.add_argument("--live", action="store_true")
    cmd.add_argument("--confirm", action="store_true")
    cmd.add_argument("--allow-past", action="store_true")
    cmd.add_argument("--now", default=None)
    cmd.add_argument("--group", default=None)
    cmd.add_argument("--account", default=None)
    cmd.add_argument("--slot", action="append", default=None)

    cmd = sub.add_parser("send-sequential", help="rapid or per-draft v2 orders")
    cmd.add_argument("--live", action="store_true")
    cmd.add_argument("--confirm", action="store_true")
    cmd.add_argument("--allow-past", action="store_true")
    cmd.add_argument("--now", default=None)
    cmd.add_argument("--group", default=None)
    cmd.add_argument("--account", default=None)
    cmd.add_argument("--slot", action="append", default=None)

    cmd = sub.add_parser("report", help="print a saved report with draft-id prefixes")
    cmd.add_argument("--account", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        _die(str(exc))
    if not Path(cfg.report_dir).is_absolute():
        repo = _HERE.parents[1]
        cfg.report_dir = str((repo / cfg.report_dir).resolve())
    commands = {
        "list": cmd_list,
        "create": cmd_create,
        "delete": cmd_delete,
        "arm": cmd_arm,
        "schedule": cmd_arm,
        "send-batch": cmd_send_batch,
        "send-sequential": cmd_send_sequential,
        "report": cmd_report,
    }
    return int(commands[args.cmd](cfg, args))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        raise SystemExit(0)

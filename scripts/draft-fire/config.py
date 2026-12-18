"""Load and validate draft-fire TOML or JSON config. Id map is slot ↔ draft id."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_DRAFTS = 50
SCHEDULES = ("group", "rapid", "per_draft")
MODES = ("sequential", "batchCreate")


@dataclass
class AccountCfg:
    name: str
    token_cache: str
    headers_file: str | None = None


@dataclass
class DraftCfg:
    symbol_isin: str
    symbol_name: str
    price: int | float
    quantity: int
    side: int | None = None
    fire_at: str | None = None
    validity_type: int | None = None
    order_model_type: int | None = None
    # Stable identity. If omitted in the file, load assigns "{group}:{index}".
    # That derived slot changes when the draft is reordered — set slot explicitly.
    slot: str | None = None


@dataclass
class GroupCfg:
    name: str
    account: str
    schedule: str = "group"  # group | rapid | per_draft
    fire_at: str | None = None
    spacing_ms: int = 0
    drafts: list[DraftCfg] = field(default_factory=list)


@dataclass
class AppConfig:
    host: str = "https://api-mts.orbis.easytrader.ir"
    mode: str = "sequential"  # sequential | batchCreate
    dry_run: bool = True
    confirm: bool = False  # ignored by the send gate; CLI --confirm is required
    remove_draft_after_create: bool = True
    order_from: int = 34
    order_model_type: int = 2
    side: int = 0
    validity_type: int = 0
    report_dir: str = "reports/draft-fire"
    timezone: str = "Asia/Tehran"
    accounts: list[AccountCfg] = field(default_factory=list)
    groups: list[GroupCfg] = field(default_factory=list)
    path: Path | None = None

    def account_map(self) -> dict[str, AccountCfg]:
        return {a.name: a for a in self.accounts}

    def resolve_account(self, name: str | None) -> list[AccountCfg]:
        if name:
            m = self.account_map()
            if name not in m:
                raise KeyError(f"account not in config: {name}")
            return [m[name]]
        return list(self.accounts)


def empty_id_map() -> dict[str, Any]:
    return {"updated_at": "", "by_slot": {}, "by_id": {}, "drafts": []}


def _load_raw(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(text)
    elif suffix in {".toml", ".tml"}:
        data = _loads_toml(text)
    else:
        try:
            data = _loads_toml(text)
        except Exception:
            data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"config root must be an object: {path}")
    return data


def _loads_toml(text: str) -> dict[str, Any]:
    try:
        import tomllib  # py311+
    except ModuleNotFoundError:
        import toml as tomllib  # type: ignore

        data = tomllib.loads(text)  # type: ignore[attr-defined]
    else:
        data = tomllib.loads(text)
    if not isinstance(data, dict):
        raise ValueError("config root must be an object")
    return data


def _require_qty(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{where}: quantity must be an integer >= 1")
    return value


def _require_price(value: Any, where: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{where}: price must be a number > 0")
    return value


def _require_bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{where} must be a boolean")
    return value


def _require_side(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
        raise ValueError(f"{where}: side must be 0 (buy) or 1 (sell)")
    return value


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _draft_from(d: dict[str, Any], where: str) -> DraftCfg:
    isin = d.get("symbol_isin") or d.get("isin") or d.get("symbolIsin")
    name = d.get("symbol_name") or d.get("name") or d.get("symbolName")
    if not isin or not name:
        raise ValueError(f"{where}: draft needs symbol_isin and symbol_name")
    if "price" not in d or ("quantity" not in d and "qty" not in d):
        raise ValueError(f"{where}: draft needs price and quantity")
    slot_raw = d.get("slot")
    slot = str(slot_raw).strip() if isinstance(slot_raw, str) and slot_raw.strip() else None
    side = _require_side(d["side"], where) if d.get("side") is not None else None
    validity = d.get("validity_type", d.get("validityType"))
    omt = d.get("order_model_type", d.get("orderModelType"))
    fire_at = d.get("fire_at")
    return DraftCfg(
        symbol_isin=str(isin),
        symbol_name=str(name),
        price=_require_price(d["price"], where),
        quantity=_require_qty(d.get("quantity", d.get("qty")), where),
        side=side,
        fire_at=None if _blank(fire_at) else str(fire_at),
        validity_type=int(validity) if validity is not None else None,
        order_model_type=int(omt) if omt is not None else None,
        slot=slot,
    )


def _validate(cfg: AppConfig) -> None:
    if cfg.mode not in MODES:
        raise ValueError(
            f"mode must be one of {MODES} (schedule is group|rapid|per_draft, not a mode)"
        )
    if cfg.order_from != 34:
        raise ValueError("order_from must be 34")
    if cfg.order_model_type != 2:
        raise ValueError("order_model_type must be 2")
    if cfg.remove_draft_after_create is not True:
        raise ValueError("remove_draft_after_create must be true")
    _require_side(cfg.side, "config")
    if not isinstance(cfg.validity_type, int) or isinstance(cfg.validity_type, bool):
        raise ValueError("validity_type must be an integer")
    names: set[str] = set()
    for acct in cfg.accounts:
        if not acct.name or not acct.token_cache:
            raise ValueError("account needs name and token_cache")
        if acct.name in names:
            raise ValueError(f"duplicate account name: {acct.name}")
        names.add(acct.name)
    total = sum(len(g.drafts) for g in cfg.groups)
    if total > MAX_DRAFTS:
        raise ValueError(f"at most {MAX_DRAFTS} drafts in one config (got {total})")
    slots: set[str] = set()
    seen_groups: set[tuple[str, str]] = set()
    for g in cfg.groups:
        if not g.name:
            raise ValueError("group needs a name")
        if not g.account or g.account not in names:
            raise ValueError(f"group {g.name!r}: unknown account {g.account!r}")
        group_key = (g.account, g.name)
        if group_key in seen_groups:
            raise ValueError(
                f"duplicate group name {g.name!r} on account {g.account!r}"
            )
        seen_groups.add(group_key)
        if g.schedule not in SCHEDULES:
            raise ValueError(
                f"group {g.name!r}: schedule must be one of {SCHEDULES} "
                "(mode stays sequential|batchCreate)"
            )
        if g.spacing_ms < 0 or not isinstance(g.spacing_ms, int) or isinstance(g.spacing_ms, bool):
            raise ValueError(f"group {g.name!r}: spacing_ms must be an integer >= 0")
        if cfg.mode == "batchCreate" and g.schedule != "group":
            raise ValueError(
                f"group {g.name!r}: mode batchCreate requires schedule group "
                "(one batch at the group fire_at)"
            )
        if cfg.mode == "batchCreate" and g.drafts:
            isins = {d.symbol_isin for d in g.drafts}
            if len(isins) > 1:
                raise ValueError(
                    f"group {g.name!r}: mode batchCreate requires one symbol_isin "
                    f"per group (got {len(isins)}: {', '.join(sorted(isins))})"
                )
        if g.schedule in {"group", "rapid"} and _blank(g.fire_at):
            raise ValueError(f"group {g.name!r}: fire_at is required for schedule {g.schedule}")
        if g.schedule == "group":
            g.fire_at = str(g.fire_at)
        if g.schedule == "rapid":
            g.fire_at = str(g.fire_at)
        for i, d in enumerate(g.drafts):
            where = f"group {g.name!r} draft[{i}]"
            if g.schedule == "per_draft" and _blank(d.fire_at):
                raise ValueError(f"{where}: fire_at is required for schedule per_draft")
            if not d.slot:
                # Documented: reordering the file changes this identity.
                d.slot = f"{g.name}:{i}"
            if d.slot in slots:
                raise ValueError(f"duplicate slot: {d.slot}")
            slots.add(d.slot)
            if d.order_model_type not in (None, 2):
                raise ValueError(f"{where}: order_model_type must be 2")


def load_config(path: str | Path) -> AppConfig:
    p = Path(path)
    raw = _load_raw(p)
    if "dry_run" in raw:
        dry_run = _require_bool(raw["dry_run"], "dry_run")
    else:
        dry_run = True
    cfg = AppConfig(
        host=str(raw.get("host") or AppConfig.host),
        mode=str(raw.get("mode") or "sequential"),
        dry_run=dry_run,
        confirm=bool(raw.get("confirm", False)),
        remove_draft_after_create=bool(raw.get("remove_draft_after_create", True)),
        order_from=int(raw.get("order_from", 34)),
        order_model_type=int(raw.get("order_model_type", 2)),
        side=int(raw.get("side", 0)),
        validity_type=int(raw.get("validity_type", 0)),
        report_dir=str(raw.get("report_dir") or "reports/draft-fire"),
        timezone=str(raw.get("timezone") or "Asia/Tehran"),
        path=p,
    )
    for a in raw.get("accounts") or []:
        if not isinstance(a, dict):
            raise ValueError("accounts entries must be tables")
        name = a.get("name")
        tc = a.get("token_cache")
        if not name or not tc:
            raise ValueError("account needs name and token_cache")
        cfg.accounts.append(
            AccountCfg(
                name=str(name),
                token_cache=str(tc),
                headers_file=a.get("headers_file"),
            )
        )
    for g in raw.get("groups") or []:
        if not isinstance(g, dict):
            raise ValueError("groups entries must be tables")
        gname = str(g.get("name") or "")
        drafts_raw = g.get("drafts") or []
        drafts = [
            _draft_from(d, f"group {gname!r}")
            for d in drafts_raw
            if isinstance(d, dict)
        ]
        if len(drafts) != len(drafts_raw):
            raise ValueError(f"group {gname!r}: drafts must be tables")
        spacing = g.get("spacing_ms") if g.get("spacing_ms") is not None else 0
        cfg.groups.append(
            GroupCfg(
                name=gname,
                account=str(g.get("account") or ""),
                schedule=str(g.get("schedule") or "group"),
                fire_at=None if _blank(g.get("fire_at")) else str(g.get("fire_at")),
                spacing_ms=int(spacing),
                drafts=drafts,
            )
        )
    _validate(cfg)
    return cfg


def save_id_map(path: Path, mapping: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": mapping.get("updated_at") or datetime.now().isoformat(),
        "by_slot": dict(mapping.get("by_slot") or {}),
        "by_id": dict(mapping.get("by_id") or {}),
        "drafts": list(mapping.get("drafts") or []),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def load_id_map(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return empty_id_map()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return empty_id_map()
    by_slot = data.get("by_slot") if isinstance(data.get("by_slot"), dict) else {}
    by_id = data.get("by_id") if isinstance(data.get("by_id"), dict) else {}
    by_slot = {str(k): str(v) for k, v in by_slot.items()}
    by_id = {str(k): str(v) for k, v in by_id.items()}
    if by_slot and not by_id:
        by_id = {v: k for k, v in by_slot.items()}
    if by_id and not by_slot:
        by_slot = {v: k for k, v in by_id.items()}
    drafts = data.get("drafts") if isinstance(data.get("drafts"), list) else []
    drafts = [d for d in drafts if isinstance(d, dict)]
    return {
        "updated_at": str(data.get("updated_at") or ""),
        "by_slot": by_slot,
        "by_id": by_id,
        "drafts": drafts,
    }


def remember_draft(path: Path, id_map: dict[str, Any], record: dict[str, Any]) -> None:
    """Persist slot → id and id → slot immediately after a successful create."""
    slot = str(record["slot"])
    did = str(record["draft_id"])
    by_slot: dict[str, str] = id_map.setdefault("by_slot", {})
    by_id: dict[str, str] = id_map.setdefault("by_id", {})
    old = by_slot.get(slot)
    if old and old != did:
        by_id.pop(old, None)
    by_slot[slot] = did
    by_id[did] = slot
    kept = [
        d
        for d in id_map.get("drafts") or []
        if isinstance(d, dict) and d.get("slot") != slot and d.get("draft_id") != did
    ]
    kept.append(record)
    id_map["drafts"] = kept
    id_map["updated_at"] = datetime.now().isoformat()
    save_id_map(path, id_map)


def drop_draft_id(id_map: dict[str, Any], draft_id: str) -> None:
    by_slot: dict[str, str] = id_map.setdefault("by_slot", {})
    by_id: dict[str, str] = id_map.setdefault("by_id", {})
    slot = by_id.pop(draft_id, None)
    if slot:
        by_slot.pop(slot, None)
    else:
        for s, i in list(by_slot.items()):
            if i == draft_id:
                by_slot.pop(s, None)
    id_map["drafts"] = [
        d
        for d in id_map.get("drafts") or []
        if not (isinstance(d, dict) and d.get("draft_id") == draft_id)
    ]


def default_id_map_path(cfg: AppConfig) -> Path:
    return Path(cfg.report_dir) / "id-map.json"

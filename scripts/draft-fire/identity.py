"""Identity gate for a draft-fire account directory.

Draft credentials stay in ``draft-accounts/<name>``. They must not reuse a
morning-engine national id, must not use morning key names, and must not
live under the morning accounts directory. This module does not call the
network and does not read the repo ``.env``.
"""

from __future__ import annotations

import re
from pathlib import Path

class IdentityError(Exception):
    pass


_ENGINE_NAME = re.compile(r"^A[1-9][0-9]?$")

_MSG_SYMLINK = "refusing symlink"
_MSG_MORNING_DIR = "refusing morning account directory"
_MSG_DUP = "this national id is already engine 1"
_MSG_BROKER_KEY = "draft env must not use BROKER_USER"
_MSG_NAME = "invalid account name"
_MSG_NATIONAL = "DRAFT_NATIONAL_ID is empty"
_MSG_PASS = "DRAFT_PASS is empty"
_MSG_DRAFT_UNREADABLE = "draft env is not readable"
_MSG_MORNING_UNREADABLE = "morning env is not readable"
_MSG_ACCOUNTS_UNREADABLE = "accounts dir is not readable"


def account_paths(root: Path, name: str) -> tuple[Path, Path]:
    """Return ``(draft env, token-cache)`` for one draft account name."""
    if not isinstance(name, str):
        raise IdentityError(_MSG_NAME)
    cleaned = name.strip()
    if (
        cleaned == ""
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or cleaned in {".", ".."}
        or _ENGINE_NAME.fullmatch(cleaned)
    ):
        raise IdentityError(_MSG_NAME)
    base = Path(root) / "draft-accounts" / cleaned
    return base / ".env", base / "token-cache"


def check_account(account_dir: Path, morning_env: Path, accounts_dir: Path) -> None:
    """Reject a draft account that collides with the morning engine.

    ``account_dir`` is ``draft-accounts/<name>``. National ids are compared
    after quotes and surrounding whitespace are removed. Raised messages
    never include an id, a password, a symlink target, or a morning path.
    """
    account_dir = Path(account_dir)
    morning_env = Path(morning_env)
    accounts_dir = Path(accounts_dir)
    env_path = account_dir / ".env"
    token_path = account_dir / "token-cache"

    if env_path.is_symlink() or token_path.is_symlink():
        raise IdentityError(_MSG_SYMLINK)

    values = _draft_values(env_path)
    if "BROKER_USER" in values or "BROKER_PASS" in values:
        raise IdentityError(_MSG_BROKER_KEY)
    national = values.get("DRAFT_NATIONAL_ID", "").strip()
    password = values.get("DRAFT_PASS", "").strip()
    if national == "":
        raise IdentityError(_MSG_NATIONAL)
    if password == "":
        raise IdentityError(_MSG_PASS)

    if token_path.exists():
        probe = token_path.resolve()
    else:
        probe = account_dir.resolve()
    if _is_inside(probe, accounts_dir.resolve()):
        raise IdentityError(_MSG_MORNING_DIR)

    known = _morning_ids(morning_env, accounts_dir)
    for other in known:
        if other.strip() == national:
            raise IdentityError(_MSG_DUP)


def _draft_values(env_path: Path) -> dict[str, str]:
    if not env_path.is_file():
        raise IdentityError(_MSG_NATIONAL)
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError:
        raise IdentityError(_MSG_DRAFT_UNREADABLE) from None
    except UnicodeError:
        raise IdentityError(_MSG_DRAFT_UNREADABLE) from None
    values: dict[str, str] = {}
    for key, val in _pairs(text):
        values[key] = val
    return values


def _morning_ids(morning_env: Path, accounts_dir: Path) -> list[str]:
    found: list[str] = []
    morning_text = _read_optional(morning_env, _MSG_MORNING_UNREADABLE)
    if morning_text is not None:
        found.extend(_broker_ids(morning_text, prefixed=True))
    found.extend(_account_dir_ids(accounts_dir))
    return found


def _account_dir_ids(accounts_dir: Path) -> list[str]:
    if not accounts_dir.exists():
        return []
    if not accounts_dir.is_dir():
        raise IdentityError(_MSG_ACCOUNTS_UNREADABLE)
    try:
        children = list(accounts_dir.iterdir())
    except OSError:
        raise IdentityError(_MSG_ACCOUNTS_UNREADABLE) from None
    found: list[str] = []
    for child in children:
        try:
            is_dir = child.is_dir()
        except OSError:
            raise IdentityError(_MSG_ACCOUNTS_UNREADABLE) from None
        if not is_dir:
            continue
        text = _read_optional(child / ".env", _MSG_ACCOUNTS_UNREADABLE)
        if text is None:
            continue
        found.extend(_broker_ids(text, prefixed=False))
    return found


def _read_optional(path: Path, fail_message: str) -> str | None:
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")
    except OSError:
        raise IdentityError(fail_message) from None
    except UnicodeError:
        raise IdentityError(fail_message) from None


def _broker_ids(text: str, *, prefixed: bool) -> list[str]:
    values: dict[str, str] = {}
    for key, val in _pairs(text):
        values[key] = val
    found: list[str] = []
    for key, val in values.items():
        if prefixed:
            take = key == "BROKER_USER" or key.startswith("BROKER_USER_")
        else:
            take = key == "BROKER_USER"
        if not take:
            continue
        cleaned = val.strip()
        if cleaned:
            found.append(cleaned)
    return found


def _pairs(text: str) -> list[tuple[str, str]]:
    if text.startswith("\ufeff"):
        text = text[1:]
    pairs: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line == "" or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key == "":
            continue
        pairs.append((key, _clean(val)))
    return pairs


def _clean(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1]
    return value.strip()


def _is_inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True

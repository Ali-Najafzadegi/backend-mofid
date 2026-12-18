#!/usr/bin/env python3
"""Preflight for the new draft-fire motor, not the morning Rust engine.

It does not call the network.
It does not print tokens, a token prefix, cookies, customer ids,
token-cache file contents, or values from the morning .env.

chars on the token line is the access-token length. expires uses
Session.is_valid: unknown when the cache has no expiry, ok when it is
still valid, expired when it is not. A loaded token file is usable and
exits 0 in all three cases.

When --config is set and scripts/draft-fire/identity.py imports, each
account token_cache directory is passed to identity.check_account before
the token file is read. If that check raises, this exits 2 and does not
read the token file.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
# Repo root is the parent of scripts/, two levels above this file.
_ROOT = _HERE.parent.parent
_ACCOUNTS_DIR = Path("/root/accts")
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from auth import Session, load_token_cache
from config import AppConfig


def _fail(msg: str) -> None:
    print(msg, file=sys.stderr)
    raise SystemExit(2)


def _loads_config(path: Path, text: str) -> dict:
    name = path.name.lower()
    if name.endswith(".toml"):
        import toml

        data = toml.loads(text)
    elif name.endswith(".json"):
        data = json.loads(text)
    else:
        _fail(
            "پسوند پیکربندی نامعتبر است / config must end with .toml or .json: "
            f"path={path}"
        )
    if not isinstance(data, dict):
        _fail(f"فایل پیکربندی نامعتبر است / config file invalid: path={path}")
    return data


def _identity_module():
    """Return the local identity module, or None when identity.py is absent."""
    if not (_HERE / "identity.py").is_file():
        return None
    try:
        import identity
    except Exception as exc:
        _fail(str(exc) or type(exc).__name__)
    if not callable(getattr(identity, "check_account", None)):
        _fail("identity.check_account missing")
    return identity


def _account_dir(token_cache: str, config_path: Path) -> Path:
    """Parent of a config token_cache path. Relative paths sit beside the config."""
    path = Path(token_cache)
    if not path.is_absolute():
        path = config_path.parent / path
    return path.parent


def _guard_config_accounts(token_paths: list[str], config_path: Path) -> None:
    """Run identity.check_account before any token file is opened."""
    module = _identity_module()
    if module is None:
        return
    morning_env = _ROOT / ".env"
    for token_path in token_paths:
        account_dir = _account_dir(token_path, config_path)
        try:
            module.check_account(account_dir, morning_env, _ACCOUNTS_DIR)
        except Exception as exc:
            _fail(str(exc))


def _parse_config(path: Path) -> tuple[str, bool, list[str], list[str]]:
    if not path.is_file():
        _fail(f"فایل پیکربندی پیدا نشد / config file missing: path={path}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        _fail(
            "فایل پیکربندی خوانده نشد / config file not readable: "
            f"{type(exc).__name__} path={path}"
        )
    except UnicodeError as exc:
        _fail(
            "فایل پیکربندی نامعتبر است / config file invalid: "
            f"{type(exc).__name__} path={path}"
        )
    try:
        data = _loads_config(path, text)
    except SystemExit:
        raise
    except Exception as exc:
        _fail(
            "فایل پیکربندی نامعتبر است / config file invalid: "
            f"{type(exc).__name__} path={path}"
        )

    host = data.get("host") or AppConfig.host
    if not isinstance(host, str) or any(ch in host for ch in "\r\n"):
        _fail(f"فایل پیکربندی نامعتبر است / config file invalid: path={path}")

    if "dry_run" in data:
        dry_run = data["dry_run"]
        if not isinstance(dry_run, bool):
            _fail(f"فایل پیکربندی نامعتبر است / config file invalid: path={path}")
    else:
        dry_run = True

    raw_accounts = data.get("accounts") or []
    if not isinstance(raw_accounts, list):
        _fail(f"فایل پیکربندی نامعتبر است / config file invalid: path={path}")
    names: list[str] = []
    token_paths: list[str] = []
    for item in raw_accounts:
        if not isinstance(item, dict):
            _fail(f"فایل پیکربندی نامعتبر است / config file invalid: path={path}")
        # Name and token path string only. Never read or print token contents.
        account_name = item.get("name")
        if (
            not isinstance(account_name, str)
            or not account_name.strip()
            or any(ch in account_name for ch in "\r\n")
        ):
            _fail(f"فایل پیکربندی نامعتبر است / config file invalid: path={path}")
        names.append(account_name.strip())
        token_cache = item.get("token_cache")
        if isinstance(token_cache, str) and token_cache.strip():
            if any(ch in token_cache for ch in "\r\n"):
                _fail(f"فایل پیکربندی نامعتبر است / config file invalid: path={path}")
            token_paths.append(token_cache.strip())
    return host, dry_run, names, token_paths


def _expires_label(session: Session) -> str:
    valid = Session.is_valid(session)
    if session.expires_at_ms <= 0:
        return "unknown"
    if valid:
        return "ok"
    return "expired"


def _load_session(path_str: str) -> Session:
    try:
        return load_token_cache(path_str)
    except FileNotFoundError as exc:
        _fail(
            "فایل توکن پیدا نشد / token file missing: "
            f"{type(exc).__name__} path={path_str}"
        )
    except Exception as exc:
        _fail(
            "فایل توکن نامعتبر است / token file invalid: "
            f"{type(exc).__name__} path={path_str}"
        )
    raise SystemExit(2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Check a draft-fire token file and optional config. "
            "Does not print tokens or call the network."
        )
    )
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--config")
    args = parser.parse_args(argv)

    summary: tuple[str, bool, list[str]] | None = None
    if args.config:
        config_path = Path(args.config)
        host, dry_run, names, token_paths = _parse_config(config_path)
        summary = (host, dry_run, names)
        if token_paths:
            _guard_config_accounts(token_paths, config_path)

    session = _load_session(args.token_file)
    if summary is not None:
        host, dry_run, names = summary
        print(f"host={host}")
        print(f"dry_run={'true' if dry_run else 'false'}")
        print("accounts=" + ",".join(names))

    print(
        f"token_file={args.token_file} exists=yes "
        f"chars={len(session.access_token)} expires={_expires_label(session)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

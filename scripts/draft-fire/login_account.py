#!/usr/bin/env python3
"""Log in one draft account. The session file stays under draft-accounts/."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import identity  # noqa: E402

_DEFAULT_BIN = Path("target") / "release" / "sarkhati-fire-engine-11"


def _parse_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE pairs. Quotes and surrounding whitespace are stripped."""
    pairs: dict[str, str] = {}
    text = path.read_text(encoding="utf-8")
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        pairs[key] = val
    return pairs


def _draft_creds(path: Path) -> tuple[str, str]:
    pairs = _parse_env_file(path)
    user = pairs.get("DRAFT_NATIONAL_ID", "").strip()
    password = pairs.get("DRAFT_PASS", "").strip()
    if not user or not password:
        raise identity.IdentityError(
            "draft env missing DRAFT_NATIONAL_ID or DRAFT_PASS"
        )
    return user, password


def _absolute(path: Path) -> str:
    return str(path.resolve(strict=False))


def _fail(message: str) -> int:
    print(message, file=sys.stderr, flush=True)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="login_account.py")
    parser.add_argument("--root", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--bin", default=None)
    parser.add_argument("--accounts-dir", default="/root/accts")
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser().resolve()
    accounts_dir = Path(args.accounts_dir).expanduser()
    try:
        env_file, token_cache = identity.account_paths(root, args.name)
    except Exception as exc:
        return _fail(str(exc))

    try:
        identity.check_account(env_file.parent, root / ".env", accounts_dir)
    except Exception as exc:
        return _fail(str(exc))

    try:
        user, password = _draft_creds(env_file)
    except identity.IdentityError as exc:
        return _fail(str(exc))
    except OSError:
        return _fail("draft env not readable")

    if args.bin:
        bin_path = Path(args.bin).expanduser()
        if not bin_path.is_absolute():
            bin_path = Path.cwd() / bin_path
    else:
        bin_path = root / _DEFAULT_BIN
    if not bin_path.is_file():
        return _fail("engine binary missing")

    child_env = os.environ.copy()
    child_env.pop("SARKHATI_ENV", None)
    child_env["BROKER_USER"] = user
    child_env["BROKER_PASS"] = password

    # Draft .env only. Morning .env and --accounts-dir stay out of argv.
    command = [
        _absolute(bin_path),
        "login",
        "--env-file",
        _absolute(env_file),
        "--token-cache",
        _absolute(token_cache),
    ]
    try:
        proc = subprocess.run(command, cwd="/tmp", env=child_env)
    except FileNotFoundError:
        return _fail("engine binary missing")
    code = proc.returncode
    return 1 if code is None else int(code)


if __name__ == "__main__":
    raise SystemExit(main())

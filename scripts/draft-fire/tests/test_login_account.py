"""login_account spawns a fake engine. No live login, no real credentials."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

import identity  # noqa: E402

SCRIPT = HERE / "login_account.py"
DRAFT_ID = "222"
MORNING_ID = "111"
DRAFT_PASS = "draft-pass"
MORNING_PASS = "morning-pass"

FAKE_BIN = """#!/bin/sh
printf '%s\\n' ran > "$RECORD/ran"
: > "$RECORD/argv"
for arg in "$@"; do
  printf '%s\\n' "$arg" >> "$RECORD/argv"
done
printf '%s' "$BROKER_USER" > "$RECORD/user"
printf '%s' "$BROKER_PASS" > "$RECORD/pass"
pwd > "$RECORD/cwd"
if [ -n "${SARKHATI_ENV+x}" ]; then
  printf '%s' set > "$RECORD/sarkhati_env"
else
  printf '%s' unset > "$RECORD/sarkhati_env"
fi
"""


def _write_env(path: Path, pairs: list[tuple[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(f"{key}={value}\n" for key, value in pairs),
        encoding="utf-8",
    )


class LoginAccountTests(unittest.TestCase):
    def _layout(self, tmp: Path, draft_id: str, *, symlink_token: bool) -> dict[str, Path]:
        root = tmp / "root"
        accounts = tmp / "accounts"
        record = tmp / "record"
        record.mkdir()
        accounts.mkdir()
        _write_env(
            root / ".env",
            [("BROKER_USER", MORNING_ID), ("BROKER_PASS", MORNING_PASS)],
        )
        _write_env(
            accounts / "A1" / ".env",
            [("BROKER_USER", MORNING_ID), ("BROKER_PASS", MORNING_PASS)],
        )
        account = root / "draft-accounts" / "solo"
        _write_env(
            account / ".env",
            [("DRAFT_NATIONAL_ID", draft_id), ("DRAFT_PASS", DRAFT_PASS)],
        )
        token = account / "token-cache"
        if symlink_token:
            outside = tmp / "outside-token"
            outside.write_text("{}\n", encoding="utf-8")
            token.symlink_to(outside)
        bin_path = tmp / "fake-engine"
        bin_path.write_text(FAKE_BIN, encoding="utf-8")
        bin_path.chmod(bin_path.stat().st_mode | stat.S_IEXEC)
        return {
            "root": root,
            "accounts": accounts,
            "record": record,
            "account": account,
            "env": account / ".env",
            "token": token,
            "bin": bin_path,
        }

    def _run(self, paths: dict[str, Path]) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["RECORD"] = str(paths["record"])
        env["SARKHATI_ENV"] = str(paths["root"] / ".env")
        env["BROKER_USER"] = MORNING_ID
        env["BROKER_PASS"] = MORNING_PASS
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--root",
                str(paths["root"]),
                "--name",
                "solo",
                "--bin",
                str(paths["bin"]),
                "--accounts-dir",
                str(paths["accounts"]),
            ],
            cwd="/tmp",
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_fresh_national_id_spawns_engine_with_draft_env(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            paths = self._layout(Path(raw), DRAFT_ID, symlink_token=False)
            proc = self._run(paths)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((paths["record"] / "ran").is_file())
            argv = (paths["record"] / "argv").read_text(encoding="utf-8").splitlines()
            env_path = str(paths["env"].resolve())
            token_path = str(paths["token"].resolve())
            self.assertEqual(
                argv,
                [
                    "login",
                    "--env-file",
                    env_path,
                    "--token-cache",
                    token_path,
                ],
            )
            self.assertNotIn("--accounts-dir", argv)
            self.assertNotIn(str((paths["root"] / ".env").resolve()), argv)
            recorded_user = (paths["record"] / "user").read_text(encoding="utf-8")
            self.assertEqual(recorded_user, DRAFT_ID)
            recorded_pass = (paths["record"] / "pass").read_text(encoding="utf-8")
            self.assertEqual(recorded_pass, DRAFT_PASS)
            self.assertEqual(
                (paths["record"] / "cwd").read_text(encoding="utf-8").strip(),
                "/tmp",
            )
            self.assertEqual(
                (paths["record"] / "sarkhati_env").read_text(encoding="utf-8"),
                "unset",
            )
            self.assertEqual(proc.stdout, "")

    def test_duplicate_morning_id_does_not_spawn(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            paths = self._layout(Path(raw), MORNING_ID, symlink_token=False)
            with self.assertRaises(identity.IdentityError) as caught:
                identity.check_account(
                    paths["account"],
                    paths["root"] / ".env",
                    paths["accounts"],
                )
            message = str(caught.exception)
            self.assertEqual(message, "this national id is already engine 1")
            self.assertNotIn(MORNING_ID, message)
            proc = self._run(paths)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(proc.stderr, message + "\n")
            self.assertEqual(proc.stdout, "")
            self.assertFalse((paths["record"] / "ran").exists())

    def test_symlink_token_cache_does_not_spawn(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            paths = self._layout(Path(raw), DRAFT_ID, symlink_token=True)
            with self.assertRaises(identity.IdentityError) as caught:
                identity.check_account(
                    paths["account"],
                    paths["root"] / ".env",
                    paths["accounts"],
                )
            message = str(caught.exception)
            self.assertEqual(message, "refusing symlink")
            proc = self._run(paths)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(proc.stderr, message + "\n")
            self.assertEqual(proc.stdout, "")
            self.assertFalse((paths["record"] / "ran").exists())


if __name__ == "__main__":
    unittest.main()

"""Identity gate tests. Temp directories and fake ids only."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

from identity import IdentityError, account_paths, check_account  # noqa: E402


def _write_draft(account: Path, national: str, password: str = "pw", extra: str = "") -> None:
    account.mkdir(parents=True, exist_ok=True)
    text = f"DRAFT_NATIONAL_ID={national}\nDRAFT_PASS={password}\n{extra}"
    (account / ".env").write_text(text, encoding="utf-8")


class IdentityTests(unittest.TestCase):
    def test_symlink_token_cache_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            account = root / "draft-accounts" / "lab"
            _write_draft(account, "111", "pw")
            outside = root / "outside-target"
            outside.write_text("not-a-token\n", encoding="utf-8")
            (account / "token-cache").symlink_to(outside)
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=222\n", encoding="utf-8")
            accounts = root / "accounts"
            accounts.mkdir()
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                with self.assertRaises(IdentityError) as caught:
                    check_account(account, morning, accounts)
            self.assertEqual(str(caught.exception), "refusing symlink")
            self.assertNotIn("111", str(caught.exception))
            self.assertNotIn("222", str(caught.exception))
            self.assertNotIn("outside-target", str(caught.exception))
            self.assertNotIn(str(outside), str(caught.exception))
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "")

    def test_symlink_env_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            account = root / "draft-accounts" / "lab"
            account.mkdir(parents=True)
            target = root / "env-target"
            target.write_text(
                "DRAFT_NATIONAL_ID=111\nDRAFT_PASS=pw\n",
                encoding="utf-8",
            )
            (account / ".env").symlink_to(target)
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=222\n", encoding="utf-8")
            accounts = root / "accounts"
            accounts.mkdir()
            with self.assertRaises(IdentityError) as caught:
                check_account(account, morning, accounts)
            self.assertEqual(str(caught.exception), "refusing symlink")
            self.assertNotIn("env-target", str(caught.exception))
            self.assertNotIn(str(target), str(caught.exception))

    def test_path_under_accounts_dir_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            accounts = root / "accounts-marker"
            account = accounts / "lab"
            _write_draft(account, "111", "pw")
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=222\n", encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                with self.assertRaises(IdentityError) as caught:
                    check_account(account, morning, accounts)
            message = str(caught.exception)
            self.assertEqual(message, "refusing morning account directory")
            self.assertNotIn("111", message)
            self.assertNotIn("accounts-marker", message)
            self.assertNotIn(str(accounts), message)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "")

    def test_token_cache_under_accounts_dir_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            accounts = root / "accounts"
            account = accounts / "lab"
            _write_draft(account, "111", "pw")
            (account / "token-cache").write_text("{}\n", encoding="utf-8")
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=222\n", encoding="utf-8")
            with self.assertRaises(IdentityError) as caught:
                check_account(account, morning, accounts)
            self.assertEqual(str(caught.exception), "refusing morning account directory")

    def test_symlinked_account_dir_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            accounts = root / "accounts"
            real = accounts / "holder"
            _write_draft(real, "111", "pw")
            (real / "token-cache").write_text("{}\n", encoding="utf-8")
            link = root / "draft-accounts" / "lab"
            link.parent.mkdir(parents=True)
            link.symlink_to(real)
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=222\n", encoding="utf-8")
            with self.assertRaises(IdentityError) as caught:
                check_account(link, morning, accounts)
            self.assertEqual(str(caught.exception), "refusing morning account directory")
            self.assertNotIn(str(real), str(caught.exception))

    def test_sibling_directory_passes(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            accounts = root / "accounts"
            accounts.mkdir()
            account = root / "accounts-extra" / "lab"
            _write_draft(account, "111", "pw")
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=222\n", encoding="utf-8")
            check_account(account, morning, accounts)

    def test_duplicate_id_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            account = root / "draft-accounts" / "lab"
            _write_draft(account, "111", "pw")
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=111\nBROKER_PASS=pw\n", encoding="utf-8")
            accounts = root / "accounts"
            accounts.mkdir()
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                with self.assertRaises(IdentityError) as caught:
                    check_account(account, morning, accounts)
            message = str(caught.exception)
            self.assertEqual(message, "this national id is already engine 1")
            self.assertNotIn("111", message)
            self.assertNotIn("pw", message)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "")

    def test_duplicate_prefixed_id_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            account = root / "draft-accounts" / "lab"
            _write_draft(account, '"111"', "pw")
            morning = root / "morning.env"
            morning.write_text(
                "BROKER_USER=222\nBROKER_USER_A2=111\n",
                encoding="utf-8",
            )
            accounts = root / "accounts"
            accounts.mkdir()
            with self.assertRaises(IdentityError) as caught:
                check_account(account, morning, accounts)
            self.assertEqual(str(caught.exception), "this national id is already engine 1")
            self.assertNotIn("111", str(caught.exception))

    def test_duplicate_account_env_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            account = root / "draft-accounts" / "lab"
            _write_draft(account, "111", "pw")
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=222\n", encoding="utf-8")
            accounts = root / "accounts"
            other = accounts / "slot"
            other.mkdir(parents=True)
            (other / ".env").write_text(
                "BROKER_USER='111'\nBROKER_PASS=other\n",
                encoding="utf-8",
            )
            with self.assertRaises(IdentityError) as caught:
                check_account(account, morning, accounts)
            self.assertEqual(str(caught.exception), "this national id is already engine 1")
            self.assertNotIn("111", str(caught.exception))

    def test_fresh_id_passes(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            account = root / "draft-accounts" / "lab"
            _write_draft(
                account,
                '"111"',
                "pw",
                extra="# BROKER_USER=111\n",
            )
            morning = root / "morning.env"
            morning.write_text(
                "\n".join(
                    [
                        "# BROKER_USER=111",
                        "BROKER_USER=222",
                        "BROKER_USER_A2=",
                        "BROKER_PASS=pw",
                        "export BROKER_USER_A4=444",
                        "BROKER_USERNAME=111",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            accounts = root / "accounts"
            other = accounts / "slot"
            other.mkdir(parents=True)
            (other / ".env").write_text(
                'BROKER_USER="555"\nBROKER_PASS=pw\n',
                encoding="utf-8",
            )
            (accounts / "empty").mkdir()
            self.assertIsNone(check_account(account, morning, accounts))
            self.assertFalse((account / "token-cache").exists())

    def test_a14_name_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            with self.assertRaises(IdentityError) as caught:
                account_paths(root, "A14")
            self.assertEqual(str(caught.exception), "invalid account name")
            self.assertFalse((root / "draft-accounts").exists())

    def test_slash_and_empty_names_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            for name in ("", "   ", "lab/nope", "/", ".", "..", "A1", "A9", "A10", "A99"):
                with self.subTest(name=name):
                    with self.assertRaises(IdentityError):
                        account_paths(root, name)

    def test_lab_paths(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            env_path, token_path = account_paths(root, "lab")
            self.assertEqual(env_path, root / "draft-accounts" / "lab" / ".env")
            self.assertEqual(token_path, root / "draft-accounts" / "lab" / "token-cache")
            self.assertFalse(env_path.exists())
            env_path, token_path = account_paths(root, "  lab  ")
            self.assertEqual(env_path, root / "draft-accounts" / "lab" / ".env")

    def test_broker_keys_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=222\n", encoding="utf-8")
            accounts = root / "accounts"
            accounts.mkdir()
            for extra in ("BROKER_USER=111\n", "BROKER_PASS=secret\n"):
                with self.subTest(extra=extra):
                    account = root / "draft-accounts" / "lab"
                    if account.exists():
                        for child in account.iterdir():
                            child.unlink()
                    _write_draft(account, "111", "pw", extra=extra)
                    with self.assertRaises(IdentityError) as caught:
                        check_account(account, morning, accounts)
                    self.assertEqual(
                        str(caught.exception),
                        "draft env must not use BROKER_USER",
                    )
                    self.assertNotIn("111", str(caught.exception))
                    self.assertNotIn("secret", str(caught.exception))

    def test_empty_fields_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=222\n", encoding="utf-8")
            accounts = root / "accounts"
            accounts.mkdir()
            account = root / "draft-accounts" / "lab"
            _write_draft(account, '""', "222")
            with self.assertRaises(IdentityError) as caught:
                check_account(account, morning, accounts)
            self.assertEqual(str(caught.exception), "DRAFT_NATIONAL_ID is empty")
            self.assertNotIn("222", str(caught.exception))

            _write_draft(account, "111", "''")
            with self.assertRaises(IdentityError) as caught:
                check_account(account, morning, accounts)
            self.assertEqual(str(caught.exception), "DRAFT_PASS is empty")
            self.assertNotIn("111", str(caught.exception))

    def test_blank_last_broker_user_is_skipped(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            account = root / "draft-accounts" / "lab"
            _write_draft(account, "111", "pw")
            morning = root / "morning.env"
            morning.write_text("BROKER_USER=111\nBROKER_USER=\n", encoding="utf-8")
            accounts = root / "accounts"
            accounts.mkdir()
            check_account(account, morning, accounts)

    def test_export_morning_id_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            account = root / "draft-accounts" / "lab"
            _write_draft(account, "  111  ", "pw")
            morning = root / "morning.env"
            morning.write_text('export BROKER_USER="111"\n', encoding="utf-8")
            accounts = root / "accounts"
            accounts.mkdir()
            with self.assertRaises(IdentityError) as caught:
                check_account(account, morning, accounts)
            self.assertEqual(str(caught.exception), "this national id is already engine 1")
            self.assertNotIn("111", str(caught.exception))


if __name__ == "__main__":
    unittest.main()

"""Bugs the earlier suites did not catch. No broker socket."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import unittest
from io import StringIO
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

from auth import Session  # noqa: E402
from config import (  # noqa: E402
    AccountCfg,
    AppConfig,
    DraftCfg,
    GroupCfg,
    load_config,
    load_id_map,
)
from draft_client import DraftClient, HttpResult  # noqa: E402
from fire_modes import batch_create_intent, require_single_isin  # noqa: E402
from run import _buckets, cmd_send_batch  # noqa: E402
from schedule import build_shot_plans  # noqa: E402

# Not a JWT and not prefixed with "Bearer ", so pattern scrubbing alone misses it.
FAKE_TOKEN = "fake-token-ZZZZ-9999-not-jwt"
FIRE = "08:45:00.000"
TOKEN_PATH = "/tmp/does-not-exist-draft-fire-token"


def _ns(**kwargs: object) -> argparse.Namespace:
    base: dict[str, object] = dict(
        id_map=None,
        account=None,
        group=None,
        slot=None,
        ids=None,
        commit_create=False,
        commit_delete=False,
        batch=False,
        live=False,
        confirm=False,
        allow_past=False,
        now=None,
        wait=False,
    )
    base.update(kwargs)
    return argparse.Namespace(**base)


def _base_doc() -> dict:
    return {
        "host": "http://127.0.0.1:9",
        "mode": "sequential",
        "dry_run": True,
        "side": 0,
        "validity_type": 0,
        "order_from": 34,
        "order_model_type": 2,
        "timezone": "Asia/Tehran",
        "report_dir": "/tmp",
        "accounts": [{"name": "lab", "token_cache": TOKEN_PATH}],
        "groups": [
            {
                "name": "g",
                "account": "lab",
                "schedule": "group",
                "fire_at": FIRE,
                "drafts": [
                    {
                        "slot": "a",
                        "symbol_isin": "IRO1TEST0001",
                        "symbol_name": "N",
                        "price": 1000,
                        "quantity": 1,
                    }
                ],
            }
        ],
    }


def _dump(doc: dict) -> Path:
    fd, name = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    path = Path(name)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


class _Resp:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body


class _Conn:
    def __init__(self, resp: _Resp) -> None:
        self.resp = resp
        self.headers: dict | None = None

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None) -> None:
        self.headers = headers

    def getresponse(self) -> _Resp:
        return self.resp

    def close(self) -> None:
        pass


class _BatchClient:
    def __init__(self, *, accept_n: int | None = 1) -> None:
        self.requests: list[dict] = []
        self.accept_n = accept_n

    def __enter__(self) -> "_BatchClient":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def warmup(self) -> None:
        pass

    def close(self) -> None:
        pass

    def request(self, method: str, path: str, body: dict | None = None) -> HttpResult:
        self.requests.append(dict(body or {}))
        ids = list((body or {}).get("draftIds") or [])
        if self.accept_n is None:
            accepted = ids[:1]
        else:
            accepted = ids[: self.accept_n]
        return HttpResult(200, json.dumps(accepted).encode(), 1.0, path)


class BugTests(unittest.TestCase):
    def test_same_name_groups_do_not_share_one_batch(self) -> None:
        dup = _base_doc()
        dup["mode"] = "batchCreate"
        dup["dry_run"] = False
        dup["groups"] = [
            {
                "name": "g",
                "account": "lab",
                "schedule": "group",
                "fire_at": FIRE,
                "drafts": [
                    {
                        "slot": "a",
                        "symbol_isin": "IRO1TEST0001",
                        "symbol_name": "N",
                        "price": 1000,
                        "quantity": 1,
                    }
                ],
            },
            {
                "name": "g",
                "account": "lab",
                "schedule": "group",
                "fire_at": "09:00:00.000",
                "drafts": [
                    {
                        "slot": "c",
                        "symbol_isin": "IRO1OTHR0001",
                        "symbol_name": "M",
                        "price": 500,
                        "quantity": 1,
                    }
                ],
            },
        ]
        path = _dump(dup)
        self.addCleanup(path.unlink, missing_ok=True)
        with self.assertRaises(ValueError) as ctx:
            load_config(path)
        self.assertIn("duplicate group", str(ctx.exception))

        other = _base_doc()
        other["accounts"].append({"name": "lab2", "token_cache": TOKEN_PATH})
        other["groups"].append(
            {
                "name": "g",
                "account": "lab2",
                "schedule": "group",
                "fire_at": FIRE,
                "drafts": [
                    {
                        "slot": "b",
                        "symbol_isin": "IRO1OTHR0001",
                        "symbol_name": "M",
                        "price": 500,
                        "quantity": 1,
                    }
                ],
            }
        )
        path2 = _dump(other)
        self.addCleanup(path2.unlink, missing_ok=True)
        loaded = load_config(path2)
        self.assertEqual([g.name for g in loaded.groups], ["g", "g"])
        self.assertEqual([g.account for g in loaded.groups], ["lab", "lab2"])

        cfg = AppConfig(
            host="http://127.0.0.1:9",
            mode="batchCreate",
            dry_run=False,
            report_dir="/tmp",
            accounts=[AccountCfg("lab", TOKEN_PATH)],
            groups=[
                GroupCfg(
                    "g",
                    "lab",
                    "group",
                    FIRE,
                    0,
                    [DraftCfg("IRO1TEST0001", "N", 1000, 1, slot="a")],
                ),
                GroupCfg(
                    "g",
                    "lab",
                    "group",
                    "09:00:00.000",
                    0,
                    [DraftCfg("IRO1OTHR0001", "M", 500, 1, slot="c")],
                ),
            ],
        )
        plans = build_shot_plans(
            cfg.groups,
            id_by_key={"a": "idaaa111111", "c": "idccc333333"},
        )
        with self.assertRaises(ValueError):
            batch_create_intent(plans, cfg)
        buckets = _buckets(plans)
        self.assertEqual(len(buckets), 2)
        ids = [{p.draft_id for p in bucket} for bucket in buckets]
        self.assertTrue(ids[0].isdisjoint(ids[1]))
        self.assertEqual(set().union(*ids), {"idaaa111111", "idccc333333"})
        for bucket in buckets:
            self.assertEqual(len(batch_create_intent(bucket, cfg).body["draftIds"]), 1)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg.report_dir = tmp.name
        id_map = Path(tmp.name) / "ids.json"
        id_map.write_text(
            json.dumps(
                {
                    "by_slot": {"a": "idaaa111111", "c": "idccc333333"},
                    "by_id": {"idaaa111111": "a", "idccc333333": "c"},
                    "drafts": [],
                }
            ),
            encoding="utf-8",
        )
        rec = _BatchClient()
        old = os.environ.get("DRAFT_FIRE_LAB")
        os.environ["DRAFT_FIRE_LAB"] = "LAB-BATCH-1"
        err = StringIO()
        try:
            with redirect_stderr(err), redirect_stdout(StringIO()):
                with self.assertRaises(SystemExit) as exited:
                    cmd_send_batch(
                        cfg,
                        _ns(id_map=str(id_map), now=FIRE, live=True, confirm=True),
                        client_factory=lambda _name: rec,
                    )
        finally:
            if old is None:
                os.environ.pop("DRAFT_FIRE_LAB", None)
            else:
                os.environ["DRAFT_FIRE_LAB"] = old
        self.assertEqual(exited.exception.code, 2)
        self.assertIn("exactly one group", err.getvalue())
        self.assertEqual(rec.requests, [])

    def test_non_bool_dry_run_rejected(self) -> None:
        for bad in (None, 0, 1, "false", "true"):
            doc = _base_doc()
            doc["dry_run"] = bad
            path = _dump(doc)
            self.addCleanup(path.unlink, missing_ok=True)
            with self.assertRaises(ValueError):
                load_config(path)
        live = _base_doc()
        live["dry_run"] = False
        path = _dump(live)
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertIs(load_config(path).dry_run, False)
        missing = _base_doc()
        missing.pop("dry_run")
        path = _dump(missing)
        self.addCleanup(path.unlink, missing_ok=True)
        self.assertIs(load_config(path).dry_run, True)

    def test_non_json_error_hides_access_token(self) -> None:
        conn = _Conn(_Resp(502, f"plain {FAKE_TOKEN} boom".encode()))
        client = DraftClient(
            Session(access_token=FAKE_TOKEN),
            host="http://127.0.0.1:9",
            connection_factory=lambda host, port, timeout: conn,
        )
        out = StringIO()
        with redirect_stdout(out):
            with self.assertRaises(ValueError) as ctx:
                client.list_drafts()
        self.assertEqual(conn.headers["Authorization"], f"Bearer {FAKE_TOKEN}")
        self.assertNotIn(FAKE_TOKEN, str(ctx.exception))
        self.assertNotIn(FAKE_TOKEN, out.getvalue())
        self.assertNotIn(FAKE_TOKEN, repr(ctx.exception))

    def test_config_batch_rejects_mixed_isin_group(self) -> None:
        doc = _base_doc()
        doc["mode"] = "batchCreate"
        doc["groups"][0]["drafts"].append(
            {
                "slot": "other",
                "symbol_isin": "IRO1OTHR0001",
                "symbol_name": "O",
                "price": 500,
                "quantity": 1,
            }
        )
        path = _dump(doc)
        self.addCleanup(path.unlink, missing_ok=True)
        with self.assertRaises(ValueError) as ctx:
            load_config(path)
        self.assertIn("one symbol_isin", str(ctx.exception))

    def test_batch_create_refuses_mixed_isin(self) -> None:
        cfg = AppConfig()
        plans = build_shot_plans(
            [
                GroupCfg(
                    "g",
                    "lab",
                    "group",
                    FIRE,
                    0,
                    [
                        DraftCfg("IRO1TEST0001", "A", 1000, 1, slot="a"),
                        DraftCfg("IRO1OTHR0001", "B", 500, 1, slot="b"),
                    ],
                ),
            ],
            id_by_key={"a": "ida", "b": "idb"},
        )
        bucket = [p for p in plans if p.group == "g"]
        with self.assertRaises(ValueError) as ctx:
            require_single_isin(bucket)
        self.assertIn("one symbol_isin", str(ctx.exception))

    def test_empty_batch_accept_is_not_success(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        doc = _base_doc()
        doc["mode"] = "batchCreate"
        doc["dry_run"] = False
        doc["report_dir"] = str(root)
        doc["groups"][0]["drafts"].append(
            {
                "slot": "b",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 990,
                "quantity": 1,
            }
        )
        path = _dump(doc)
        self.addCleanup(path.unlink, missing_ok=True)
        cfg = load_config(path)
        id_map = root / "ids.json"
        id_map.write_text(
            json.dumps(
                {
                    "by_slot": {"a": "draft-aaa-111111", "b": "draft-bbb-222222"},
                    "by_id": {
                        "draft-aaa-111111": "a",
                        "draft-bbb-222222": "b",
                    },
                    "drafts": [
                        {"slot": "a", "account": "lab", "draft_id": "draft-aaa-111111"},
                        {"slot": "b", "account": "lab", "draft_id": "draft-bbb-222222"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        rec = _BatchClient(accept_n=0)
        old = os.environ.get("DRAFT_FIRE_LAB")
        os.environ["DRAFT_FIRE_LAB"] = "LAB-BATCH-1"
        err = StringIO()
        try:
            with redirect_stdout(StringIO()):
                with redirect_stderr(err):
                    code = cmd_send_batch(
                        cfg,
                        _ns(id_map=str(id_map), now=FIRE, live=True, confirm=True),
                        client_factory=lambda _name: rec,
                    )
        finally:
            if old is None:
                os.environ.pop("DRAFT_FIRE_LAB", None)
            else:
                os.environ["DRAFT_FIRE_LAB"] = old
        self.assertEqual(code, 2)
        self.assertIn("empty list", err.getvalue())

    def test_partial_batch_accept_is_not_success(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        doc = _base_doc()
        doc["mode"] = "batchCreate"
        doc["dry_run"] = False
        doc["report_dir"] = str(root)
        doc["groups"][0]["drafts"] = [
            {
                "slot": "a",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 1000,
                "quantity": 1,
            },
            {
                "slot": "b",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 990,
                "quantity": 1,
            },
        ]
        path = _dump(doc)
        self.addCleanup(path.unlink, missing_ok=True)
        cfg = load_config(path)
        id_map = root / "ids.json"
        id_map.write_text(
            json.dumps(
                {
                    "by_slot": {"a": "draft-aaa-111111", "b": "draft-bbb-222222"},
                    "by_id": {
                        "draft-aaa-111111": "a",
                        "draft-bbb-222222": "b",
                    },
                    "drafts": [
                        {"slot": "a", "account": "lab", "draft_id": "draft-aaa-111111"},
                        {"slot": "b", "account": "lab", "draft_id": "draft-bbb-222222"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        rec = _BatchClient()
        old = os.environ.get("DRAFT_FIRE_LAB")
        os.environ["DRAFT_FIRE_LAB"] = "LAB-BATCH-1"
        try:
            with redirect_stdout(StringIO()):
                code = cmd_send_batch(
                    cfg,
                    _ns(id_map=str(id_map), now=FIRE, live=True, confirm=True),
                    client_factory=lambda _name: rec,
                )
        finally:
            if old is None:
                os.environ.pop("DRAFT_FIRE_LAB", None)
            else:
                os.environ["DRAFT_FIRE_LAB"] = old
        self.assertEqual(code, 2)
        self.assertEqual(len(rec.requests), 1)
        self.assertEqual(rec.requests[0]["draftIds"], ["draft-aaa-111111", "draft-bbb-222222"])
        kept = load_id_map(id_map)
        self.assertNotIn("a", kept["by_slot"])
        self.assertEqual(kept["by_slot"]["b"], "draft-bbb-222222")


if __name__ == "__main__":
    unittest.main()

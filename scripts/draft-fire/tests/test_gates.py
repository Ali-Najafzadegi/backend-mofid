"""Gate tests with fakes. No broker socket."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

from auth import Session  # noqa: E402
from config import AppConfig, load_config, load_id_map  # noqa: E402
from draft_client import DraftClient, HttpResult  # noqa: E402
from fire_modes import (  # noqa: E402
    batch_body,
    batch_create_intent,
    lab_batch_block,
    lab_send_block,
    sequential_intent,
    v2_order_dict,
)
from report import shot_record, sort_shots, write_report  # noqa: E402
from run import (  # noqa: E402
    build_parser,
    cmd_arm,
    cmd_create,
    cmd_delete,
    cmd_send_batch,
    cmd_send_sequential,
)
from schedule import build_shot_plans, due_delta, parse_fire_at, wait_until  # noqa: E402
from config import DraftCfg, GroupCfg  # noqa: E402

TOKEN_PATH = "/tmp/does-not-exist-draft-fire-token"
NOW = "08:45:00.000"


def _doc(**overrides) -> dict:
    base = {
        "host": "http://127.0.0.1:9",
        "mode": "sequential",
        "dry_run": True,
        "confirm": True,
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
                "fire_at": NOW,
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
    base.update(overrides)
    return base


def _dump(doc: dict) -> Path:
    fd, name = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    path = Path(name)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _ns(**kwargs) -> argparse.Namespace:
    base = dict(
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


class FakeResp:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body


class FakeConn:
    def __init__(self) -> None:
        self.connects = 0
        self.calls: list[tuple] = []
        self.queue: list[FakeResp] = []

    def connect(self) -> None:
        self.connects += 1

    def request(self, method, path, body=None, headers=None) -> None:
        self.calls.append((method, path, body, headers))

    def getresponse(self) -> FakeResp:
        return self.queue.pop(0)

    def close(self) -> None:
        pass


class FakeClient:
    def __init__(self) -> None:
        self.warmups = 0
        self.creates: list[dict] = []
        self.deletes: list = []
        self.requests: list[tuple] = []
        self.fail_create_after: int | None = None
        self.create_ids: list[str] = []
        self.batch_mode = "list"
        self.v2_script: list[HttpResult] = []
        self.delete_status = 200

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def close(self) -> None:
        pass

    def warmup(self) -> None:
        self.warmups += 1

    def create_draft(self, **kwargs) -> dict:
        self.creates.append(kwargs)
        n = len(self.creates)
        if self.fail_create_after is not None and n > self.fail_create_after:
            raise RuntimeError("boom")
        if self.create_ids:
            return {"id": self.create_ids[n - 1]}
        return {"id": f"draft-created-{n:04d}-abcdefghij"}

    def delete_draft(self, draft_id: str) -> HttpResult:
        self.deletes.append(draft_id)
        return HttpResult(self.delete_status, b"{}", 1.0, "")

    def delete_batch(self, ids: list[str]) -> HttpResult:
        self.deletes.append(tuple(ids))
        return HttpResult(200, b"{}", 1.0, "")

    def list_drafts(self) -> list:
        return []

    def request(self, method: str, path: str, body=None) -> HttpResult:
        self.requests.append((method, path, body))
        if method == "POST" and path.endswith("/batchCreate"):
            if self.batch_mode == "object":
                return HttpResult(200, b'{"nope": true}', 3.0, path)
            ids = list((body or {}).get("draftIds") or [])
            return HttpResult(200, json.dumps(ids).encode(), 3.0, path)
        if method == "POST" and path.endswith("/v2/order"):
            if self.v2_script:
                return self.v2_script.pop(0)
            return HttpResult(
                200, b'{"isSuccessful": true, "id": "OMS00000099"}', 3.0, path
            )
        if method == "GET" and path.startswith("/core/api/order"):
            return HttpResult(200, b'{"rank": 1, "volumeAhead": 0}', 1.0, path)
        return HttpResult(404, b'{"error":"not found"}', 1.0, path)


class ValidationTests(unittest.TestCase):
    def test_example_and_smoke_load(self) -> None:
        example = load_config(HERE / "config.example.toml")
        smoke = load_config(HERE / "smoke.a14.toml")
        self.assertTrue(example.dry_run)
        self.assertIn(example.mode, {"sequential", "batchCreate"})
        slots = [d.slot for g in example.groups for d in g.drafts]
        self.assertEqual(len(slots), len(set(slots)))
        self.assertTrue(all(s in {"group", "rapid", "per_draft"} for s in (
            g.schedule for g in example.groups
        )))
        self.assertEqual(smoke.groups[0].drafts[0].slot, "smoke-qty1:0")
        self.assertNotIn("/root/accts", example.accounts[0].token_cache)

    def test_auto_slot(self) -> None:
        doc = _doc()
        doc["groups"][0]["drafts"][0].pop("slot")
        doc["groups"][0]["drafts"].append(
            {
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 990,
                "quantity": 1,
            }
        )
        cfg = load_config(_dump(doc))
        self.assertEqual(cfg.groups[0].drafts[0].slot, "g:0")
        self.assertEqual(cfg.groups[0].drafts[1].slot, "g:1")

    def _raises(self, doc: dict) -> None:
        path = _dump(doc)
        with self.assertRaises(ValueError):
            load_config(path)

    def test_rejects_bad_values(self) -> None:
        cases = []
        qty = _doc()
        qty["groups"][0]["drafts"][0]["quantity"] = 0
        cases.append(qty)
        neg = _doc()
        neg["groups"][0]["drafts"][0]["quantity"] = -3
        cases.append(neg)
        frac = _doc()
        frac["groups"][0]["drafts"][0]["quantity"] = 1.5
        cases.append(frac)
        price = _doc()
        price["groups"][0]["drafts"][0]["price"] = 0
        cases.append(price)
        neg_px = _doc()
        neg_px["groups"][0]["drafts"][0]["price"] = -5
        cases.append(neg_px)
        side = _doc()
        side["groups"][0]["drafts"][0]["side"] = 2
        cases.append(side)
        unknown = _doc()
        unknown["groups"][0]["account"] = "missing"
        cases.append(unknown)
        sched = _doc()
        sched["groups"][0]["schedule"] = "sequential"
        cases.append(sched)
        mode = _doc()
        mode["mode"] = "batch"
        cases.append(mode)
        missing = _doc()
        missing["groups"][0]["fire_at"] = None
        cases.append(missing)
        per = _doc()
        per["groups"][0]["schedule"] = "per_draft"
        per["groups"][0]["drafts"][0].pop("fire_at", None)
        cases.append(per)
        mixed = _doc()
        mixed["mode"] = "batchCreate"
        mixed["groups"][0]["schedule"] = "per_draft"
        mixed["groups"][0]["drafts"][0]["fire_at"] = NOW
        cases.append(mixed)
        dup = _doc()
        dup["groups"][0]["drafts"].append(
            {
                "slot": "a",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 1,
                "quantity": 1,
            }
        )
        cases.append(dup)
        for doc in cases:
            self._raises(doc)

    def test_fifty_one_drafts(self) -> None:
        drafts = [
            {
                "slot": f"s{i}",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 1,
                "quantity": 1,
            }
            for i in range(51)
        ]
        doc = _doc()
        doc["groups"][0]["drafts"] = drafts
        self._raises(doc)


class IdMapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.map_path = self.root / "id-map.json"
        doc = _doc()
        doc["report_dir"] = str(self.root)
        doc["groups"][0]["drafts"] = [
            {
                "slot": "keep-a",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 1000,
                "quantity": 1,
            },
            {
                "slot": "keep-b",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 990,
                "quantity": 1,
            },
        ]
        self.cfg_path = _dump(doc)
        self.cfg = load_config(self.cfg_path)

    def test_skip_mapped_and_reorder(self) -> None:
        fake = FakeClient()
        fake.create_ids = ["draft-aaaa-111111", "draft-bbbb-222222"]
        code = cmd_create(
            self.cfg,
            _ns(id_map=str(self.map_path), commit_create=True),
            client_factory=lambda _name: fake,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.creates), 2)
        stored = load_id_map(self.map_path)
        self.assertEqual(stored["by_slot"]["keep-a"], "draft-aaaa-111111")
        self.assertEqual(stored["by_id"]["draft-bbbb-222222"], "keep-b")

        again = FakeClient()
        cmd_create(
            self.cfg,
            _ns(id_map=str(self.map_path), commit_create=True),
            client_factory=lambda _name: again,
        )
        self.assertEqual(again.creates, [])

        swapped = _doc()
        swapped["report_dir"] = str(self.root)
        swapped["groups"][0]["drafts"] = [
            {
                "slot": "keep-b",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 990,
                "quantity": 1,
            },
            {
                "slot": "keep-a",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 1000,
                "quantity": 1,
            },
        ]
        cfg2 = load_config(_dump(swapped))
        self.assertEqual(cfg2.groups[0].drafts[0].slot, "keep-b")
        third = FakeClient()
        cmd_create(
            cfg2,
            _ns(id_map=str(self.map_path), commit_create=True),
            client_factory=lambda _name: third,
        )
        self.assertEqual(third.creates, [])
        after = load_id_map(self.map_path)
        self.assertEqual(after["by_slot"]["keep-a"], "draft-aaaa-111111")
        self.assertEqual(after["by_slot"]["keep-b"], "draft-bbbb-222222")

    def test_crash_keeps_first_id(self) -> None:
        fake = FakeClient()
        fake.fail_create_after = 1
        fake.create_ids = ["draft-first-aaaaaaaa", "draft-second-bbbbbbbb"]
        with self.assertRaises(RuntimeError):
            cmd_create(
                self.cfg,
                _ns(id_map=str(self.map_path), commit_create=True),
                client_factory=lambda _name: fake,
            )
        stored = load_id_map(self.map_path)
        self.assertEqual(list(stored["by_slot"]), ["keep-a"])
        self.assertEqual(stored["by_slot"]["keep-a"], "draft-first-aaaaaaaa")
        retry = FakeClient()
        retry.create_ids = ["draft-second-bbbbbbbb"]
        cmd_create(
            self.cfg,
            _ns(id_map=str(self.map_path), commit_create=True),
            client_factory=lambda _name: retry,
        )
        self.assertEqual(len(retry.creates), 1)
        self.assertEqual(retry.creates[0]["price"], 990)
        final = load_id_map(self.map_path)
        self.assertEqual(final["by_slot"]["keep-a"], "draft-first-aaaaaaaa")
        self.assertEqual(final["by_slot"]["keep-b"], "draft-second-bbbbbbbb")


class DeleteTests(unittest.TestCase):
    def test_commit_and_non_2xx_and_ids(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        doc = _doc()
        doc["report_dir"] = str(root)
        doc["groups"][0]["drafts"] = [
            {
                "slot": "a",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 1000,
                "quantity": 1,
                "side": 0,
            },
            {
                "slot": "b",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 1000,
                "quantity": 1,
                "side": 0,
            },
        ]
        cfg = load_config(_dump(doc))
        map_path = root / "ids.json"
        map_path.write_text(
            json.dumps(
                {
                    "by_slot": {"a": "draft-stored-aaaaaaaa"},
                    "by_id": {"draft-stored-aaaaaaaa": "a"},
                    "drafts": [
                        {
                            "slot": "a",
                            "account": "lab",
                            "draft_id": "draft-stored-aaaaaaaa",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        preview = FakeClient()
        code = cmd_delete(
            cfg,
            _ns(id_map=str(map_path), slot=["a"]),
            client_factory=lambda _name: preview,
        )
        self.assertEqual(code, 0)
        self.assertEqual(preview.deletes, [])
        self.assertIn("a", load_id_map(map_path)["by_slot"])

        live = FakeClient()
        cmd_delete(
            cfg,
            _ns(id_map=str(map_path), slot=["a", "b"], commit_delete=True),
            client_factory=lambda _name: live,
        )
        self.assertEqual(live.deletes, ["draft-stored-aaaaaaaa"])
        self.assertNotIn("a", load_id_map(map_path)["by_slot"])

        map_path.write_text(
            json.dumps(
                {
                    "by_slot": {"a": "draft-stored-aaaaaaaa"},
                    "by_id": {"draft-stored-aaaaaaaa": "a"},
                    "drafts": [
                        {
                            "slot": "a",
                            "account": "lab",
                            "draft_id": "draft-stored-aaaaaaaa",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        bad = FakeClient()
        bad.delete_status = 500
        cmd_delete(
            cfg,
            _ns(id_map=str(map_path), slot=["a"], commit_delete=True),
            client_factory=lambda _name: bad,
        )
        self.assertEqual(load_id_map(map_path)["by_slot"]["a"], "draft-stored-aaaaaaaa")

        empty = root / "empty-ids.json"
        empty.write_text(json.dumps({"by_slot": {}, "by_id": {}, "drafts": []}), encoding="utf-8")
        extra = FakeClient()
        cmd_delete(
            cfg,
            _ns(
                id_map=str(empty),
                ids=["draft-external-zzzzzzzz"],
                account="lab",
                commit_delete=True,
            ),
            client_factory=lambda _name: extra,
        )
        self.assertEqual(extra.deletes, ["draft-external-zzzzzzzz"])
        self.assertEqual(load_id_map(map_path)["by_slot"]["a"], "draft-stored-aaaaaaaa")


class ClockTests(unittest.TestCase):
    def test_due_delta_and_wait(self) -> None:
        tz = ZoneInfo("Asia/Tehran")
        target = datetime(2026, 11, 24, 8, 45, 0, tzinfo=tz)
        self.assertEqual(due_delta(target, target), 0)
        self.assertLess(due_delta(target, target + timedelta(seconds=1)), 0)
        times = [
            datetime(2026, 11, 24, 8, 44, 58, tzinfo=tz),
            target,
        ]

        def now_fn() -> datetime:
            return times.pop(0) if len(times) > 1 else times[0]

        slept: list[float] = []
        wait_until(target, now_fn=now_fn, sleep_fn=slept.append)
        self.assertEqual(slept, [1.0])
        slept.clear()
        wait_until(target, now_fn=lambda: target + timedelta(seconds=5), sleep_fn=slept.append)
        self.assertEqual(slept, [])

    def test_parse_ms(self) -> None:
        self.assertEqual(parse_fire_at("08:45:00.050").microsecond, 50_000)


class IntentTests(unittest.TestCase):
    def _plans(self) -> list:
        groups = [
            GroupCfg(
                name="g",
                account="lab",
                schedule="group",
                fire_at=NOW,
                drafts=[
                    DraftCfg("IRO1TEST0001", "N", 1000, 1, slot="a"),
                    DraftCfg("IRO1TEST0001", "N", 990, 1, slot="b"),
                ],
            ),
            GroupCfg(
                name="h",
                account="lab",
                schedule="group",
                fire_at=NOW,
                drafts=[DraftCfg("IRO1OTHR0001", "M", 5, 1, slot="c")],
            ),
        ]
        plans = build_shot_plans(
            groups,
            id_by_key={"a": "draft-aaa-111", "b": "draft-bbb-222", "c": "draft-ccc-333"},
        )
        return plans

    def test_batch_is_one_body_per_group(self) -> None:
        plans = self._plans()
        g = [p for p in plans if p.group == "g"]
        h = [p for p in plans if p.group == "h"]
        cfg = AppConfig()
        left = batch_create_intent(g, cfg)
        right = batch_create_intent(h, cfg)
        self.assertEqual(left.body, batch_body(["draft-aaa-111", "draft-bbb-222"]))
        self.assertEqual(set(left.body), {"draftIds", "removeDraftAfterCreate", "orderFrom"})
        self.assertTrue(left.body["removeDraftAfterCreate"])
        self.assertEqual(left.body["orderFrom"], 34)
        self.assertEqual(right.body["draftIds"], ["draft-ccc-333"])
        self.assertFalse(set(left.draft_ids) & set(right.draft_ids))
        intent = sequential_intent(g[0], cfg)
        self.assertIn("not armed", intent.note)
        order = intent.body["order"]
        self.assertEqual(
            set(order),
            {
                "id",
                "symbolIsin",
                "symbolName",
                "price",
                "quantity",
                "side",
                "validityType",
                "orderFrom",
                "orderModelType",
            },
        )
        self.assertNotIn("validityDate", order)
        for banned in ("commission", "totalValue", "createDateTime", "easyState", "customerId"):
            self.assertNotIn(banned, order)
        self.assertEqual(order["orderModelType"], 2)
        self.assertEqual(order["orderFrom"], 34)

    def test_validity_and_lab_shape(self) -> None:
        cfg = AppConfig(host="https://api-mts.orbis.easytrader.ir")
        plan = build_shot_plans(
            [
                GroupCfg(
                    name="g",
                    account="lab",
                    fire_at=NOW,
                    drafts=[DraftCfg("IRO1", "N", 1, 1, validity_type=5, slot="a")],
                )
            ],
            id_by_key={"a": "draft-aaa-111"},
        )[0]
        with self.assertRaises(ValueError):
            v2_order_dict(plan, cfg)
        one = build_shot_plans(
            [
                GroupCfg(
                    name="g",
                    account="lab",
                    fire_at=NOW,
                    drafts=[DraftCfg("IRO1", "N", 1, 1, slot="a")],
                )
            ],
            id_by_key={"a": "draft-aaa-111"},
        )
        self.assertIsNone(lab_send_block(one, AppConfig(host="http://127.0.0.1:9")))
        two = self._plans()
        g = [p for p in two if p.group == "g"]
        broker = AppConfig(host="https://api-mts.orbis.easytrader.ir")
        self.assertIsNotNone(lab_send_block(g, broker))
        self.assertIsNone(lab_send_block(g, AppConfig(host="http://127.0.0.1:9")))
        self.assertIsNone(lab_batch_block([g]))
        self.assertIsNotNone(lab_batch_block([g, [p for p in two if p.group == "h"]]))


class ReportTests(unittest.TestCase):
    def test_sort_before_write(self) -> None:
        shots = [
            shot_record(
                index=2, account="lab", group="g", symbol_isin="I", symbol_name="N",
                draft_id="d2", mode="sequential", sent_ms=30, rank=None, cls="ok",
            ),
            shot_record(
                index=0, account="lab", group="g", symbol_isin="I", symbol_name="N",
                draft_id="d0", mode="sequential", sent_ms=10, rank=2, cls="ok",
            ),
            shot_record(
                index=1, account="lab", group="g", symbol_isin="I", symbol_name="N",
                draft_id="d1", mode="sequential", sent_ms=10, rank=1, cls="ok",
            ),
            shot_record(
                index=3, account="lab", group="g", symbol_isin="I", symbol_name="N",
                draft_id=None, mode="sequential", sent_ms=None, cls="dry_run",
            ),
        ]
        self.assertEqual([s["index"] for s in sort_shots(shots)], [1, 0, 2, 3])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "lab.json"
        write_report(path, {"account": "lab", "shots": shots, "meta": {"schema": "draft-fire/v2"}})
        loaded = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([s["index"] for s in loaded["shots"]], [1, 0, 2, 3])
        self.assertIsNone(loaded["shots"][-1]["sent_ms"])


class WarmupTests(unittest.TestCase):
    def test_warmup_reuses_connection(self) -> None:
        token = "unit-bearer-token"
        session = Session(access_token=token)
        self.assertNotIn(token, repr(session))
        conn = FakeConn()

        def factory(host: str, port: int, timeout: float) -> FakeConn:
            self.assertEqual(host, "127.0.0.1")
            return conn

        client = DraftClient(session, host="http://127.0.0.1:9", connection_factory=factory)
        client.warmup()
        self.assertEqual(conn.connects, 1)
        self.assertEqual(conn.calls, [])
        conn.queue.append(FakeResp(200, b"[]"))
        self.assertEqual(client.list_drafts(), [])
        conn.queue.append(FakeResp(200, b'{"id":"D00000001abcdefghijklmnopqrstuvwxyz"}'))
        created = client.create_draft(
            symbol_isin="IRO1TEST0001",
            symbol_name="N",
            price=1000,
            quantity=1,
            side=0,
            validity_type=0,
            order_model_type=2,
        )
        self.assertEqual(created["id"], "D00000001abcdefghijklmnopqrstuvwxyz")
        self.assertEqual(conn.connects, 1)
        self.assertEqual(len(conn.calls), 2)
        body = json.loads(conn.calls[-1][2].decode())
        self.assertEqual(
            set(body["draft"]),
            {
                "validityType",
                "symbolIsin",
                "symbolName",
                "price",
                "quantity",
                "side",
                "orderModelType",
            },
        )
        self.assertEqual(body["draft"]["orderModelType"], 2)
        self.assertNotIn(token, json.dumps(body))


class CommandGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old = os.environ.pop("DRAFT_FIRE_LAB", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        os.environ.pop("DRAFT_FIRE_LAB", None)
        if self._old is not None:
            os.environ["DRAFT_FIRE_LAB"] = self._old

    def _cfg(self, **overrides) -> AppConfig:
        doc = _doc(**overrides)
        doc["report_dir"] = str(self.root)
        return load_config(_dump(doc))

    def _map(self, slots: dict[str, str]) -> Path:
        path = self.root / "id-map.json"
        path.write_text(
            json.dumps(
                {
                    "by_slot": slots,
                    "by_id": {v: k for k, v in slots.items()},
                    "drafts": [
                        {"slot": slot, "account": "lab", "draft_id": did}
                        for slot, did in slots.items()
                    ],
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_create_needs_commit(self) -> None:
        cfg = self._cfg()
        called = {"n": 0}

        def factory(_name: str) -> FakeClient:
            called["n"] += 1
            return FakeClient()

        code = cmd_create(cfg, _ns(commit_create=False), client_factory=factory)
        self.assertEqual(code, 0)
        self.assertEqual(called["n"], 0)

    def test_dry_run_ignores_config_confirm_and_dry_run_false(self) -> None:
        doc = _doc(dry_run=False)
        doc["report_dir"] = str(self.root)
        cfg = load_config(_dump(doc))
        self.assertTrue(cfg.confirm)
        map_path = self._map({"a": "draft-aaa-111111"})

        def factory(_name: str) -> FakeClient:
            raise AssertionError("order client opened")

        code = cmd_send_sequential(
            cfg,
            _ns(id_map=str(map_path), now=NOW),
            client_factory=factory,
        )
        self.assertEqual(code, 0)
        report = json.loads(next(self.root.rglob("lab.json")).read_text(encoding="utf-8"))
        shot = report["shots"][0]
        self.assertEqual(shot["class"], "dry_run")
        self.assertIsNotNone(shot["scheduled_ms"])
        self.assertIsNone(shot["sent_ms"])
        self.assertIsNone(shot["response_ms"])
        self.assertIsNone(shot["http_status"])
        self.assertIsNone(shot["rank"])
        self.assertEqual(report["meta"]["schema"], "draft-fire/v2")

    def test_partial_flags_and_missing_lab_do_not_post(self) -> None:
        doc = _doc(dry_run=False)
        doc["report_dir"] = str(self.root)
        cfg = load_config(_dump(doc))
        map_path = self._map({"a": "draft-aaa-111111"})

        def factory(_name: str) -> FakeClient:
            raise AssertionError("order client opened")

        code = cmd_send_sequential(
            cfg,
            _ns(id_map=str(map_path), now=NOW, live=True),
            client_factory=factory,
        )
        self.assertEqual(code, 2)
        with self.assertRaises(SystemExit) as ctx:
            cmd_send_sequential(
                cfg,
                _ns(id_map=str(map_path), now=NOW, live=True, confirm=True),
                client_factory=factory,
            )
        self.assertEqual(ctx.exception.code, 2)

    def test_past_and_allow_past_live(self) -> None:
        cfg = self._cfg()
        map_path = self._map({"a": "draft-aaa-111111"})

        def factory(_name: str) -> FakeClient:
            raise AssertionError("order client opened")

        with self.assertRaises(SystemExit) as ctx:
            cmd_send_sequential(
                cfg,
                _ns(id_map=str(map_path), now="09:00:00"),
                client_factory=factory,
            )
        self.assertEqual(ctx.exception.code, 2)
        with self.assertRaises(SystemExit) as ctx2:
            cmd_send_batch(
                self._cfg(mode="batchCreate"),
                _ns(live=True, allow_past=True, now=NOW),
                client_factory=factory,
            )
        self.assertEqual(ctx2.exception.code, 2)

    def test_batch_live_and_bad_shape(self) -> None:
        os.environ["DRAFT_FIRE_LAB"] = "LAB-BATCH-1"
        doc = _doc(mode="batchCreate", dry_run=False)
        doc["report_dir"] = str(self.root)
        doc["groups"][0]["spacing_ms"] = 800
        doc["groups"][0]["drafts"] = [
            {"slot": "a", "symbol_isin": "IRO1TEST0001", "symbol_name": "N", "price": 1000, "quantity": 1},
            {"slot": "b", "symbol_isin": "IRO1TEST0001", "symbol_name": "N", "price": 990, "quantity": 1},
        ]
        cfg = load_config(_dump(doc))
        map_path = self._map({"a": "draft-aaa-111111", "b": "draft-bbb-222222"})
        fake = FakeClient()
        slept: list[float] = []
        opened = {"n": 0}

        def factory(_name: str) -> FakeClient:
            opened["n"] += 1
            return fake

        code = cmd_send_batch(
            cfg,
            _ns(id_map=str(map_path), now=NOW, live=True, confirm=True),
            client_factory=factory,
            sleep_fn=slept.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(opened["n"], 1)
        self.assertEqual(fake.warmups, 1)
        self.assertEqual(slept, [])
        self.assertEqual(fake.deletes, [])
        self.assertEqual(len(fake.requests), 1)
        method, path, body = fake.requests[0]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/core/api/order/batchCreate")
        self.assertEqual(
            body,
            {
                "draftIds": ["draft-aaa-111111", "draft-bbb-222222"],
                "removeDraftAfterCreate": True,
                "orderFrom": 34,
            },
        )
        report = json.loads(next(self.root.rglob("lab.json")).read_text(encoding="utf-8"))
        self.assertEqual(report["shots"][0]["accepted_draft_ids"], body["draftIds"])
        self.assertIsNone(report["shots"][0]["order_id"])
        self.assertIsNone(report["shots"][0]["rank"])
        self.assertNotIn("a", load_id_map(map_path)["by_slot"])

        fake.batch_mode = "object"
        map_path.write_text(
            json.dumps(
                {
                    "by_slot": {"a": "draft-aaa-111111", "b": "draft-bbb-222222"},
                    "by_id": {"draft-aaa-111111": "a", "draft-bbb-222222": "b"},
                    "drafts": [],
                }
            ),
            encoding="utf-8",
        )
        before = len(fake.deletes)
        code = cmd_send_batch(
            cfg,
            _ns(id_map=str(map_path), now=NOW, live=True, confirm=True),
            client_factory=factory,
            sleep_fn=slept.append,
        )
        self.assertEqual(code, 2)
        self.assertEqual(len(fake.deletes), before)
        self.assertEqual(load_id_map(map_path)["by_slot"]["a"], "draft-aaa-111111")

    def test_rapid_spacing_and_per_draft_and_broker_shape(self) -> None:
        os.environ["DRAFT_FIRE_LAB"] = "LAB-SEND-1"
        doc = _doc(mode="sequential", dry_run=False)
        doc["report_dir"] = str(self.root / "rapid")
        doc["groups"][0]["schedule"] = "rapid"
        doc["groups"][0]["spacing_ms"] = 25
        doc["groups"][0]["drafts"] = [
            {"slot": "a", "symbol_isin": "IRO1TEST0001", "symbol_name": "N", "price": 1000, "quantity": 1},
            {"slot": "b", "symbol_isin": "IRO1TEST0001", "symbol_name": "N", "price": 990, "quantity": 1},
        ]
        cfg = load_config(_dump(doc))
        map_path = self.root / "rapid-ids.json"
        map_path.write_text(
            json.dumps(
                {
                    "by_slot": {"a": "draft-aaa-111111", "b": "draft-bbb-222222"},
                    "by_id": {"draft-aaa-111111": "a", "draft-bbb-222222": "b"},
                    "drafts": [
                        {"slot": "a", "account": "lab", "draft_id": "draft-aaa-111111"},
                        {"slot": "b", "account": "lab", "draft_id": "draft-bbb-222222"},
                    ],
                }
            ),
            encoding="utf-8",
        )
        fake = FakeClient()
        fake.v2_script = [
            HttpResult(200, b'{"isSuccessful": true, "id": "OMS00000001"}', 4.0, ""),
            HttpResult(
                200,
                b'{"isSuccessful": false, "omsError": "13021 OrderIntervalError"}',
                4.0,
                "",
            ),
        ]
        slept: list[float] = []
        code = cmd_send_sequential(
            cfg,
            _ns(id_map=str(map_path), now=NOW, live=True, confirm=True),
            client_factory=lambda _name: fake,
            sleep_fn=slept.append,
        )
        self.assertEqual(code, 2)
        self.assertEqual(len(slept), 1)
        self.assertAlmostEqual(slept[0], 0.025)
        self.assertEqual(fake.warmups, 1)
        self.assertEqual(fake.deletes, ["draft-aaa-111111"])
        orders = [body["order"] for _m, path, body in fake.requests if path.endswith("/v2/order")]
        self.assertEqual(len(orders), 2)
        self.assertEqual(set(orders[0]), set(v2_order_dict(
            build_shot_plans(cfg.groups, id_by_key={"a": "draft-aaa-111111"})[0], cfg
        )))
        report = json.loads(next((self.root / "rapid").rglob("lab.json")).read_text(encoding="utf-8"))
        by_slot = {s["slot"]: s for s in report["shots"]}
        self.assertEqual(by_slot["a"]["class"], "ok")
        self.assertEqual(by_slot["a"]["order_id"], "OMS00000001")
        self.assertEqual(by_slot["a"]["rank"], 1)
        self.assertIsNone(by_slot["a"]["accepted_draft_ids"])
        self.assertEqual(by_slot["b"]["class"], "13021")
        self.assertIsNone(by_slot["b"]["order_id"])
        self.assertIn("b", load_id_map(map_path)["by_slot"])
        self.assertNotIn("a", load_id_map(map_path)["by_slot"])

        per = _doc(mode="sequential", dry_run=False)
        per["report_dir"] = str(self.root / "per")
        per["groups"][0]["schedule"] = "per_draft"
        per["groups"][0]["spacing_ms"] = 500
        per["groups"][0]["drafts"] = [
            {
                "slot": "p",
                "symbol_isin": "IRO1TEST0001",
                "symbol_name": "N",
                "price": 1,
                "quantity": 1,
                "fire_at": NOW,
            }
        ]
        per_cfg = load_config(_dump(per))
        per_map = self.root / "per-ids.json"
        per_map.write_text(
            json.dumps({"by_slot": {"p": "draft-ppp-333333"}, "by_id": {}, "drafts": []}),
            encoding="utf-8",
        )
        per_fake = FakeClient()
        per_slept: list[float] = []
        code = cmd_send_sequential(
            per_cfg,
            _ns(id_map=str(per_map), now=NOW, live=True, confirm=True),
            client_factory=lambda _name: per_fake,
            sleep_fn=per_slept.append,
        )
        self.assertEqual(code, 0)
        self.assertEqual(per_slept, [])

        broker = _doc(mode="sequential", dry_run=False, host="https://api-mts.orbis.easytrader.ir")
        broker["report_dir"] = str(self.root / "broker")
        broker["groups"][0]["drafts"] = [
            {"slot": "a", "symbol_isin": "IRO1TEST0001", "symbol_name": "N", "price": 1, "quantity": 1},
            {"slot": "b", "symbol_isin": "IRO1TEST0001", "symbol_name": "N", "price": 2, "quantity": 1},
        ]
        broker_cfg = load_config(_dump(broker))
        broker_map = self.root / "broker-ids.json"
        broker_map.write_text(
            json.dumps(
                {
                    "by_slot": {"a": "draft-aaa-111111", "b": "draft-bbb-222222"},
                    "by_id": {},
                    "drafts": [],
                }
            ),
            encoding="utf-8",
        )
        os.environ.pop("DRAFT_FIRE_LAB", None)

        def boom(_name: str) -> FakeClient:
            raise AssertionError("broker host must not open an order client for two drafts")

        self.assertIsNotNone(lab_send_block(
            build_shot_plans(broker_cfg.groups, id_by_key={"a": "x", "b": "y"}),
            broker_cfg,
        ))
        with self.assertRaises(SystemExit):
            cmd_send_sequential(
                broker_cfg,
                _ns(id_map=str(broker_map), now=NOW, live=True, confirm=True),
                client_factory=boom,
            )

    def test_batch_mode_is_not_many_singles(self) -> None:
        cfg = self._cfg(mode="batchCreate")

        def factory(_name: str) -> FakeClient:
            raise AssertionError("opened")

        with self.assertRaises(SystemExit):
            cmd_send_sequential(cfg, _ns(now=NOW), client_factory=factory)

    def test_arm_does_not_post(self) -> None:
        doc = _doc(mode="batchCreate")
        doc["report_dir"] = str(self.root)
        doc["groups"][0]["drafts"] = [
            {"slot": "a", "symbol_isin": "IRO1TEST0001", "symbol_name": "N", "price": 1, "quantity": 1},
            {"slot": "b", "symbol_isin": "IRO1TEST0001", "symbol_name": "N", "price": 2, "quantity": 1},
        ]
        cfg = load_config(_dump(doc))
        slept: list[float] = []
        from io import StringIO
        from contextlib import redirect_stdout

        buf = StringIO()
        with redirect_stdout(buf):
            code = cmd_arm(cfg, _ns(wait=True, now=NOW), sleep_fn=slept.append)
        self.assertEqual(code, 0)
        self.assertEqual(slept, [])
        text = buf.getvalue()
        self.assertEqual(text.count("arm does not send orders"), 1)
        self.assertEqual(text.count("[batchCreate]"), 1)
        self.assertNotIn("removeDraftAfterCreate", text)

    def test_force_live_removed(self) -> None:
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["-c", "x.toml", "send-sequential", "--force-live"])


if __name__ == "__main__":
    unittest.main()

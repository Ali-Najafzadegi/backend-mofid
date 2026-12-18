"""Loopback integration. The lab env is set only when host is 127.0.0.1."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "run.py"
MOCK = ROOT / "oms_mock.py"
FIRE = "08:45:00.000"


def _token_file(path: Path, token: str) -> None:
    path.write_text(
        json.dumps({"access_token": token, "expires_at": 0}),
        encoding="utf-8",
    )


def _write_cfg(path: Path, host: str, body: dict) -> None:
    if urlparse(host).hostname != "127.0.0.1":
        raise AssertionError("integration config must use 127.0.0.1")
    path.write_text(json.dumps(body), encoding="utf-8")


def _run(args: list[str], *, lab: str | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("DRAFT_FIRE_LAB", None)
    if lab:
        env["DRAFT_FIRE_LAB"] = lab
    return subprocess.run(
        [sys.executable, str(RUN), *args],
        cwd="/tmp",
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )


def _health(port: int) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
        return json.loads(resp.read().decode())


def _drafts(port: int, token: str) -> list:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/easy/api/draft",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode())


def _shots(report_dir: Path) -> list:
    files = list(report_dir.rglob("*.json"))
    if not files:
        return []
    data = json.loads(files[0].read_text(encoding="utf-8"))
    return data.get("shots") or []


class LoopbackMock(unittest.TestCase):
    def start_mock(self, cycle: str = "ok") -> tuple[subprocess.Popen, int]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["MOCK_CYCLE"] = cycle
        env.pop("DRAFT_FIRE_LAB", None)
        proc = subprocess.Popen(
            [sys.executable, str(MOCK)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd="/tmp",
        )
        assert proc.stdout is not None
        line = proc.stdout.readline().decode()
        if not line.startswith("PORT "):
            err = b""
            if proc.stderr is not None:
                err = proc.stderr.read()
            proc.kill()
            self.fail(f"mock did not bind: {line!r} {err.decode(errors='replace')}")
        port = int(line.split()[1])
        self.addCleanup(self._stop, proc)
        return proc, port

    @staticmethod
    def _stop(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()

    def assert_cli(self, proc: subprocess.CompletedProcess, code: int = 0) -> subprocess.CompletedProcess:
        if proc.returncode != code:
            self.fail(
                f"exit {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return proc

    def test_mock_flow(self) -> None:
        _proc, port = self.start_mock("ok")
        host = f"http://127.0.0.1:{port}"
        self.assertEqual(urlparse(host).hostname, "127.0.0.1")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        lab_token = root / "lab.json"
        lab2_token = root / "lab2.json"
        _token_file(lab_token, "lab-token-aaa")
        _token_file(lab2_token, "lab-token-bbb")
        report_a = root / "reports-a"
        report_b = root / "reports-b"
        report_c = root / "reports-c"
        map_a = root / "map-a.json"
        map_b = root / "map-b.json"
        map_c = root / "map-c.json"
        map_e = root / "map-e.json"

        def base(mode: str, dry_run: bool, accounts: list, groups: list, report: Path) -> dict:
            return {
                "host": host,
                "mode": mode,
                "dry_run": dry_run,
                "confirm": True,
                "side": 0,
                "validity_type": 0,
                "order_from": 34,
                "order_model_type": 2,
                "timezone": "Asia/Tehran",
                "report_dir": str(report),
                "accounts": accounts,
                "groups": groups,
            }

        lab_accounts = [{"name": "lab", "token_cache": str(lab_token)}]
        lab2_accounts = [{"name": "lab2", "token_cache": str(lab2_token)}]
        book = {
            "name": "book",
            "account": "lab",
            "schedule": "group",
            "fire_at": FIRE,
            "drafts": [
                {
                    "slot": "p1",
                    "symbol_isin": "IRO1TEST0001",
                    "symbol_name": "مایکت",
                    "price": 1000,
                    "quantity": 1,
                },
                {
                    "slot": "p2",
                    "symbol_isin": "IRO1TEST0001",
                    "symbol_name": "مایکت",
                    "price": 990,
                    "quantity": 1,
                },
            ],
        }
        other_symbol = {
            "name": "other",
            "account": "lab",
            "schedule": "group",
            "fire_at": FIRE,
            "drafts": [
                {
                    "slot": "p3",
                    "symbol_isin": "IRO1OTHR0001",
                    "symbol_name": "کاوان",
                    "price": 500,
                    "quantity": 1,
                },
            ],
        }
        cfg_a = root / "a.json"
        _write_cfg(
            cfg_a,
            host,
            base("batchCreate", False, lab_accounts, [book, other_symbol], report_a),
        )

        # (a) create three, list, delete one by slot
        created = self.assert_cli(
            _run(["-c", str(cfg_a), "--id-map", str(map_a), "create", "--commit-create"])
        )
        self.assertNotIn("lab-token-aaa", created.stdout + created.stderr)
        listed = self.assert_cli(
            _run(["-c", str(cfg_a), "--id-map", str(map_a), "list", "--account", "lab"])
        )
        self.assertIn("3 draft(s)", listed.stdout)
        stored = json.loads(map_a.read_text(encoding="utf-8"))["by_slot"]
        for did in stored.values():
            self.assertNotIn(did, created.stdout)
            self.assertNotIn(did, listed.stdout)
        rows = _drafts(port, "lab-token-aaa")
        self.assertEqual(len(rows), 3)
        prices = sorted(row["price"] for row in rows if row["symbolIsin"] == "IRO1TEST0001")
        self.assertEqual(prices, [990, 1000])

        # (d) a second account cannot see the first account's drafts
        cfg_d = root / "d.json"
        _write_cfg(
            cfg_d,
            host,
            base(
                "sequential",
                False,
                lab2_accounts,
                [
                    {
                        "name": "other",
                        "account": "lab2",
                        "schedule": "group",
                        "fire_at": FIRE,
                        "drafts": [
                            {
                                "slot": "q1",
                                "symbol_isin": "IRO1OTHR0001",
                                "symbol_name": "کاوان",
                                "price": 400,
                                "quantity": 1,
                            }
                        ],
                    }
                ],
                root / "reports-d",
            ),
        )
        self.assert_cli(
            _run(["-c", str(cfg_d), "--id-map", str(map_a) + ".lab2", "create", "--commit-create"])
        )
        lab_rows = _drafts(port, "lab-token-aaa")
        lab2_rows = _drafts(port, "lab-token-bbb")
        lab_ids = {row["id"] for row in lab_rows}
        lab2_ids = {row["id"] for row in lab2_rows}
        self.assertEqual(len(lab_ids), 3)
        self.assertEqual(len(lab2_ids), 1)
        self.assertTrue(lab_ids.isdisjoint(lab2_ids))
        listed2 = self.assert_cli(
            _run(["-c", str(cfg_d), "list", "--account", "lab2"])
        )
        self.assertIn("1 draft(s)", listed2.stdout)
        self.assertNotIn("lab-token-bbb", listed2.stdout)

        deleted = self.assert_cli(
            _run(
                [
                    "-c",
                    str(cfg_a),
                    "--id-map",
                    str(map_a),
                    "delete",
                    "--slot",
                    "p3",
                    "--commit-delete",
                ]
            )
        )
        self.assertNotIn(stored["p3"], deleted.stdout)
        self.assertEqual(len(_drafts(port, "lab-token-aaa")), 2)
        self.assertEqual(len(_drafts(port, "lab-token-bbb")), 1)
        deletes_before_batch = _health(port)["delete_posts"]

        # (b) group batch of the two remaining same-symbol drafts
        batched = self.assert_cli(
            _run(
                [
                    "-c",
                    str(cfg_a),
                    "--id-map",
                    str(map_a),
                    "send-batch",
                    "--live",
                    "--confirm",
                    "--now",
                    FIRE,
                ],
                lab="LAB-BATCH-1",
            )
        )
        self.assertNotIn("removeDraftAfterCreate", batched.stdout)
        health = _health(port)
        self.assertEqual(health["batch_posts"], 1)
        self.assertEqual(health["delete_posts"], deletes_before_batch)
        body = health["batch_bodies"][0]
        self.assertEqual(
            set(body),
            {"draftIds", "removeDraftAfterCreate", "orderFrom"},
        )
        self.assertEqual(body["removeDraftAfterCreate"], True)
        self.assertEqual(body["orderFrom"], 34)
        self.assertEqual(body["draftIds"], [stored["p1"], stored["p2"]])
        self.assertNotIn(stored["p3"], body["draftIds"])
        self.assertTrue(lab2_ids.isdisjoint(body["draftIds"]))
        self.assertEqual(_drafts(port, "lab-token-aaa"), [])
        self.assertEqual(len(_drafts(port, "lab-token-bbb")), 1)
        batch_shots = _shots(report_a)
        self.assertTrue(batch_shots)
        self.assertEqual(batch_shots[0]["accepted_draft_ids"], [stored["p1"], stored["p2"]])
        self.assertIsNone(batch_shots[0]["order_id"])
        self.assertIsNone(batch_shots[0]["rank"])
        self.assertEqual(json.loads((report_a).joinpath(
            next(report_a.rglob("*.json")).relative_to(report_a)
        ).read_text(encoding="utf-8"))["meta"]["schema"], "draft-fire/v2")
        for did in stored.values():
            self.assertNotIn(did, batched.stdout)

        # (c) one LAB-SEND-1
        cfg_c = root / "c.json"
        _write_cfg(
            cfg_c,
            host,
            base(
                "sequential",
                False,
                lab_accounts,
                [
                    {
                        "name": "solo",
                        "account": "lab",
                        "schedule": "per_draft",
                        "drafts": [
                            {
                                "slot": "solo",
                                "symbol_isin": "IRO1TEST0001",
                                "symbol_name": "مایکت",
                                "price": 1000,
                                "quantity": 1,
                                "fire_at": FIRE,
                                "validity_type": 0,
                            }
                        ],
                    }
                ],
                report_c,
            ),
        )
        self.assert_cli(
            _run(["-c", str(cfg_c), "--id-map", str(map_c), "create", "--commit-create"])
        )
        solo_id = json.loads(map_c.read_text(encoding="utf-8"))["by_slot"]["solo"]
        sent = self.assert_cli(
            _run(
                [
                    "-c",
                    str(cfg_c),
                    "--id-map",
                    str(map_c),
                    "send-sequential",
                    "--live",
                    "--confirm",
                    "--now",
                    FIRE,
                ],
                lab="LAB-SEND-1",
            )
        )
        self.assertNotIn(solo_id, sent.stdout)
        health = _health(port)
        self.assertEqual(health["v2_posts"], 1)
        v2_body = health["v2_orders"][0]
        Path("/tmp/draft-fire-v2-body.json").write_text(
            json.dumps(v2_body, ensure_ascii=False),
            encoding="utf-8",
        )
        order = v2_body["order"]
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
        self.assertEqual(order["id"], solo_id)
        self.assertEqual(order["symbolIsin"], "IRO1TEST0001")
        self.assertEqual(order["symbolName"], "مایکت")
        self.assertEqual(order["price"], 1000)
        self.assertEqual(order["quantity"], 1)
        self.assertEqual(order["side"], 0)
        self.assertEqual(order["validityType"], 0)
        self.assertEqual(order["orderFrom"], 34)
        self.assertEqual(order["orderModelType"], 2)
        self.assertNotIn("validityDate", order)
        for banned in ("commission", "totalValue", "createDateTime", "easyState", "customerId"):
            self.assertNotIn(banned, order)
        self.assertEqual(_drafts(port, "lab-token-aaa"), [])
        send_shots = _shots(report_c)
        self.assertEqual(send_shots[0]["order_id"][:3], "OMS")
        self.assertEqual(send_shots[0]["class"], "ok")
        self.assertIsNone(send_shots[0]["accepted_draft_ids"])
        self.assertNotIn("lab-token-aaa", sent.stdout + sent.stderr)

        # (e) rapid pair on a fresh mock whose second v2/order is 13021
        _proc_e, port_e = self.start_mock("ok,13021")
        host_e = f"http://127.0.0.1:{port_e}"
        report_e = root / "reports-e"
        cfg_e = root / "e.json"
        _write_cfg(
            cfg_e,
            host_e,
            {
                "host": host_e,
                "mode": "sequential",
                "dry_run": False,
                "confirm": True,
                "side": 0,
                "validity_type": 0,
                "order_from": 34,
                "order_model_type": 2,
                "timezone": "Asia/Tehran",
                "report_dir": str(report_e),
                "accounts": lab_accounts,
                "groups": [
                    {
                        "name": "rapid",
                        "account": "lab",
                        "schedule": "rapid",
                        "fire_at": FIRE,
                        "spacing_ms": 0,
                        "drafts": [
                            {
                                "slot": "e1",
                                "symbol_isin": "IRO1TEST0001",
                                "symbol_name": "مایکت",
                                "price": 1000,
                                "quantity": 1,
                            },
                            {
                                "slot": "e2",
                                "symbol_isin": "IRO1TEST0001",
                                "symbol_name": "مایکت",
                                "price": 980,
                                "quantity": 1,
                            },
                        ],
                    }
                ],
            },
        )
        self.assert_cli(
            _run(["-c", str(cfg_e), "--id-map", str(map_e), "create", "--commit-create"])
        )
        rapid_ids = json.loads(map_e.read_text(encoding="utf-8"))["by_slot"]
        rapid = _run(
            [
                "-c",
                str(cfg_e),
                "--id-map",
                str(map_e),
                "send-sequential",
                "--live",
                "--confirm",
                "--now",
                FIRE,
            ],
            lab="LAB-SEND-1",
        )
        self.assertEqual(rapid.returncode, 2, rapid.stdout + rapid.stderr)
        health_e = _health(port_e)
        self.assertEqual(health_e["v2_posts"], 2)
        self.assertEqual(health_e["order_posts"], 2)
        left = _drafts(port_e, "lab-token-aaa")
        self.assertEqual([row["id"] for row in left], [rapid_ids["e2"]])
        rapid_shots = {shot["slot"]: shot for shot in _shots(report_e)}
        self.assertEqual(rapid_shots["e1"]["class"], "ok")
        self.assertTrue(rapid_shots["e1"]["order_id"])
        self.assertEqual(rapid_shots["e2"]["class"], "13021")
        self.assertIsNone(rapid_shots["e2"]["order_id"])
        self.assertNotIn(rapid_ids["e1"], rapid.stdout)
        self.assertNotIn(rapid_ids["e2"], rapid.stdout)

        # (f) dry-run send performs zero order POSTs
        _proc_f, port_f = self.start_mock("ok")
        host_f = f"http://127.0.0.1:{port_f}"
        report_f = root / "reports-f"
        cfg_f = root / "f.json"
        _write_cfg(
            cfg_f,
            host_f,
            {
                "host": host_f,
                "mode": "batchCreate",
                "dry_run": True,
                "confirm": True,
                "side": 0,
                "validity_type": 0,
                "order_from": 34,
                "order_model_type": 2,
                "timezone": "Asia/Tehran",
                "report_dir": str(report_f),
                "accounts": [{"name": "lab", "token_cache": str(lab_token)}],
                "groups": [
                    {
                        "name": "book",
                        "account": "lab",
                        "schedule": "group",
                        "fire_at": FIRE,
                        "spacing_ms": 50,
                        "drafts": [
                            {
                                "slot": "f1",
                                "symbol_isin": "IRO1TEST0001",
                                "symbol_name": "مایکت",
                                "price": 1000,
                                "quantity": 1,
                            },
                            {
                                "slot": "f2",
                                "symbol_isin": "IRO1TEST0001",
                                "symbol_name": "مایکت",
                                "price": 990,
                                "quantity": 1,
                            },
                        ],
                    }
                ],
            },
        )
        self.assert_cli(
            _run(["-c", str(cfg_f), "--id-map", str(map_b), "create", "--commit-create"])
        )
        dry = self.assert_cli(
            _run(
                [
                    "-c",
                    str(cfg_f),
                    "--id-map",
                    str(map_b),
                    "send-batch",
                    "--now",
                    FIRE,
                ]
            )
        )
        self.assertIn("dry-run", dry.stdout)
        health_f = _health(port_f)
        self.assertEqual(health_f["order_posts"], 0)
        self.assertEqual(health_f["batch_posts"], 0)
        self.assertEqual(health_f["v2_posts"], 0)
        seq = _doc_seq = root / "f-seq.json"
        _write_cfg(
            seq,
            host_f,
            {
                "host": host_f,
                "mode": "sequential",
                "dry_run": False,
                "confirm": True,
                "side": 0,
                "validity_type": 0,
                "order_from": 34,
                "order_model_type": 2,
                "timezone": "Asia/Tehran",
                "report_dir": str(root / "reports-f2"),
                "accounts": [{"name": "lab", "token_cache": str(lab_token)}],
                "groups": [
                    {
                        "name": "book",
                        "account": "lab",
                        "schedule": "rapid",
                        "fire_at": FIRE,
                        "spacing_ms": 10,
                        "drafts": [
                            {
                                "slot": "f1",
                                "symbol_isin": "IRO1TEST0001",
                                "symbol_name": "مایکت",
                                "price": 1000,
                                "quantity": 1,
                            }
                        ],
                    }
                ],
            },
        )
        # Same slot name in a different map: point at the batch map which has f1.
        dry_seq = self.assert_cli(
            _run(
                [
                    "-c",
                    str(seq),
                    "--id-map",
                    str(map_b),
                    "send-sequential",
                    "--now",
                    FIRE,
                ]
            )
        )
        self.assertIn("dry-run", dry_seq.stdout)
        health_f = _health(port_f)
        self.assertEqual(health_f["order_posts"], 0)
        self.assertEqual(health_f["v2_posts"], 0)
        self.assertEqual(len(_drafts(port_f, "lab-token-aaa")), 2)


if __name__ == "__main__":
    unittest.main()

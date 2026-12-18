"""Unit tests — no live broker."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

from config import load_config  # noqa: E402
from fire_modes import refuse_live_batch, sequential_intent  # noqa: E402
from redact import mask_id, scrub_obj, scrub_text  # noqa: E402
from schedule import build_shot_plans, parse_fire_at  # noqa: E402
from config import DraftCfg, GroupCfg, AppConfig  # noqa: E402


class RedactTests(unittest.TestCase):
    def test_scrub_bearer(self):
        t = scrub_text("Authorization: Bearer abc.def.ghi")
        self.assertNotIn("abc.def", t)
        self.assertIn("<redacted>", t)

    def test_mask_customer(self):
        self.assertTrue(mask_id("1234567890").endswith("7890"))
        obj = scrub_obj({"customerId": "11294591388001", "price": 1})
        self.assertNotEqual(obj["customerId"], "11294591388001")
        self.assertEqual(obj["price"], 1)


class ConfigTests(unittest.TestCase):
    def test_toml_example_loads(self):
        path = HERE / "config.example.toml"
        cfg = load_config(path)
        self.assertTrue(cfg.dry_run)
        self.assertGreaterEqual(len(cfg.accounts), 1)
        self.assertGreaterEqual(len(cfg.groups), 1)

    def test_json_roundtrip(self):
        raw = {
            "dry_run": True,
            "accounts": [{"name": "A14", "token_cache": "/tmp/x"}],
            "groups": [
                {
                    "name": "g",
                    "account": "A14",
                    "schedule": "group",
                    "fire_at": "08:45:00",
                    "drafts": [
                        {
                            "symbol_isin": "IRO5MYKT0001",
                            "symbol_name": "X",
                            "price": 1,
                            "quantity": 1,
                        }
                    ],
                }
            ],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(raw, f)
            path = Path(f.name)
        cfg = load_config(path)
        self.assertEqual(cfg.accounts[0].name, "A14")
        self.assertEqual(cfg.groups[0].drafts[0].quantity, 1)


class ScheduleTests(unittest.TestCase):
    def test_group_vs_per_draft(self):
        groups = [
            GroupCfg(
                name="g",
                account="A14",
                schedule="group",
                fire_at="08:45:00.000",
                drafts=[
                    DraftCfg("IRO1", "A", 1, 1),
                    DraftCfg("IRO1", "A", 2, 1),
                ],
            ),
            GroupCfg(
                name="p",
                account="A14",
                schedule="per_draft",
                drafts=[
                    DraftCfg("IRO2", "B", 1, 1, fire_at="08:45:00.100"),
                    DraftCfg("IRO2", "B", 1, 1, fire_at="08:45:00.200"),
                ],
            ),
        ]
        plans = build_shot_plans(groups)
        self.assertEqual(plans[0].fire_at, "08:45:00.000")
        self.assertEqual(plans[2].fire_at, "08:45:00.100")
        self.assertEqual(plans[3].fire_at, "08:45:00.200")

    def test_parse_ms(self):
        dt = parse_fire_at("08:45:00.050")
        self.assertEqual(dt.microsecond, 50_000)


class GateTests(unittest.TestCase):
    def test_batch_refuse(self):
        self.assertIsNotNone(refuse_live_batch(live=False, confirm=False, dry_run=True))
        self.assertIsNotNone(refuse_live_batch(live=True, confirm=False, dry_run=False))
        self.assertIsNone(refuse_live_batch(live=True, confirm=True, dry_run=False))

    def test_sequential_not_armed_note(self):
        cfg = AppConfig()
        plan = build_shot_plans(
            [
                GroupCfg(
                    name="g",
                    account="A14",
                    fire_at="08:45:00",
                    drafts=[DraftCfg("IRO1", "A", 1, 1)],
                )
            ]
        )[0]
        intent = sequential_intent(plan, cfg)
        self.assertIn("not armed", intent.note)


if __name__ == "__main__":
    unittest.main()

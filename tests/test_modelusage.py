import datetime as dt
import json
import tempfile
import time
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.llm.modelusage import model_events
from apogeus.llm.providers import Completion, ProviderError
from tests.test_folders import Scripted, quiet_home
from tests.test_modules import load_module


class ModelUsageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(quiet_home(folder.name))

    def test_attempt_outcomes_and_metadata(self):
        class Backend(Scripted):
            model = "configured-model"

            def complete(self, system, prompt):
                if prompt == "fail":
                    raise ProviderError("private request data")
                return Completion("ok", self.name, model="effective-model", usage={"input_tokens": 8})

        app = App(self.home, provider=Backend([]))
        self.assertEqual(app._module_ask("example", "", "pass"), "ok")
        with self.assertRaises(ProviderError):
            app._module_ask("example", "", "fail")
        success, failure = list(model_events(app.assistant.model_log))
        self.assertEqual(success["source"], "module.example")
        self.assertEqual(success["requested_model"], "configured-model")
        self.assertEqual(success["model"], "effective-model")
        self.assertEqual(success["usage"], {"input_tokens": 8})
        self.assertIsNone(success["cost_usd"])
        self.assertEqual(failure["outcome"], "error")
        self.assertEqual(failure["error_type"], "ProviderError")
        self.assertNotIn("private request data", app.assistant.model_log.read_text(encoding="utf-8"))
        self.assertEqual(app.assistant.model_usage_today(), (2, 0.0, 2, 1))

    def test_legacy_zero_and_explicit_zero_in_reports(self):
        app = App(self.home, provider=Scripted([]))
        log = app.assistant.model_log
        log.parent.mkdir(exist_ok=True, parents=True)
        records = [
            {"provider": "claude_code", "cost_usd": 1.25},
            {"provider": "codex", "cost_usd": 0},
            {"provider": "echo", "cost_usd": 0, "cost_source": "local"},
            {"provider": "codex", "cost_usd": None},
        ]
        log.write_text("\n".join(json.dumps({"ts": time.time(), **r}) for r in records) + "\n{",
                       encoding="utf-8")
        self.assertEqual(app.assistant.model_usage_today(), (4, 1.25, 2, 0))
        self.assertIn("без оценки стоимости: 2", app.assistant.status())
        budget = load_module("budget")
        unknown = {}
        self.assertEqual(budget.spend_by_day(app.cfg.data_dir, unknown=unknown), {dt.date.today(): 1.25})
        self.assertEqual(unknown, {dt.date.today(): 2})
        if "value" in app.registry.manifests:
            from apogeus.modsystem.api import ModuleAPI
            api = ModuleAPI(app.registry.manifests["value"], app.registry)
            value = load_module("value").money(api.spending_since, time.time())
            self.assertEqual((value["total"], value["unknown_model_cost"]), (1.25, 2))

    def test_usage_ledger_preserves_spend_after_log_cleanup(self):
        from apogeus.llm.modelusage import UsageLedger, spend_breakdown

        now = time.time()
        root = self.home / "data"
        (root / "logs").mkdir(parents=True, exist_ok=True)
        (root / "state").mkdir(parents=True, exist_ok=True)
        (root / "logs" / "model.jsonl").write_text(
            json.dumps({"ts": now, "provider": "claude_code", "cost_usd": 0.5}) + "\n", encoding="utf-8")
        (root / "state" / "agent_runs.json").write_text(
            json.dumps([{"ts": now, "cost_usd": 0.25}]), encoding="utf-8")
        (root / "state" / "proposals.json").write_text(
            json.dumps([{"ready_ts": now, "cost_usd": 0.75}]), encoding="utf-8")

        b = spend_breakdown(root, now - 3600, extra=[{"ts": now, "cost_usd": 0.1}])
        self.assertAlmostEqual(b["total"], 1.6)
        self.assertAlmostEqual(b["extra"], 0.1)

        ledger = UsageLedger(root / "ledger.json")
        snap = ledger.merged(root, now=now)
        self.assertAlmostEqual(snap[dt.date.fromtimestamp(now)], 1.5)
        ledger.snapshot(snap)
        # After log cleanup, the snapshot preserves daily spend
        (root / "logs" / "model.jsonl").unlink()
        after = ledger.merged(root, now=now)
        self.assertAlmostEqual(after[dt.date.fromtimestamp(now)], 1.5)

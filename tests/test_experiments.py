"""Тесты модуля «Эксперименты»: песочница вне версий, запуск только после «да», таймаут, платные потолки,
отчёт одним сообщением (карточка + подпись), оформление в бэклог. Без сети и без модели."""
import json
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import load_module, quiet_home

OK_SCRIPT = ('import json, os\njson.dump({"headline": "Ускорение 31%", "facts": [["Решено", "21 из 24"]], "cost": 0.5,'
             ' "env": os.environ.get("EXP_MAX_USD")}, open("result.json", "w", encoding="utf-8"), ensure_ascii=False)\n')


def make_exp(root: Path, name: str, script: str, **spec):
    f = root / name
    f.mkdir(parents=True)
    (f / "main.py").write_text(script, encoding="utf-8")
    (f / "experiment.json").write_text(json.dumps({"title": "Проба", **spec}), encoding="utf-8")
    return f


class SpecTest(unittest.TestCase):
    def test_spec_validation(self):
        m = load_module("experiments")
        with tempfile.TemporaryDirectory() as t:
            f = make_exp(Path(t), "a", "pass", timeout_s=99999)
            self.assertEqual(m.load_spec(f)["timeout_s"], m.MAX_TIMEOUT_S)          # Timeout ceiling
            (f / "experiment.json").write_text(json.dumps({"entry": "../x.py"}), encoding="utf-8")
            with self.assertRaises(m.ExpError):                                       # Path outside folder is rejected
                m.load_spec(f)
            (f / "experiment.json").write_text(json.dumps({"paid": True}), encoding="utf-8")
            with self.assertRaises(m.ExpError):                                       # Paid experiment without budget is rejected
                m.load_spec(f)
            (f / "experiment.json").write_text(json.dumps({"paid": True, "max_usd": 999}), encoding="utf-8")
            with self.assertRaises(m.ExpError):
                m.load_spec(f)
            (f / "experiment.json").write_text(json.dumps({"paid": True, "max_usd": 2}), encoding="utf-8")
            self.assertEqual(m.load_spec(f)["max_usd"], 2.0)

    def test_env_has_no_secrets(self):
        import os
        m = load_module("experiments")
        os.environ["ANTHROPIC_API_KEY"] = "sk-secret"
        try:
            env = m.clean_env(1.5)
        finally:
            del os.environ["ANTHROPIC_API_KEY"]
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["EXP_MAX_USD"], "1.5")


class RunTest(unittest.TestCase):
    def test_run_ok_timeout_fail_stop(self):
        m = load_module("experiments")
        logs = []
        with tempfile.TemporaryDirectory() as t:
            f = make_exp(Path(t), "ok", OK_SCRIPT, paid=True, max_usd=3)
            rec = m.run_experiment(f, m.load_spec(f), threading.Event(), logs.append)
            self.assertEqual((rec["status"], rec["headline"], rec["cost"]), ("ok", "Ускорение 31%", 0.5))
            self.assertEqual(rec["facts"], [("Решено", "21 из 24")])
            self.assertEqual(json.loads((f / "result.json").read_text(encoding="utf-8"))["env"], "3")  # Budget cap propagated
            g = make_exp(Path(t), "slow", "import time\ntime.sleep(60)\n", timeout_s=5)
            t0 = time.time()
            self.assertEqual(m.run_experiment(g, m.load_spec(g), threading.Event(), logs.append)["status"], "timeout")
            self.assertLess(time.time() - t0, 20)
            h = make_exp(Path(t), "bad", "raise SystemExit(3)\n")
            rec = m.run_experiment(h, m.load_spec(h), threading.Event(), logs.append)
            self.assertEqual((rec["status"], rec["code"]), ("fail", 3))
            self.assertTrue(any("код 3" in x for x in logs))                          # Log records the failure
            s = make_exp(Path(t), "stp", "import time\ntime.sleep(60)\n")
            ev = threading.Event()
            threading.Timer(1, ev.set).start()
            self.assertEqual(m.run_experiment(s, m.load_spec(s), ev, logs.append)["status"], "stopped")

    def test_stale_result_removed_and_txt_fallback(self):
        m = load_module("experiments")
        with tempfile.TemporaryDirectory() as t:
            f = make_exp(Path(t), "x", 'open("result.txt", "w", encoding="utf-8").write("Итог\\nВремя: 5 с\\n")\n')
            (f / "result.json").write_text('{"headline": "старый"}', encoding="utf-8")
            rec = m.run_experiment(f, m.load_spec(f), threading.Event(), lambda s: None)
            self.assertEqual((rec["headline"], rec["facts"]), ("Итог", [("Время", "5 с")]))


class ReportTest(unittest.TestCase):
    REC = {"status": "ok", "seconds": 754, "paid": True, "max_usd": 3.0, "cost": 1.84, "headline": "Ускорение",
           "facts": [("Решено", "21 из 24")], "code": 0, "ts": 0}

    def test_card_parses_all_statuses_and_hides_tech(self):
        m = load_module("experiments")
        for st in ("ok", "fail", "timeout", "stopped"):
            svg = m.report_card("Проба", {**self.REC, "status": st, "headline": ""})
            ET.fromstring(svg)
            self.assertNotIn(".py", svg)
            self.assertNotIn("json", svg)

    def test_caption_short(self):
        m = load_module("experiments")
        c = m.report_caption("Проба", self.REC)
        self.assertIn("12 мин 34 с", c)
        self.assertIn("$1,84", c)
        self.assertLessEqual(len(c), 500)
        over = m.report_caption("Проба", {**self.REC, "cost": 4.0})
        self.assertIn("превышен", over)
        free = m.report_caption("Проба", {**self.REC, "paid": False, "max_usd": 0.0, "cost": 0.0})
        self.assertNotIn("потрачено", free)


class AppTest(unittest.TestCase):
    def test_module_settings_apply_to_pending_runs(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider())
            root = Path(t) / "data/modules/experiments"
            folder = make_exp(root / "sandbox", "paid1", OK_SCRIPT, paid=True, max_usd=2)
            cfg = app.registry.providers["config:experiments"]()
            cfg.update(timeout_s=30, max_timeout_s=40, max_usd=1)
            (root / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            run = app.registry.run_command
            self.assertIn("не больше 1", run("exp", "run paid1"))
            cfg["max_usd"] = 2
            (root / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            self.assertIn("Нужно подтверждение", run("exp", "run paid1"))
            pid, = app.permissions.pending
            cfg["allow_paid"] = False
            (root / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            self.assertIn("платные запуски отключены", app.permissions.confirm(pid).text)
            self.assertFalse((folder / "result.json").exists())

    def test_everything_needs_confirmation_and_report_is_one_message(self):
        with tempfile.TemporaryDirectory() as t:
            home = quiet_home(t)
            app = App(home, provider=EchoProvider())
            self.assertEqual(app.registry.errors, [])
            run = app.registry.run_command
            root = Path(home) / "data" / "modules" / "experiments" / "sandbox"
            self.assertIn("Пока пусто", run("exp", ""))
            self.assertIn("Нужно подтверждение", run("exp", "new proba | Проба"))
            self.assertFalse(root.exists())                                           # Nothing created before confirmation
            make_exp(root, "paid1", OK_SCRIPT, paid=True, max_usd=2)
            earlier = set(app.registry.permissions.pending)
            out = run("exp", "run paid1")
            run_pid, = set(app.registry.permissions.pending) - earlier
            self.assertIn("Нужно подтверждение", out)
            self.assertIn("ПЛАТНЫЙ", out)
            self.assertIn("$2", out)
            self.assertFalse((root / "paid1" / "result.json").exists())               # Never ran
            self.assertIn("нет", run("exp", "run nothere"))
            self.assertIn("Нужно подтверждение", run("exp", "drop paid1"))
            self.assertTrue((root / "paid1").exists())
            self.assertIn("Ничего не идёт", run("exp", "stop"))
            self.assertIn("только удачно", run("exp", "promote paid1"))                # Not offered without a successful run
            # Summary delivered in one message: card + caption via outbox
            app.registry.permissions.confirm(run_pid)
            for _ in range(100):
                if not app.outbox.empty():
                    break
                time.sleep(0.2)
            reply = app.outbox.get_nowait()
            self.assertTrue(app.outbox.empty())
            self.assertEqual(len(reply.files), 1)                                     # Single card, not a batch
            self.assertIn("Проба: готово", reply.text)
            self.assertIn("Оформить в модуль", str(reply.cmd_buttons))
            self.assertIn("Положил в бэклог", run("exp", "promote paid1"))
            self.assertIn("Проба", str(run("exp", "paid1")))


if __name__ == "__main__":
    unittest.main()

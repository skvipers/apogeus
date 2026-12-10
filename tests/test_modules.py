"""Тесты встроенных модулей без сети."""
import datetime as dt
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App, RELEASE_DIR
from apogeus.modsystem import find_module_dir
from apogeus.llm.providers import EchoProvider


def quiet_home(path):
    """Тестовый дом: модуль «Проекты» не сканирует реальные диски."""
    d = Path(path) / "data" / "modules" / "projects"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text('{"roots": []}', encoding="utf-8")
    return path


def load_module(mid):
    spec = importlib.util.spec_from_file_location(f"t_{mid}", find_module_dir(RELEASE_DIR / "modules", mid) / "module.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class ContextTests(unittest.TestCase):
    def test_broken_context_provider_does_not_break_dialog(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)
            app.registry.contexts.append(("bad", lambda q: 1 / 0))
            self.assertEqual(app.assistant.handle("привет"), "ok")
            self.assertTrue(any("bad.context" in e for e in app.registry.errors))


class InitiativeTests(unittest.TestCase):
    m = load_module("initiative")
    NOW = dt.datetime(2026, 11, 4, 18, 0)

    def state(self):
        return self.m.fresh_state({}, "2026-11-04")

    def test_stale_proposal_only_after_a_day_and_only_ready(self):
        now = self.NOW.timestamp()
        ps = [{"id": 1, "title": "А", "status": "ready", "ready_ts": now - 25 * 3600, "build": "b1"},
              {"id": 2, "title": "Б", "status": "ready", "ready_ts": now - 3 * 3600},
              {"id": 3, "title": "В", "status": "building", "ready_ts": now - 50 * 3600}]
        got = self.m.trigger_stale_proposals(ps, now)
        self.assertEqual([k for k, _ in got], ["stale:1:b1"])
        self.assertIn("/ship 1", got[0][1])

    def test_stale_falls_back_to_started_plus_minutes(self):
        now = self.NOW.timestamp()
        p = {"id": 4, "title": "Г", "status": "ready", "started": now - 30 * 3600, "minutes": 10}
        self.assertEqual(len(self.m.trigger_stale_proposals([p], now)), 1)

    def test_limits_are_core_only_repeats_here(self):
        # Quiet hours and daily limit belong to core (Notifier); module only deduplicates
        st = self.state()
        cands = [("a", "A"), ("b", "B"), ("c", "C")]
        self.assertEqual(self.m.run_triggers(st, cands, self.NOW), ["A", "B", "C"])
        self.assertEqual(self.m.run_triggers(st, cands, self.NOW), [])

    def test_repeat_not_sooner_than_three_days(self):
        st = self.state()
        self.assertEqual(self.m.run_triggers(st, [("k", "T")], self.NOW), ["T"])
        nxt = self.m.fresh_state(st, "2026-11-05")
        self.assertEqual(nxt["sent"], 0)  # New day resets the limit while keeping seen keys
        self.assertEqual(self.m.run_triggers(nxt, [("k", "T")], self.NOW + dt.timedelta(days=1)), [])
        later = self.m.fresh_state(nxt, "2026-11-07")
        later["pending"] = []  # Queue drained
        self.assertEqual(self.m.run_triggers(later, [("k", "T")], self.NOW + dt.timedelta(days=3)), ["T"])

    def test_disk_trigger(self):
        got = self.m.trigger_disk([("C:\\", 10.0), ("D:\\", 500.0)])
        self.assertEqual([k for k, _ in got], ["disk:C"])

    def test_weather_window_tomorrow(self):
        import time as _t
        snap = {"ts": _t.time(), "windows": [("2026-11-05", 10, 21, 10.0)]}
        got = self.m.trigger_weather(snap, self.NOW)
        self.assertEqual(got[0][0], "ride:2026-11-05")
        self.assertIn("10–21", got[0][1])
        self.assertEqual(self.m.trigger_weather(snap, dt.datetime(2026, 11, 4, 12, 0)), [])  # Too early
        self.assertEqual(self.m.trigger_weather({**snap, "ts": _t.time() - 20 * 3600}, self.NOW), [])  # Stale
        empty = {"ts": _t.time(), "windows": []}
        self.assertEqual(self.m.trigger_weather(empty, self.NOW), [])
        self.assertEqual(self.m.trigger_weather(None, self.NOW), [])

    def test_module_loads_in_app(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider())
            self.assertEqual(app.registry.errors, [])
            self.assertIn("initiative", app.registry.manifests)


_HAS_SELFREVIEW = (Path(__file__).resolve().parents[1] / "modules" / "installed" / "selfreview" / "module.py").is_file()


@unittest.skipUnless(_HAS_SELFREVIEW, "private module selfreview is not present")
class SelfReviewTests(unittest.TestCase):
    m = load_module("selfreview") if _HAS_SELFREVIEW else None
    NOW = dt.datetime(2026, 11, 11, 12, 0).timestamp()
    RULES = ["не шути про хаос", "больше не шути про хаос и порядок", "отвечай короче"]

    def fails(self, name, n, kind="tool", err="OSError: нет доступа"):
        return [{"ts": round(self.NOW - 3600 * (i + 1)), "kind": kind, "name": name, "error": err} for i in range(n)]

    def test_two_feedback_rules_about_same_thing_cluster_unrelated_do_not(self):
        got = self.m.clusters(self.RULES)
        self.assertEqual(got, [[0, 1]])
        self.assertEqual(self.m.clusters(["отвечай короче", "называй меня на «ты»"]), [])

    def test_gaps_from_feedback_failures_log_and_repeated_requests(self):
        log = "\n".join(f"--- {dt.datetime.fromtimestamp(self.NOW - 600 * i):%Y-%m-%d %H:%M:%S} telegram\nboom"
                        for i in range(3))
        hist = [{"ts": round(self.NOW - 86400 * i), "role": "owner", "text": t}
                for i, t in enumerate(["покажи расход бензина за месяц", "сколько бензина ушло за месяц?",
                                       "расход бензина за этот месяц покажи"])]
        hist.append({"ts": round(self.NOW), "role": "assistant", "text": "расход бензина расход бензина месяц"})
        gaps = self.m.find_gaps(self.RULES, hist, self.fails("ls", 2), log, self.NOW)
        keys = {g["key"].split(":")[0] for g in gaps}
        self.assertEqual(keys, {"fb", "fail", "log", "ask"})
        fb = next(g for g in gaps if g["key"].startswith("fb:"))
        self.assertIn("хаос", fb["title"])
        self.assertEqual(gaps, sorted(gaps, key=lambda g: -g["score"]))

    def test_single_failure_and_old_failures_are_not_a_gap_but_a_note(self):
        one = self.fails("ls", 1)
        self.assertEqual(self.m.find_gaps([], [], one, "", self.NOW), [])
        old = [{**f, "ts": f["ts"] - 30 * 86400} for f in self.fails("ls", 3)]
        self.assertEqual(self.m.find_gaps([], [], old, "", self.NOW), [])
        st = {}
        added = self.m.scan_events(st, [], one, self.NOW)
        self.assertEqual(len(added), 1)
        self.assertIn("ls", added[0])
        self.assertIn("OSError", added[0])
        self.assertNotIn("нет доступа", added[0])  # Raw error body does not leak into user text

    def test_events_are_idempotent_and_catch_feedback_pairs(self):
        st = {}
        self.assertEqual(len(self.m.scan_events(st, self.RULES, [], self.NOW)), 1)
        self.assertEqual(self.m.scan_events(st, self.RULES, [], self.NOW), [])
        self.assertEqual(len(st["notes"]), 1)

    def test_at_most_three_and_no_repeat_of_proposed_or_open(self):
        cands = [{"key": f"k{i}", "title": f"T{i}", "text": "x", "score": 10 - i} for i in range(6)]
        self.assertEqual([c["key"] for c in self.m.pick(cands, set(), set())], ["k0", "k1", "k2"])
        self.assertEqual([c["key"] for c in self.m.pick(cands, {"k0"}, {"t1"})], ["k2", "k3", "k4"])

    def test_review_proposes_once_one_digest_and_clears_notes(self):
        made = []

        def propose(title, text):
            made.append(title)
            return {"id": len(made), "title": title}

        st = {}
        src = {"rules": self.RULES, "history": [], "failures": self.fails("ls", 3), "errors_log": "",
               "open_titles": set()}
        self.m.scan_events(st, src["rules"], src["failures"], self.NOW)
        digest = self.m.run_review(st, src, propose, self.NOW)
        self.assertEqual(len(made), 2)
        self.assertIn("№1", digest)
        self.assertIn("Заметки за неделю", digest)
        self.assertIn("ничего не запускал", digest)
        self.assertEqual(st["notes"], [])
        self.assertEqual(st["last_run"], round(self.NOW))
        again = self.m.run_review(st, src, propose, self.NOW + 7 * 86400)
        self.assertEqual(len(made), 2)  # Do not re-propose the same gaps twice
        self.assertIn("не нашёл", again)

    def test_secrets_not_quoted_in_examples(self):
        self.assertNotIn("sk-ant-api03-abcdefghijklmnopqrstuvwxyz", self.m.clip("ключ sk-ant-api03-abcdefghijklmnopqrstuvwxyz тут"))

    def test_integration_failure_journal_propose_and_command(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)
            self.assertEqual(app.registry.errors, [])
            self.assertIn("selfreview", app.registry.manifests)
            api_tool = lambda args: 1 / 0
            from apogeus.modsystem import Tool
            app.registry.tools["boom"] = Tool("boom", "x", api_tool, "selfreview")
            app.registry.run_tool("boom", "")
            rec = json.loads(app.registry.failures_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual((rec["kind"], rec["name"]), ("tool", "boom"))
            self.assertIn("ZeroDivisionError", rec["error"])
            p = app.registry.propose("Тест", "текст", "selfreview")
            self.assertEqual((p["status"], p["source"]), ("new", "selfreview"))
            self.assertEqual(app.registry.run_command("selfreview", "now"),
                             "Недельный самоанализ: новых повторяющихся пробелов не нашёл.\n\n"
                             "Заметки за неделю:\n– Упал инструмент boom (ZeroDivisionError).")
            self.assertIn("Последний разбор", app.registry.run_command("selfreview", ""))


if __name__ == "__main__":
    unittest.main()

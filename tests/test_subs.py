"""Подписки на события и сторож напоминаний (№58). Без сети и модели."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import load_module, quiet_home

TZ = dt.timezone(dt.timedelta(hours=3))
NOW = dt.datetime(2026, 11, 11, 18, 10, tzinfo=TZ)


class SubsTest(unittest.TestCase):
    def setUp(self):
        self.m = load_module("subs")

    def test_select_filters_kind_word_and_repeats(self):
        st = {"on": {"folder_changed": "work", "agent_done": ""}, "seen": []}
        batch = [("folder_changed", "В папке «work» изменились файлы", "k1", "folders"),
                 ("folder_changed", "В папке «music» изменились файлы", "k2", "folders"),  # Filter word does not match
                 ("ride_window", "Окно", "r", "briefing"),                                 # No subscription
                 ("agent_done", "Агент закончил", "a1", "core"),
                 ("agent_done", "Агент закончил", "a1", "core")]                           # Duplicate
        got = self.m.select(batch, st)
        self.assertEqual([k for k, _ in got], ["folder_changed", "agent_done"])
        self.assertEqual(self.m.select(batch, st), [])  # Deduplicate across batches too

    def test_render_caps_lines(self):
        items = [("agent_done", f"Агент {i}") for i in range(8)]
        text = self.m.render(items)
        self.assertEqual(len(text.splitlines()), self.m.LINES_MAX + 1)
        self.assertTrue(text.endswith("…и ещё 3"))
        self.assertIsNone(self.m.render([]))

    def test_broken_state_is_quarantined(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "subs.json"
            p.write_text("{oops", encoding="utf-8")
            self.assertEqual(self.m.load_state(p), {"on": {}, "seen": []})
            self.assertTrue((Path(tmp) / "subs.json.bad").exists())
            self.assertTrue((Path(tmp) / "load_errors.log").exists())

    def test_end_to_end_without_buttons_and_off_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = App(Path(quiet_home(tmp)), provider=EchoProvider("ok"), send=lambda t: None)
            a.registry.clock = lambda: dt.datetime(2026, 11, 26, 14, 0)
            notes = []
            a.registry.notify = lambda text, urgent=False: notes.append(text)
            a.registry.emit("agent_done", "Агент закончил: x", "a1")
            a.registry.dispatch_events()
            self.assertEqual(notes, [])  # No subscriptions -> silence
            self.assertIn("Нет такого вида", a.registry.commands["subs"].handler("on nonsense"))
            a.registry.commands["subs"].handler("on agent_done")
            self.assertEqual(a.registry.providers["events_wanted"](), ["agent_done"])
            a.registry.emit("agent_done", "Агент закончил: y", "a2")
            a.registry.dispatch_events()
            self.assertEqual(len(notes), 1)
            self.assertIn("Агент закончил: y", notes[0])
            a.registry.commands["subs"].handler("off agent_done")
            a.registry.emit("agent_done", "Агент закончил: z", "a3")
            a.registry.dispatch_events()
            self.assertEqual(len(notes), 1)

    def test_subs_config_quiet_hours_and_register_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = App(Path(quiet_home(tmp)), provider=EchoProvider("ok"), send=lambda t: None)
            notes = []
            a.registry.notify = lambda text, urgent=False: notes.append(text)
            a.registry.clock = lambda: dt.datetime(2026, 11, 26, 3, 0)
            self.assertTrue(a.registry.call_service("subs.register_kind", "deploy_done", "завершена выкатка"))
            self.assertIn("Включил deploy_done", a.registry.commands["subs"].handler("on deploy_done"))
            # Inherits system quiet_hours (01:00-10:00) by default -> silent at 03:00
            self.assertIn("(системные)", a.registry.commands["subs"].handler("config"))
            a.registry.emit("deploy_done", "v1.0 в prod", "d1")
            a.registry.dispatch_events()
            self.assertEqual(notes, [])
            # Local quiet_hours='off' overrides system quiet hours
            self.assertIn("выключены", a.registry.commands["subs"].handler("set quiet_hours off"))
            a.registry.emit("deploy_done", "v1.0.1 в prod", "d1b")
            a.registry.dispatch_events()
            self.assertEqual(len(notes), 1)
            # Revert to system setting and verify daytime window
            self.assertIn("системные", a.registry.commands["subs"].handler("set quiet_hours system"))
            a.registry.clock = lambda: dt.datetime(2026, 11, 26, 12, 0)
            a.registry.emit("deploy_done", "v1.1 в prod", "d2")
            a.registry.dispatch_events()
            self.assertEqual(len(notes), 2)
            self.assertIn("v1.1", notes[1])

    def test_handler_failure_does_not_break_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = App(Path(quiet_home(tmp)), provider=EchoProvider("ok"), send=lambda t: None)
            got = []
            a.registry.event_handlers.insert(0, ("bad", lambda b: 1 / 0))
            a.registry.event_handlers.append(("good", got.extend))
            a.registry.emit("x", "t")
            a.registry.dispatch_events()
            self.assertEqual(len(got), 1)
            self.assertTrue(a.registry.failures_path.exists())

    def test_queue_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = App(Path(quiet_home(tmp)), provider=EchoProvider("ok"), send=lambda t: None)
            for i in range(250):
                a.registry.emit("x", str(i))
            self.assertEqual(len(a.registry.events), a.registry.EVENTS_MAX)
            self.assertEqual(a.registry.events[-1][1], "249")

    def test_agent_result_emits_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = App(Path(quiet_home(tmp)), provider=EchoProvider("ok"), send=lambda t: None)
            a._agent_result("Готово: отчёт\nподробности", [])
            kinds = [(k, t) for k, t, _key, _s in a.registry.events]
            self.assertEqual(kinds, [("agent_done", "Агент закончил: Готово: отчёт")])


class SourcesTest(unittest.TestCase):
    def test_window_events(self):
        m = load_module("leisure")
        today = dt.date(2026, 11, 11)
        windows = [("2026-11-11", 9, 11, 5.0),    # Today, already ended by 10:00
                   ("2026-11-11", 14, 16, 7.6),
                   ("2026-11-12", 13, 15, 8.0),
                   ("2026-11-14", 12, 14, 9.0)]   # Too far ahead
        ev = m.window_events(windows, today, 10)
        self.assertEqual([k for k, _ in ev], ["2026-11-11:14-16", "2026-11-12:13-15"])
        self.assertIn("сегодня 14–16", ev[0][1])
        self.assertIn("завтра 13–15", ev[1][1])

    @unittest.skipUnless(
        (Path(__file__).resolve().parents[1] / "modules" / "installed" / "folders" / "module.py").is_file(),
        "private module folders is not present",
    )
    def test_folder_signature_changes_with_files_only(self):
        m = load_module("folders")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").mkdir()
            (root / "a" / "f.txt").write_text("1", encoding="utf-8")
            b = m.FsBackend(str(root), m.DENY)
            s1 = m.folder_signature(b)
            self.assertEqual(s1, m.folder_signature(b))
            (root / "a" / "g.txt").write_text("2", encoding="utf-8")
            s2 = m.folder_signature(b)
            self.assertNotEqual(s1, s2)
            (root / ".env").write_text("SECRET=1", encoding="utf-8")  # Secret file is excluded from the fingerprint
            self.assertEqual(s2, m.folder_signature(b))


class GuardTest(unittest.TestCase):
    def setUp(self):
        self.m = load_module("reminders")

    def blank(self):
        return {"pending": {}, "alerted": [], "sent": []}

    def test_unconfirmed_send_reported_once(self):
        w = self.blank()
        w["pending"]["7:x"] = {"id": 7, "title": "Трекер", "due": "18:00", "at": "2026-11-11T18:00:05+03:00"}
        out = self.m.guard_check(w, {"items": []}, NOW, 30)
        self.assertEqual(len(out), 1)
        self.assertIn("№7", out[0])
        self.assertIn("18:00", out[0])
        self.assertEqual(self.m.guard_check(w, {"items": []}, NOW, 30), [])

    def test_fresh_pending_is_not_a_miss(self):
        w = self.blank()
        w["pending"]["7:x"] = {"id": 7, "title": "Трекер", "due": "18:00", "at": "2026-11-11T18:08:00+03:00"}
        self.assertEqual(self.m.guard_check(w, {"items": []}, NOW, 30), [])
        self.assertIn("7:x", w["pending"])

    def test_stalled_pass_reports_overdue_once(self):
        st = {"items": [{"id": 3, "date": "2026-11-11", "time": "18:00", "title": "Зарядка", "repeat": None},
                        {"id": 4, "date": "2026-11-11", "time": "18:08", "title": "Свежее", "repeat": None},
                        {"id": 5, "date": "2026-11-11", "time": "17:00", "title": "Сделано", "repeat": None, "done": "2026-11-11"}]}
        w = self.blank()
        self.assertEqual(self.m.guard_check(w, st, NOW, 60), [])  # Last pass was a minute ago — watchdog stays silent
        out = self.m.guard_check(w, st, NOW, 900)
        self.assertEqual(len(out), 1)
        self.assertIn("№3", out[0])
        self.assertNotIn("№4", out[0])   # Within grace period
        self.assertNotIn("№5", out[0])   # Already closed
        self.assertEqual(self.m.guard_check(w, st, NOW, 900), [])

    def test_why_due(self):
        self.assertEqual(self.m.why_due("fire #1 срок 2026-11-11T18:00 сейчас x", NOW), "18:00")
        self.assertEqual(self.m.why_due("snooze #1 отложенное", NOW), "18:10")

    def run_job(self, a, name):
        [j for j in a.registry.jobs if j.module_id == "reminders" and j.name == name][0].fn()

    def home_item(self, a, hhmm="00:00"):
        p = a.cfg.data_dir / "modules" / "reminders" / "reminders.json"
        st = self.m.load_state(p)
        today = dt.datetime.now(self.m.owner_tz()).date().isoformat()
        st["items"].append({"id": 1, "date": today, "time": hhmm, "title": "Зарядка", "repeat": None})
        st["next"] = 2
        self.m.save_state(p, st)

    def test_job_confirms_send_and_leaves_no_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = App(Path(quiet_home(tmp)), provider=EchoProvider("ok"), send=lambda t: None)
            sent, notes = [], []
            a.registry.report = lambda text, name, svg, buttons: sent.append(text)
            a.registry.notify = lambda text, urgent=False: notes.append(text)
            self.home_item(a)
            self.run_job(a, "due")
            self.assertEqual(len(sent), 1)
            w = json.loads((a.cfg.data_dir / "modules" / "reminders" / "watch.json").read_text(encoding="utf-8"))
            self.assertEqual(w["pending"], {})
            self.assertEqual(len(w["sent"]), 1)
            self.run_job(a, "guard")
            self.assertEqual([n for n in notes if "Напоминание №" in n], [])

    def test_failed_send_stays_pending_and_guard_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = App(Path(quiet_home(tmp)), provider=EchoProvider("ok"), send=lambda t: None)
            notes = []

            def boom(*_a):
                raise RuntimeError("очередь недоступна")
            a.registry.report = boom
            a.registry.notify = lambda text, urgent=False: notes.append(text)
            self.home_item(a)
            self.run_job(a, "due")  # Does not raise
            p = a.cfg.data_dir / "modules" / "reminders" / "watch.json"
            w = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(len(w["pending"]), 1)
            for v in w["pending"].values():  # Time elapsed
                v["at"] = (dt.datetime.now(self.m.owner_tz()) - dt.timedelta(minutes=10)).isoformat(timespec="seconds")
            p.write_text(json.dumps(w), encoding="utf-8")
            self.run_job(a, "guard")
            self.assertEqual(len([n for n in notes if "отправка не подтверждена" in n]), 1)
            self.run_job(a, "guard")
            self.assertEqual(len([n for n in notes if "отправка не подтверждена" in n]), 1)

    def test_guard_runs_in_pause(self):
        from apogeus.runtime.pause import ALLOWED_JOBS
        self.assertIn("reminders", ALLOWED_JOBS)  # Watchdog belongs to the same module


if __name__ == "__main__":
    unittest.main()

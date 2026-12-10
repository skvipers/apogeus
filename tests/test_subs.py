"""Подписки на события и сторож напоминаний (№58). Без сети и модели."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import load_module, quiet_home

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



if __name__ == "__main__":
    unittest.main()

"""Historical owner requests and evaluator-only functional checks."""

PREVIEW = {
    "id": "reply_preview",
    "base": "704dff10560811ba178b50e8721b42253e8ef2fb",
    "fixed": "f75a95d6cbe60d00938d26ab4a568e13b738c2d3",
    "target": "bridge/store.py",
    "task": ("Let Store.message accept an optional reply_preview object. When supplied and nonempty, "
             "deliver its complete structured data with the new message, including to history and event "
             "consumers. For absent or empty previews keep the previous message shape and reply_to behavior."),
    "checks": r'''
import json, tempfile, unittest
from pathlib import Path
from bridge.store import Store, get
class Preview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(str(Path(tmp.name) / "channel.db"))
        self.preview = {"role": "owner", "text": "Расчёт 🌒", "attachment": {"name": "a.csv"}}
    def message(self, db, **kw):
        return self.store.message(db, "assistant", "готово", "app", parent="prior", **kw)
    def test_return_and_page(self):
        with self.store.tx() as db:
            m = self.message(db, reply_preview=self.preview)
            self.assertEqual((m["reply_to"], m["reply_preview"]), ("prior", self.preview))
        with self.store.tx() as db:
            self.assertEqual(self.store.page(db, 1000)["messages"][0]["reply_preview"], self.preview)
    def test_creation_event(self):
        with self.store.tx() as db:
            self.message(db, reply_preview=self.preview)
            ev = json.loads(db.execute("SELECT v FROM events").fetchone()[0])
            self.assertEqual((ev["type"], ev["data"]["reply_preview"]), ("message.created", self.preview))
    def test_empty_values(self):
        with self.store.tx() as db:
            for value in (None, {}):
                self.assertNotIn("reply_preview", self.message(db, reply_preview=value))
    def test_legacy_message(self):
        with self.store.tx() as db:
            m = self.message(db)
            self.assertNotIn("reply_preview", m)
            self.assertEqual((get(db, "messages", m["id"])["reply_to"], m["status"]), ("prior", "complete"))
unittest.main()
''',
}

THEME = {
    "id": "theme_exchange",
    "base": PREVIEW["fixed"],
    "fixed": "0b349b2812f9cc9b243a46c27297689b123def6e",
    "target": "modules/system/appearance/module.py",
    "task": ("Support sharing built-in and saved themes via /theme export NAME as a UTF-8 theme.json "
             "attachment. Support /theme import JSON using the existing preview rules for validation and "
             "name collisions. Import should save without activating; unknown exports and invalid imports "
             "give a readable message. Preserve the existing use and reset commands."),
    "checks": r'''
import copy, json, runpy, unittest
from unittest.mock import Mock
class Theme(unittest.TestCase):
    def setUp(self):
        api = Mock()
        self.state = {"active": "", "themes": {}}
        storage = api.store.return_value
        storage.load.side_effect = lambda: copy.deepcopy(self.state)
        storage.save.side_effect = lambda state: self.state.update(state)
        api.command.side_effect = lambda *a: lambda fn: setattr(self, "command", fn) or fn
        api.directive.side_effect = lambda *a: lambda fn: fn
        api.file.side_effect = lambda title, name, data: (name, data)
        api.buttons.side_effect = lambda text, buttons: text
        self.module = runpy.run_path("modules/system/appearance/module.py")
        self.module["setup"](api)
        self.sample = {"name":"Озеро", "dark":{"seed":"#2255bb"}, "light":{"seed":"#bbccff"}, "radius":0}
    def test_builtin_export(self):
        result = self.command("export Бумага")
        self.assertIsInstance(result, tuple)
        name, data = result
        self.assertEqual(name, "theme.json")
        self.assertEqual(json.loads(data.decode("utf8")), dict(self.module["BUILTIN_THEMES"]["Бумага"], name="Бумага"))
    def test_roundtrip_collision_and_active(self):
        self.command("use Хвоя")
        for expected in ("Озеро", "Озеро 2"):
            self.command("import " + json.dumps(self.sample, ensure_ascii=False))
            self.assertEqual(self.state["themes"][expected], dict(self.sample, name=expected))
            self.assertEqual(json.loads(self.command("export " + expected)[1].decode("utf8")), dict(self.sample, name=expected))
            self.assertEqual(self.state["active"], "Хвоя")
    def test_invalid_inputs(self):
        for arg in ("import {", 'import {"name":"partial"}', "export Яблоня"):
            self.assertIsInstance(self.command(arg), str)
        self.assertEqual(self.state, {"themes":{}, "active":""})
    def test_use_reset(self):
        self.command("use Хвоя")
        self.assertEqual(self.state["active"], "Хвоя")
        self.command("reset")
        self.assertEqual(self.state["active"], "")
unittest.main()
''',
}

BRIEFING = {
    "id": "briefing_heading",
    "base": PREVIEW["fixed"],
    "fixed": "56222edd787d0d42f5355dfed271b1917194d45f",
    "target": "modules/system/calendar/module.py",
    "task": ("Change the morning briefing heading to a two-line Russian edition masthead: keep the bold "
             "title on its own line, then show day of month without zero-padding, Russian month in the "
             "genitive, a middle dot and Выпуск with a three-digit issue number. Keep the existing "
             "issue counting and the body of the briefing. It should work regardless of system locale."),
    "checks": r'''
import datetime as dt, json, tempfile, unittest
from pathlib import Path
from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import quiet_home
class Heading(unittest.TestCase):
    def preview(self, date, data):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(quiet_home(tmp.name))
        folder = home / "data/modules/calendar"
        folder.mkdir(parents=True, exist_ok=True)
        (folder/"briefing_schedule.json").write_text(json.dumps(data), encoding="utf-8")
        app = App(home, provider=EchoProvider("ok"), send=lambda _: None)
        app.registry.clock = lambda: date
        app.registry.services["leisure.ride_briefing"] = ("leisure", lambda _: ("Ветер с моря", []))
        return app.assistant.handle("/briefing")
    def test_month_inflections(self):
        names = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
        for month, name in enumerate(names, 1):
            with self.subTest(month=month):
                text = self.preview(dt.datetime(2027, month, 5, 8), {})
                self.assertEqual(text.splitlines()[:2], ["**Утренняя сводка**", f"5 {name} · Выпуск 001"])
    def test_issue_on_same_and_following_day(self):
        state = {"issue":38, "issue_date":"2027-10-19"}
        for day, issue in ((19, "038"), (20, "039")):
            text = self.preview(dt.datetime(2027, 10, day, 9), state)
            self.assertEqual(text.splitlines()[1], f"{day} октября · Выпуск {issue}")
    def test_briefing_body(self):
        text = self.preview(dt.datetime(2027, 5, 15, 8), {})
        self.assertIn("Доброе утро.", text)
        self.assertIn("Ветер с моря", text)
unittest.main()
''',
}

CASES = [PREVIEW, THEME, BRIEFING]

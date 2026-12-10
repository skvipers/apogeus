import datetime as dt
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.channels.delivery import decode_report, encode_report
from test_folders import Scripted, quiet_home


class AtmosphereTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = quiet_home(Path(tmp.name))
        self.config = home / "data/modules/atmosphere/config.json"
        self.app = App(home, provider=Scripted(["Готово.\n@snow\n@postcard С праздником!\n@musicplayer зима",
                                               "Зима.\n@snow", "Зима.\n@snow"]))

    def test_requests_and_context(self):
        handle = self.app.assistant.handle_full
        self.app.registry.call_service("music.sources", "device", [
            {"id": "winter", "title": "Зима", "album": ""}])
        cards = handle("создай новогоднее настроение").cards
        self.assertEqual({c["type"] for c in cards}, {"atmosphere_snow", "greeting_postcard", "music_player"})
        self.assertEqual(handle("поставь новогоднюю песню").cards, [])
        self.config.write_text('{"allow_context":true}')
        self.assertEqual(handle("поставь новогоднюю песню").cards[0]["source"], "context")
        self.assertEqual(handle("/atmosphere snow").cards[0]["source"], "request")
        self.assertIsNone(handle("/atmosphere snow").cards[0]["duration"])
        for token, expected in [("300", 300), ("track", "track")]:
            reply = self.app.assistant._finish("@snow " + token, owner_request="Включи снег")
            self.assertEqual(reply.cards[0]["duration"], expected)

    def test_postcard_themes(self):
        for prefix, theme in [("", "neutral"), ("[neutral] ", "neutral"),
                              ("[birthday] ", "birthday"), ("[new_year] ", "new_year")]:
            with self.subTest(theme=theme, prefix=prefix):
                reply = self.app.assistant._finish("@postcard " + prefix + "Привет!", owner_request="Сделай открытку")
                self.assertEqual(reply.cards, [{"type": "greeting_postcard", "text": "Привет!", "theme": theme}])

    def test_calendar_occurrence_once(self):
        reg = self.app.registry
        reg.clock = lambda: dt.datetime(2026, 12, 31, 16, 0)
        handle = self.app.assistant.handle_full
        event = reg.call_service("calendar.add", "personal", "Праздник", "2026-12-31T16:00")
        handle(f"/atmosphere calendar {event['id']}")
        tick = next(j.fn for j in reg.jobs if j.name == "calendar_snow")
        tick()
        report = self.app.outbox.get_nowait()
        self.assertEqual(decode_report(encode_report(report)).cards[0]["source"], "calendar")
        tick()
        self.assertTrue(self.app.outbox.empty())

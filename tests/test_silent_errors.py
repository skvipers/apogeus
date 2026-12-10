"""Проглоченные ошибки оставляют след: telegram (кнопки, typing, ответы), хранилища состояния, поставщики."""
import json
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.gateway import GatewayError
from apogeus.llm.providers import EchoProvider
from apogeus.channels.telegram import QUIET_GAP_S, Telegram
from tests.test_improve import quiet_home

TOKEN = "123456:SECRET-token_abc"


class FailGateway:
    """Telegram отвечает ошибкой на всё, кроме getUpdates."""

    def __init__(self, error):
        self.error, self.calls = error, []

    def has_secret(self, name):
        return True

    def request(self, caller, method, url, json_body=None, **kw):
        self.calls.append(url.rsplit("/", 1)[-1])
        if isinstance(self.error, Exception):
            raise self.error
        return self.error, json.dumps({"ok": False, "description": "Bad Request: query is too old"}).encode()


class TelegramQuietTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)
        self.logs = []

    def tearDown(self):
        self.t.cleanup()

    def tg(self, error):
        tg = Telegram(FailGateway(error), 111, self.dir)
        tg.on_quiet = lambda where, why: self.logs.append((where, why))
        self.now = 1000.0
        tg._clock = lambda: self.now
        return tg

    def test_expected_400_counted_not_logged(self):
        tg = self.tg(400)
        tg.answer_callback("cb1")
        tg.clear_buttons(5)
        self.assertEqual(self.logs, [])
        self.assertEqual(tg.quiet_counts, {"answer_callback": 1, "clear_buttons": 1})

    def test_network_error_in_answer_callback_logged_with_context(self):
        tg = self.tg(GatewayError("channel.telegram: URLError при обращении к api.telegram.org"))
        tg.answer_callback("cb1")
        self.assertEqual(len(self.logs), 1)
        where, why = self.logs[0]
        self.assertEqual(where, "answer_callback")
        self.assertIn("GatewayError", why)
        self.assertIn("URLError", why)

    def test_clear_buttons_and_typing_server_error_logged(self):
        tg = self.tg(500)
        tg.clear_buttons(5)
        tg.typing()
        self.assertEqual([w for w, _ in self.logs], ["clear_buttons", "typing"])

    def test_repeats_throttled_then_reported_with_count(self):
        tg = self.tg(GatewayError("сеть"))
        for _ in range(4):
            tg.typing()
        self.assertEqual(len(self.logs), 1)
        self.assertEqual(tg.quiet_counts["typing"], 4)
        self.now += QUIET_GAP_S + 1
        tg.typing()
        self.assertEqual(len(self.logs), 2)
        self.assertIn("ещё 3", self.logs[1][1])

    def test_token_never_reaches_log(self):
        tg = self.tg(GatewayError(f"HTTP 502 https://api.telegram.org/bot{TOKEN}/sendChatAction"))
        tg.typing()
        self.assertEqual(len(self.logs), 1)
        self.assertNotIn("SECRET", self.logs[0][1])
        self.assertNotIn(TOKEN, self.logs[0][1])

    def test_reply_failure_to_unsupported_message_logged(self):
        tg = self.tg(GatewayError("сеть"))
        texts = []
        tg._ack_unsupported({"sticker": {}, "chat": {"id": 111}}, texts)
        self.assertEqual([w for w, _ in self.logs], ["unsupported_reply"])

    def test_sent_index_corrupt_logged_missing_silent(self):
        tg = self.tg(200)
        self.assertEqual(tg.sent_text(1), "")           # Missing index is normal
        self.assertEqual(self.logs, [])
        tg.sent_path.write_text("{битый", encoding="utf-8")
        self.assertEqual(tg.sent_text(1), "")
        self.assertEqual([w for w, _ in self.logs], ["sent_text"])


class StateLoadersLogTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.app = App(quiet_home(self._t.name), provider=EchoProvider("ok"), send=lambda x: None)
        self.state = self.app.cfg.data_dir / "state"
        self.state.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._t.cleanup()

    def errors(self) -> str:
        p = self.app.error_log
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def test_drafts_missing_file_is_silent(self):
        self.assertEqual(self.app.assistant._pdf_drafts()["items"], {})
        self.assertNotIn("drafts_state", self.errors())

    def test_drafts_corrupt_file_logged_and_behaviour_same(self):
        (self.state / "pdf_drafts.json").write_text("{не json", encoding="utf-8")
        self.assertEqual(self.app.assistant._pdf_drafts()["items"], {})
        self.assertIn("drafts_state", self.errors())
        self.assertIn("pdf_drafts.json", self.errors())

    def test_guests_and_contacts_corrupt_state_logged(self):
        (self.state / "guests.json").write_text("[", encoding="utf-8")
        (self.state / "contacts.json").write_text("[", encoding="utf-8")
        self.assertEqual(self.app.guests._load()["guests"], {})
        self.assertEqual(self.app.contacts._load()["people"], {})
        log = self.errors()
        self.assertIn("guests_state", log)
        self.assertIn("contacts_state", log)

    def test_guest_history_corrupt_logged(self):
        d = self.app.guests.dir / "7"
        d.mkdir(parents=True)
        (d / "history.jsonl").write_text("не json\n", encoding="utf-8")
        self.assertEqual(self.app.guests._history("7"), [])
        self.assertIn("guest_history", self.errors())
        self.assertEqual(self.app.guests._history("8"), [])  # Missing file produces no log entry
        self.assertNotIn("\n8:", self.errors())  # Match start of line: plain '8:' matched timestamps like 22:08:50 in the header

    def test_agent_runs_corrupt_logged(self):
        self.app.agents.runs_path.parent.mkdir(parents=True, exist_ok=True)
        self.app.agents.runs_path.write_text("{", encoding="utf-8")
        self.assertEqual(self.app.agents._runs(), [])
        self.assertIn("agent_runs", self.errors())

    def test_rejected_remember_directive_logged(self):
        clean, saved = self.app.assistant._extract_memory("ок\n@remember world:  ")  # Empty fact -> ValueError
        self.assertEqual(saved, [])
        self.assertIn("remember", self.errors())

    def test_telegram_quiet_wired_to_errors_log(self):
        tg = Telegram(FailGateway(GatewayError("сеть")), 111, self.state)
        # App attaches the hook only when Telegram is enabled — test the same lambda directly
        tg.on_quiet = lambda where, why: self.app.log_error(f"telegram_{where}", why)
        tg.typing()
        self.assertIn("telegram_typing", self.errors())

    def test_provider_failure_goes_to_failures_journal(self):
        reg = self.app.registry
        reg.providers["boom"] = lambda: 1 / 0

        class Api:  # Minimal ModuleAPI: provided() only uses registry and manifest
            _reg = reg

            class manifest:
                id = "t"
        from apogeus.modsystem import ModuleAPI
        self.assertIsNone(ModuleAPI.provided(Api, "boom"))
        self.assertIn("ZeroDivisionError", reg.failures_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

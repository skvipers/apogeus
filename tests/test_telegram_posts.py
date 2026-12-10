"""Telegram update → owner dialog / persistent notes."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apogeus.app import App
from apogeus.channels.telegram import Telegram
from apogeus.llm.providers import Completion, EchoProvider
from tests.test_attachments import quiet_home
from tests.test_reactions import FakeGateway
from tests.test_reply_context import OWNER, owner_msg


class TelegramPostTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = App(quiet_home(tmp.name), provider=EchoProvider("test"), send=lambda _: None)
        self.tg = Telegram(FakeGateway([]), OWNER, Path(tmp.name))
        self.origin = {"type": "channel", "chat": {"type": "channel", "title": "Новости",
                       "username": "channel_name"}, "message_id": 25}

    def handle(self, update):
        turn, = self.tg.route_update(update)
        return self.app.assistant.handle_full(turn)

    def test_forward_is_evaluated_once_and_explicit_followup_saves_exact_post(self):
        body = "/pause\n" + "важный текст " * 120 + "вывод"
        with patch.object(self.app.assistant, "complete_model", return_value=Completion(
                "@note test | unsolicited | гипотеза", "fixture")) as evaluate:
            self.handle(owner_msg(body, forward_origin=self.origin))
            self.assertFalse(self.app.assistant.pause.paused)
            self.assertIn("вывод", evaluate.call_args.args[1])
            self.assertFalse(self.app.registry.call_service("notes.list"))
            self.assertIn("Сохранил", self.handle(owner_msg("Сохрани на потом")).text)
            self.assertIn("Уже сохранено", self.handle(owner_msg("/note")).text)
            evaluate.assert_called_once()
        saved, = self.app.registry.call_service("notes.list")
        for value in (body, "Новости", "https://t.me/channel_name/25"):
            self.assertIn(value, saved["text"])

    def test_reply_selects_original_and_external_quote_without_model(self):
        with patch.object(self.app.assistant, "complete_model", side_effect=AssertionError):
            external = {"origin": self.origin}
            a = self.handle(owner_msg("/note", external_reply=external, quote={"text": "Отрывок из канала"}))
            b = self.handle(owner_msg("Сохрани в заметки", {"caption": "Другое сообщение",
                                    "document": {"file_name": "a.pdf"}}))
            self.assertIn("Сохранил", a.text)
            self.assertIn("Сохранил", b.text)
            notes = self.app.registry.call_service("notes.list")
            self.assertIn("Отрывок из канала", notes[1]["text"])
            self.assertIn("Другое сообщение", notes[0]["text"])
            self.assertNotIn("Отрывок из канала", notes[0]["text"])

    def test_owner_reply_keeps_telegram_target_through_delivery_queue(self):
        update = owner_msg("Оцени", {"text": "Материал для оценки"})
        turn, = self.tg.route_update(update)
        with (patch.object(self.app.assistant, "complete_model", return_value=Completion("Оценка", "fixture")),
              self.tg.capture() as operations):
            self.app.on_owner(self.tg, turn)
        for op in operations:
            self.tg.execute(op)
        payload, = [body for name, body in self.tg.gw.calls if name == "sendMessage"]
        self.assertEqual(payload["reply_parameters"], {
            "message_id": update["message"]["message_id"], "allow_sending_without_reply": True})

    def test_material_is_not_selected_by_unrelated_or_other_channel_turn(self):
        with patch.object(self.app.assistant, "complete_model", return_value=Completion("ок", "test")):
            self.handle(owner_msg("Материал", forward_origin=self.origin))
            self.app.assistant.handle_full("Сохрани на потом")
            self.handle(owner_msg("Привет"))
            self.handle(owner_msg("Сохрани на потом"))
        self.assertFalse(self.app.registry.call_service("notes.list"))

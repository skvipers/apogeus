"""Нетекстовые сообщения (стикер, фото, голосовое, файл): ответ фактом получения и запись в лог."""
import tempfile
import unittest
from pathlib import Path

from apogeus.channels.telegram import Telegram
from tests.test_reactions import FakeGateway


def msg(chat=111, **fields):
    return {"update_id": 7, "message": {"chat": {"id": chat}, "message_id": 5, **fields}}


class NonTextTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def sent(self, gw):
        return [b["text"] for n, b in gw.calls if n == "sendMessage"]

    def test_location_gets_ack_and_log(self):
        gw = FakeGateway([msg(location={"latitude": 1})])
        tg = Telegram(gw, 111, self.dir)
        logs = []
        tg.on_skipped = logs.append
        self.assertEqual(tg.poll(), [])
        self.assertEqual(self.sent(gw), ["Получил геопозицию, содержимое не вижу."])
        self.assertEqual(len(logs), 1)
        self.assertIn("location", logs[0])

    def test_kinds_named(self):
        for field, word in [("photo", "фото"), ("voice", "голосовое"), ("document", "файл")]:
            gw = FakeGateway([msg(**{field: {}})])
            Telegram(gw, 111, self.dir).poll()
            self.assertIn(word, self.sent(gw)[0])

    def test_unknown_kind_still_answered(self):
        gw = FakeGateway([msg(new_chat_title="x")])
        tg = Telegram(gw, 111, self.dir)
        logs = []
        tg.on_skipped = logs.append
        tg.poll()
        self.assertEqual(len(self.sent(gw)), 1)
        self.assertIn("unknown", logs[0])

    def test_caption_passes_as_text(self):
        gw = FakeGateway([msg(voice={"file_id": "V"}, caption="глянь")])
        self.assertEqual(Telegram(gw, 111, self.dir).poll(), ["глянь"])
        self.assertIn("Подпись прочитал", self.sent(gw)[0])

    def test_foreign_chat_not_answered(self):
        gw = FakeGateway([msg(chat=999, sticker={})])
        tg = Telegram(gw, 111, self.dir)
        tg.poll()
        self.assertEqual(self.sent(gw), [])
        self.assertEqual(tg.foreign, 1)

    def test_text_unchanged(self):
        gw = FakeGateway([msg(text="привет")])
        self.assertEqual(Telegram(gw, 111, self.dir).poll(), ["привет"])
        self.assertEqual(self.sent(gw), [])


if __name__ == "__main__":
    unittest.main()

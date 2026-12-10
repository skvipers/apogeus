"""Реакции владельца: приём (message_reaction), запись в историю, учёт в самоанализе."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from apogeus.channels.telegram import Telegram
from tests.test_modules import load_module

NOW = dt.datetime(2026, 11, 11, 12, 0).timestamp()


class FakeGateway:
    def __init__(self, updates):
        self.updates, self.calls, self.n = updates, [], 100

    def has_secret(self, name):
        return True

    def request(self, caller, method, url, json_body=None, **kw):
        name = url.rsplit("/", 1)[-1]
        self.calls.append((name, json_body))
        if name == "getUpdates":
            result = self.updates
        else:
            self.n += 1
            result = {"message_id": self.n}
        return 200, json.dumps({"ok": True, "result": result}).encode()


def rx(uid, chat, new, old=(), mid=101):
    em = lambda xs: [{"type": "emoji", "emoji": e} for e in xs]
    return {"update_id": 5, "message_reaction": {"chat": {"id": chat}, "message_id": mid, "user": {"id": uid},
                                                 "old_reaction": em(old), "new_reaction": em(new)}}


class TelegramReactionTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def test_requests_message_reaction_updates(self):
        gw = FakeGateway([])
        Telegram(gw, 111, self.dir).poll()
        self.assertIn("message_reaction", gw.calls[0][1]["allowed_updates"])

    def test_owner_can_receive_reaction_without_new_message_or_with_reply(self):
        from apogeus.app import App
        from apogeus.llm.providers import EchoProvider

        gw = FakeGateway([])
        tg = Telegram(gw, 111, self.dir)
        for raw, sends in [("@react 👍", 0), ("Начни со схемы.\n@react 👍", 1)]:
            with self.subTest(raw=raw):
                gw.calls.clear()
                app = App(self.dir, provider=EchoProvider(raw))
                try:
                    texts = tg.route_update({"message": {"message_id": 45, "text": "Спасибо",
                        "chat": {"type": "private", "id": 111}, "from": {"id": 111}}})
                    app.on_owner(tg, texts[0])
                    self.assertEqual([p["message_id"] for name, p in gw.calls if name == "setMessageReaction"], [45])
                    self.assertEqual(sum(name == "sendMessage" for name, _ in gw.calls), sends)
                finally:
                    if app.memory._db:
                        app.memory._db.close()

    def test_only_owner_and_only_added_emoji(self):
        gw = FakeGateway([rx(111, 111, ["👍", "🔥"], ["👍"]), rx(999, 111, ["👍"]), rx(111, 999, ["👍"]),
                          {"update_id": 6, "message_reaction": {"chat": {"id": 111}, "message_id": 1,
                                                                "user": {"id": 111}, "old_reaction": [],
                                                                "new_reaction": [{"type": "custom_emoji"}]}}])
        tg = Telegram(gw, 111, self.dir)
        self.assertEqual(tg.poll(), [])  # Reactions do not become text — no reply is triggered
        got = tg.take_reactions()
        self.assertEqual([r["emoji"] for r in got], ["🔥"])
        self.assertEqual(tg.foreign, 2)
        self.assertEqual(tg.take_reactions(), [])

    def test_reaction_knows_which_message(self):
        gw = FakeGateway([])
        tg = Telegram(gw, 111, self.dir)
        tg.send("Сегодня **дождь**, возьми зонт")  # message_id 101
        gw.updates = [rx(111, 111, ["👎"], mid=101)]
        tg.poll()
        self.assertEqual(tg.take_reactions()[0]["text"], "Сегодня дождь, возьми зонт")

    def test_sent_index_is_bounded(self):
        import apogeus.channels.telegram as T
        old, T.SENT_KEEP = T.SENT_KEEP, 3
        try:
            tg = Telegram(FakeGateway([]), 111, self.dir)
            for i in range(6):
                tg.send(f"m{i}")
            self.assertEqual(len(json.loads(tg.sent_path.read_text(encoding="utf-8"))), 3)
        finally:
            T.SENT_KEEP = old


_HAS_SELFREVIEW = (Path(__file__).resolve().parents[1] / "modules" / "installed" / "selfreview" / "module.py").is_file()


@unittest.skipUnless(_HAS_SELFREVIEW, "private module selfreview is not present")
class SelfReviewReactionTests(unittest.TestCase):
    m = load_module("selfreview") if _HAS_SELFREVIEW else None

    def hist(self, items):
        return [{"ts": round(NOW - 3600 * (i + 1)), "role": "reaction", "emoji": e, "target": t,
                 "text": f"реакция {e}"} for i, (e, t) in enumerate(items)]

    def test_stats_and_digest_line(self):
        h = self.hist([("👍", "погода"), ("👍", "рецепт"), ("👎", "длинный ответ")])
        h.append({"ts": round(NOW - 20 * 86400), "role": "reaction", "emoji": "👎", "target": "старое"})
        st = self.m.reaction_stats(h, NOW)
        self.assertEqual(st["counts"], {"👍": 2, "👎": 1})
        lines = self.m.reactions_line(h, NOW)
        self.assertIn("👍 2", lines[0])
        self.assertTrue(any(x.startswith("Мимо: «длинный ответ»") for x in lines))
        self.assertEqual(self.m.reactions_line([], NOW), [])

    def test_two_bad_reactions_make_proposal_one_does_not(self):
        two = self.hist([("👎", "ответ А"), ("😡", "ответ Б")])
        one = self.hist([("👎", "ответ А"), ("👍", "ответ Б")])
        titles = lambda h: [c["title"] for c in self.m.find_gaps([], h, [], "", NOW)]
        self.assertIn("Разобрать сообщения с плохими реакциями", titles(two))
        self.assertEqual(titles(one), [])

    def test_review_digest_includes_reactions(self):
        h = self.hist([("👍", "погода")])
        src = {"rules": [], "history": h, "failures": [], "errors_log": "", "open_titles": set()}
        digest = self.m.run_review({}, src, lambda t, x: None, NOW)
        self.assertIn("Реакции за неделю: 👍 1", digest)


from tests.test_improve import Base


class AssistantReactionTests(Base):
    def test_reaction_goes_to_history_without_reply_and_into_prompt(self):
        a = self.app()
        a.assistant.record_reaction("👍", "Сегодня дождь")
        h = a.assistant.history()
        self.assertEqual((h[-1]["role"], h[-1]["emoji"], h[-1]["target"]), ("reaction", "👍", "Сегодня дождь"))
        _, prompt = a.assistant.build_prompt("привет")
        self.assertIn("(владелец поставил) реакция 👍 на «Сегодня дождь»", prompt)


if __name__ == "__main__":
    unittest.main()

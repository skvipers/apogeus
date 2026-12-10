"""Fault injection for the Telegram spool, using only fake transport and temporary homes."""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from apogeus.app import App
from apogeus.channels.delivery import DeliveryStore, Operation, decode_report, encode_report
from apogeus.gateway import Gateway, GatewayError
from apogeus.llm.providers import EchoProvider
from apogeus.channels.telegram import Telegram
from tests.test_improve import quiet_home


class FakeGateway(Gateway):
    def __init__(self):
        super().__init__({}, {}, None)
        self.calls = []
        self.responses = {}

    def has_secret(self, _):
        return True

    def request(self, caller, http, url, **options):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, options.get("json_body")))
        reply = self.responses.get(method, [])
        if reply:
            result = reply.pop(0)
            if isinstance(result, Exception):
                raise result
            status, data = result
            return status, json.dumps(data).encode()
        return 200, b'{"ok":true,"result":{"message_id":100}}'


def owner_message(update_id, text):
    return {"update_id": update_id, "message": {
        "chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": text,
    }}


def callback(update_id, sender=42):
    return {"update_id": update_id, "callback_query": {
        "id": f"cb{update_id}", "from": {"id": sender}, "data": "unknown",
        "message": {"chat": {"id": 42, "type": "private"}, "message_id": 12},
    }}


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.old_offset = self.root / "telegram_offset.txt"
        self.old_offset.write_text("21", encoding="ascii")
        self.db_path = self.root / "telegram_delivery.sqlite3"
        self.store = self.reopen()
        self.gateway = FakeGateway()
        self.tg = Telegram(self.gateway, 42, self.root)
        self.errors = []

    def reopen(self):
        return DeliveryStore(self.db_path, self.old_offset, "bot")

    def rows(self, query):
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute(query).fetchall()

    def sent(self, now=100):
        return self.store.send_one(self.tg, lambda *error: self.errors.append(error), now=now)

    def test_record_replay_restart_and_replacement(self):
        record = {"id": 110, "title": "Проверка", "revision": 1}
        with self.tg.capture() as operations:
            self.tg.send_record(record, "Ожидает решения", [[("Разрешить", "ai:ship:110:abc")]])
        self.store.enqueue("report:1", operations)
        self.assertTrue(self.sent())
        self.tg = Telegram(self.gateway, 42, self.root)
        self.tg.send_record({**record, "revision": 3}, "Выкачено", [])
        self.tg.send_record(record, "Устаревший отчёт", [])
        self.assertEqual([m for m, _ in self.gateway.calls], ["sendMessage", "editMessageText"])
        self.assertEqual(self.gateway.calls[-1][1]["message_id"], 100)
        self.assertEqual(self.gateway.calls[-1][1]["reply_markup"], {"inline_keyboard": []})
        self.gateway.responses["editMessageText"] = [(400, {"description": "message to edit not found"})]
        self.tg.send_record({**record, "revision": 4}, "Эффект подтверждён", [])
        self.assertEqual(self.gateway.calls[-1][0], "sendMessage")

    def test_batch_and_offset_are_atomic_and_replays_are_deduplicated(self):
        self.assertEqual(self.store.next_offset(), 21)
        with self.assertRaises(ValueError):
            self.store.receive([owner_message(40, "text"), owner_message("43", "invalid")])
        self.assertIsNone(self.store.claim_update())
        self.assertEqual(self.store.next_offset(), 21)
        batch = [owner_message(43, "second"), owner_message(40, "first")]
        self.store.receive(batch)
        self.old_offset.write_text("99", encoding="ascii")
        self.store = self.reopen()
        self.assertEqual(self.store.next_offset(), 44)
        self.store.receive(batch)
        number, payload = self.store.claim_update()
        self.assertEqual((number, payload["message"]["text"]), (40, "first"))
        self.store.finish_update(number, [Operation("api", ("sendMessage", {"text": "response"}))])
        self.assertEqual(self.store.claim_update()[0], 43)
        self.assertIsNone(self.store.claim_update())
        self.assertTrue(self.sent())
        self.assertFalse(self.sent())
        self.assertEqual(self.rows("SELECT status, payload FROM inbox WHERE id = 40"), [("done", None)])

    def test_finished_multipart_reply_only_sends_remaining_part_after_restart(self):
        with self.tg.capture() as operations:
            self.tg.send_card("card.png", b"png", "caption", [[("Continue", "next")]])
        self.assertTrue(self.store.enqueue("report:56", operations))
        self.assertFalse(self.store.enqueue("report:56", operations + operations))
        self.assertTrue(self.sent())
        self.store = self.reopen()
        self.store.recover()
        self.assertTrue(self.sent())
        self.assertFalse(self.sent())
        self.assertEqual([method for method, _ in self.gateway.calls], ["sendPhoto", "sendMessage"])
        self.assertEqual(self.gateway.calls[-1][1]["reply_markup"]["inline_keyboard"][0][0],
                         {"text": "Continue", "callback_data": "next"})
        self.assertEqual(self.rows("SELECT status, message_id, body FROM outgoing ORDER BY part"),
                         [("sent", 100, None), ("sent", 100, None)])

    def test_rate_limit_and_ambiguous_failure_do_not_repeat_successful_parts(self):
        with self.tg.capture() as ops:
            self.tg.send_file("file.md", b"data")
            self.tg.send("tail")
        self.store.enqueue("multipart", ops)
        self.gateway.responses["sendDocument"] = [
            (429, {"ok": False, "parameters": {"retry_after": 27}}),
            GatewayError("request timed out after sending"),
        ]
        self.assertTrue(self.sent(100))
        self.assertFalse(self.sent(126))
        self.assertTrue(self.sent(127))
        self.assertFalse(self.sent(200))
        self.assertEqual(self.rows("SELECT status, attempts FROM outgoing ORDER BY part"),
                         [("review", 2), ("ready", 0)])
        self.assertEqual(self.errors[-1][0], "telegram_outbox_review")

    def test_crash_after_claim_keeps_effect_for_review_and_waiting_update_ready(self):
        self.store.receive([owner_message(47, "first"), owner_message(49, "second")])
        self.assertEqual(self.store.claim_update()[0], 47)
        self.store.enqueue("unconfirmed", [Operation("api", ("sendMessage", {"text": "x"}))])
        self.assertIsNotNone(self.store.claim_operation(100))
        restarted = self.reopen()
        self.assertEqual(restarted.recover(), {"inbox": 1, "report": 0, "outgoing": 1})
        self.assertEqual(restarted.claim_update()[0], 49)
        self.assertIsNone(restarted.claim_operation(100))

    def test_pending_triage_uses_recoverable_fallback(self):
        from apogeus.assistant import Reply

        reply = Reply("fallback")
        reply.triage = (None, reply.text, "/retry")
        first = self.store.save_report(encode_report(reply), event_key="triage:1", preparing=True)
        self.assertIsNone(self.store.save_report(encode_report(reply), event_key="triage:1", preparing=True))
        self.assertIsNone(self.store.claim_report())
        restarted = self.reopen()
        restarted.recover()
        number, payload = restarted.claim_report()
        self.assertEqual(number, first)
        self.assertEqual(decode_report(payload).triage, [None, "fallback", "/retry"])

    def test_existing_spool_prevents_fallback_to_legacy_polling(self):
        home = Path(quiet_home(self.root / "home"))
        cfg = home / "config" / "apogeus.toml"
        cfg.parent.mkdir()
        cfg.write_text("[telegram]\nenabled = true\nowner_chat_id = 42\ndurable_delivery = false\n",
                       encoding="utf-8")
        first = App(home, provider=EchoProvider("answer"))
        state = home / "data" / "state"
        spool = DeliveryStore(state / "telegram_delivery.sqlite3", state / "telegram_offset.txt",
                              first.gateway.account_fingerprint("TELEGRAM_TOKEN", 42))
        spool.receive([owner_message(78, "already accepted")])
        first.gateway = FakeGateway()
        with mock.patch.object(first, "_health_thread"), mock.patch.object(first, "_run_durable") as durable:
            first.run(max_loops=0)
        durable.assert_called_once()
        self.assertEqual(first._delivery_store.next_offset(), 79)
        self.assertEqual(first._delivery_store.claim_update()[0], 78)
        self.assertIn("продолжает обслуживаться", first.error_log.read_text(encoding="utf-8"))

    def test_pipeline_keeps_poll_receipts_sender_and_ticks_live_while_model_waits(self):
        home = Path(quiet_home(self.root / "home"))
        model_entered, release_model = threading.Event(), threading.Event()
        callback_sent, outbound_sent = threading.Event(), threading.Event()
        tick_while_waiting = threading.Event()
        seen_offsets = []

        class Provider(EchoProvider):
            def complete(self, *args, **kwargs):
                model_entered.set()
                if not release_model.wait(10):
                    raise AssertionError("test model gate was not released")
                return super().complete(*args, **kwargs)

        class Transport(FakeGateway):
            def request(self, caller, http, url, **options):
                if url.endswith("/getUpdates"):
                    offset = options["json_body"]["offset"]
                    seen_offsets.append(offset)
                    if offset < 60:
                        batch = [owner_message(60, "question")]
                    elif offset == 61:
                        model_entered.wait(5)
                        batch = [callback(70), callback(71, sender=99)]
                    else:
                        time.sleep(0.02)
                        batch = []
                    return 200, json.dumps({"ok": True, "result": batch}).encode()
                if url.endswith("/answerCallbackQuery"):
                    if options["json_body"]["callback_query_id"] == "cb70":
                        callback_sent.set()
                if url.endswith("/sendMessage"):
                    if options["json_body"]["text"] == "scheduled":
                        outbound_sent.set()
                return super().request(caller, http, url, **options)

        cfg = home / "config" / "apogeus.toml"
        cfg.parent.mkdir()
        cfg.write_text("[telegram]\nenabled = true\nowner_chat_id = 42\ndurable_delivery = true\n"
                       "[loop]\ntick_s = 0.05\n", encoding="utf-8")
        app = App(home, provider=Provider("answer"))
        app.gateway = Transport()

        def tick():
            if model_entered.is_set() and not release_model.is_set() and not tick_while_waiting.is_set():
                app.notifier.notify("scheduled", urgent=True)
                tick_while_waiting.set()

        app.tick = tick
        errors = []

        def run():
            try:
                app.run(max_loops=45)
            except Exception as e:
                errors.append(e)

        with mock.patch.object(app, "_health_thread"):
            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(model_entered.wait(5))
                self.assertTrue(callback_sent.wait(5))
                self.assertTrue(tick_while_waiting.wait(5))
                self.assertTrue(outbound_sent.wait(5))
                self.assertIn(72, seen_offsets)
                self.assertFalse(release_model.is_set())
            finally:
                release_model.set()
                app.restarter.requested = True
                thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        callbacks = [payload["callback_query_id"] for method, payload in app.gateway.calls
                     if method == "answerCallbackQuery"]
        self.assertEqual(callbacks, ["cb70"])
        health = json.loads(app.health_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(health["telegram_poll_ok_at"], app.started_at)


if __name__ == "__main__":
    unittest.main()

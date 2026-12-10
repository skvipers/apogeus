"""Файлы от владельца: текстовые до 1 МБ скачиваются и сохраняются, отказы и сбои — явной строкой."""
import json
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from apogeus.media.sentfiles import SentFiles
from apogeus.channels.telegram import MAX_RECEIVE, Telegram
from tests.test_nontext import msg
from tests.test_reactions import FakeGateway


class FileGateway(FakeGateway):
    def __init__(self, updates, body=b"", status=200, fail_get=False):
        super().__init__(updates)
        self.body, self.status, self.fail_get = body, status, fail_get
        self.downloads = []

    def request(self, caller, method, url, json_body=None, **kw):
        if method == "GET":
            self.downloads.append(url)
            if self.fail_get:
                from apogeus.gateway import GatewayError
                raise GatewayError("сеть")
            return self.status, self.body
        if url.endswith("/getFile"):
            self.calls.append(("getFile", json_body))
            return 200, json.dumps({"ok": True, "result": {"file_path": "docs/f.txt"}}).encode()
        return super().request(caller, method, url, json_body, **kw)


def doc(name="notes.md", size=10, **kw):
    return {"file_id": "F1", "file_name": name, "file_size": size, **kw}


class ReceiveFileTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def sent(self, gw):
        return [b["text"] for n, b in gw.calls if n == "sendMessage"]

    def run_poll(self, gw, *, legacy=False):
        tg = Telegram(gw, 111, self.dir)
        store = SentFiles(self.dir)
        tg.on_file = store.save_received if legacy else store.save_received_path
        logs = []
        tg.on_skipped = logs.append
        return tg.poll(), logs

    def test_text_file_saved_and_acked(self):
        gw = FileGateway([msg(document=doc())], body="привет\nмир".encode())
        texts, logs = self.run_poll(gw)
        self.assertEqual(self.sent(gw), ["Получил notes.md, 10 симв."])
        self.assertEqual((texts, logs), ([], []))
        self.assertIn("привет", SentFiles(self.dir).read_text("notes.md"))
        self.assertIn("прислал владелец", SentFiles(self.dir).list_text())
        self.assertIn("file/bot{secret:TELEGRAM_TOKEN}/docs/f.txt", gw.downloads[0])

    def test_caption_goes_to_assistant(self):
        gw = FileGateway([msg(document=doc(), caption="посмотри")], body=b"abc")
        texts, _ = self.run_poll(gw)
        self.assertEqual(len(texts), 1)
        self.assertIn("посмотри", texts[0])
        self.assertIn("notes.md", texts[0])

    def test_unsupported_type_one_line(self):
        gw = FileGateway([msg(document=doc("a.zip"))])
        texts, logs = self.run_poll(gw)
        self.assertEqual(len(self.sent(gw)), 1)
        self.assertIn("Не принял a.zip", self.sent(gw)[0])
        self.assertEqual(gw.downloads, [])
        self.assertEqual(len(logs), 1)

    def test_owner_pdf_keeps_binary_and_caption(self):
        body = b"%PDF-1.7\n\x00\xff"
        gw = FileGateway([msg(document=doc("plan.pdf"), caption="Оцени план")], body=body)
        texts, logs = self.run_poll(gw)
        store = SentFiles(self.dir)
        self.assertEqual((store.dir / store._index()[0]["file"]).read_bytes(), body)
        self.assertIn("plan.pdf", texts[0])
        self.assertEqual(texts[0].attachment_question, "Оцени план")
        [(name, archived)] = texts[0].incoming_pdfs
        self.assertEqual((name, archived.read_bytes()), ("plan.pdf", body))
        self.assertEqual(self.sent(gw), [])
        self.assertFalse(logs)
        gw = FileGateway([msg(document=doc("bad.pdf"))], body=b"bad")
        self.run_poll(gw)
        self.assertIn("не похож на PDF", self.sent(gw)[0])

    def test_captionless_pdf_one_turn_and_external_caption_is_material(self):
        body = b"%PDF-1.6 original"
        for metadata, question in (({}, ""), ({"forward_date": 7, "caption": "/action outside"}, "")):
            gw = FileGateway([msg(document=doc("x.pdf"), **metadata)], body=body)
            [item], logs = self.run_poll(gw)
            self.assertEqual(item.incoming_pdfs[0][1].read_bytes(), body)
            self.assertEqual(item.attachment_question, question)
            self.assertEqual(self.sent(gw), [])
            if metadata:
                self.assertTrue(item.forwarded)
                self.assertEqual(item.telegram_material["text"], "/action outside")
            self.assertFalse(logs)

    def test_no_path_from_legacy_count_and_failed_pdf_cannot_execute_caption(self):
        body = b"%PDF-1.6 content"
        update = msg(document=doc("post.pdf"), caption="/action example")
        gw = FileGateway([update], body=body)
        [turn], _ = self.run_poll(gw, legacy=True)
        self.assertEqual(turn.incoming_pdfs, (("post.pdf", body),))
        self.assertEqual(self.sent(gw), [])
        failed = FileGateway([update], body=b"wrong")
        turns, _ = self.run_poll(failed)
        self.assertEqual(turns, [])
        self.assertEqual(len(self.sent(failed)), 1)

    def test_archive_copies_remain_distinct_at_one_timestamp_across_processes(self):
        payloads = [f"%PDF-1.7 copy {n}".encode() for n in range(8)]
        jobs = [(str(self.dir), data) for data in payloads]
        with ProcessPoolExecutor(2) as pool:
            paths = list(pool.map(_archive_at_fixed_time, jobs))
        self.assertEqual(len(set(paths)), len(jobs))
        self.assertEqual([path.read_bytes() for path in paths], payloads)
        self.assertEqual({row["file"] for row in SentFiles(self.dir)._index()}, {p.name for p in paths})

    def test_failed_index_write_preserves_previous_copy_and_removes_unpublished_pdf(self):
        store = SentFiles(self.dir)
        first = store.save_received_path("same.pdf", b"first", now=1_800_000_000)
        with patch.object(store, "_save_index", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                store.save_received_path("same.pdf", b"second", now=1_800_000_000)
        self.assertEqual(list(store.dir.glob("*.pdf")), [first])
        self.assertEqual(first.read_bytes(), b"first")
        self.assertEqual([x["file"] for x in store._index()], [first.name])

    def test_owner_pdf_caption_does_not_consume_action_token_and_reply_targets_original(self):
        from apogeus.app import App
        from apogeus.assistant import Reply
        from apogeus.llm.providers import EchoProvider
        from tests.test_core import quiet_home
        gw = FileGateway([msg(document=doc("x.pdf"), caption="/action sample")], body=b"%PDF-1.6 test")
        [content], _ = self.run_poll(gw)
        content.message_id = 18
        app = App(quiet_home(self.dir / "home"), provider=EchoProvider())
        receiver = Mock()
        with patch.object(app.assistant, "handle_full", return_value=Reply("Вывод")) as handler:
            app.on_owner(receiver, content)
        receiver.text_actions.take.assert_not_called()
        handler.assert_called_once()
        receiver.send_reply.assert_called_once_with("Вывод", 18)

    def test_too_big(self):
        gw = FileGateway([msg(document=doc("a.txt", size=MAX_RECEIVE + 1))])
        self.run_poll(gw)
        self.assertIn("больше 1 МБ", self.sent(gw)[0])
        self.assertEqual(gw.downloads, [])

    def test_download_failure_is_said(self):
        gw = FileGateway([msg(document=doc())], fail_get=True)
        _, logs = self.run_poll(gw)
        self.assertIn("Не смог прочитать notes.md", self.sent(gw)[0])
        self.assertEqual(len(logs), 1)

    def test_http_error_and_bad_encoding(self):
        gw = FileGateway([msg(document=doc())], status=404)
        self.run_poll(gw)
        self.assertIn("404", self.sent(gw)[0])
        gw = FileGateway([msg(document=doc())], body=b"\xff\xfe\xfa abc")
        self.run_poll(gw)
        self.assertIn("не UTF-8", self.sent(gw)[0])
        gw = FileGateway([msg(document=doc())], body=b"a\x00b")
        self.run_poll(gw)
        self.assertIn("не текст", self.sent(gw)[0])

    def test_foreign_chat_ignored(self):
        gw = FileGateway([msg(chat=999, document=doc())], body=b"x")
        self.run_poll(gw)
        self.assertEqual((self.sent(gw), gw.downloads), ([], []))


def _archive_at_fixed_time(job):
    folder, data = job
    return SentFiles(Path(folder)).save_received_path("same.pdf", data, now=1_800_000_000)


if __name__ == "__main__":
    unittest.main()

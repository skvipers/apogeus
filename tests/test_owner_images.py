"""Картинки владельца: фото и скриншоты-файлы уходят модели, без лишних сообщений."""
import json
import tempfile
import unittest
from pathlib import Path

from apogeus.llm.providers import EchoProvider, stdin_with_images
from apogeus.channels.telegram import Telegram, sniff_image
from tests.test_nontext import msg
from tests.test_receive_files import FileGateway

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
JPG = b"\xff\xd8\xff\xe0" + b"0" * 20


class OwnerImageTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def run_poll(self, gw):
        tg = Telegram(gw, 111, self.dir)
        logs = []
        tg.on_skipped = logs.append
        return tg.poll(), logs

    def sent(self, gw):
        return [b["text"] for n, b in gw.calls if n == "sendMessage"]

    def test_photo_goes_to_model_without_ack(self):
        photos = [{"file_id": "S", "width": 90, "height": 90, "file_size": 10},
                  {"file_id": "B", "width": 1280, "height": 720, "file_size": 999}]
        gw = FileGateway([msg(photo=photos, caption="что тут?")], body=JPG)
        texts, logs = self.run_poll(gw)
        self.assertEqual(texts, ["что тут?"])
        self.assertEqual(texts[0].images, [("image/jpeg", JPG)])
        self.assertEqual(self.sent(gw), [])
        self.assertEqual(logs, [])
        self.assertEqual([b["file_id"] for n, b in gw.calls if n == "getFile"], ["B"])  # Pick the largest photo size

    def test_photo_without_caption_has_placeholder_text(self):
        gw = FileGateway([msg(photo=[{"file_id": "B", "width": 5, "height": 5}])], body=PNG)
        texts, _ = self.run_poll(gw)
        self.assertIn("картинк", texts[0])
        self.assertEqual(texts[0].images[0][0], "image/png")

    def test_image_sent_as_file(self):
        d = {"file_id": "D", "file_name": "shot.png", "mime_type": "image/png", "file_size": 20}
        gw = FileGateway([msg(document=d)], body=PNG)
        texts, _ = self.run_poll(gw)
        self.assertEqual(len(texts[0].images), 1)
        self.assertEqual(self.sent(gw), [])

    def test_download_failure_says_so_and_logs(self):
        gw = FileGateway([msg(photo=[{"file_id": "B", "width": 5, "height": 5}], caption="x")], fail_get=True)
        texts, logs = self.run_poll(gw)
        self.assertEqual(texts, ["x"])
        self.assertFalse(getattr(texts[0], "images", None))
        self.assertEqual(len(self.sent(gw)), 1)
        self.assertEqual(len(logs), 1)

    def test_not_an_image_body_rejected(self):
        gw = FileGateway([msg(photo=[{"file_id": "B", "width": 5, "height": 5}])], body=b"<html>")
        texts, logs = self.run_poll(gw)
        self.assertEqual(texts, [])
        self.assertEqual(len(logs), 1)
        self.assertIn("формат", self.sent(gw)[0])

    def test_too_big_rejected_before_download(self):
        d = {"file_id": "D", "file_name": "a.png", "file_size": 6 * 1024 * 1024}
        gw = FileGateway([msg(document=d)], body=PNG)
        texts, _ = self.run_poll(gw)
        self.assertEqual((texts, gw.downloads), ([], []))
        self.assertEqual(len(self.sent(gw)), 1)

    def test_static_sticker_goes_to_model(self):
        gw = FileGateway([msg(sticker={"file_id": "S", "emoji": "😂"})], body=b"RIFFxxxxWEBPzz")
        texts, logs = self.run_poll(gw)
        self.assertEqual(texts[0].images, [("image/webp", b"RIFFxxxxWEBPzz")])
        self.assertIn("😂", texts[0])
        self.assertEqual((self.sent(gw), logs), ([], []))

    def test_animated_sticker_uses_thumbnail(self):
        st = {"file_id": "A", "is_animated": True, "emoji": "🔥", "thumbnail": {"file_id": "T"}}
        gw = FileGateway([msg(sticker=st)], body=JPG)
        texts, _ = self.run_poll(gw)
        self.assertEqual([b["file_id"] for n, b in gw.calls if n == "getFile"], ["T"])
        self.assertEqual(texts[0].images, [("image/jpeg", JPG)])

    def test_sticker_without_frame_still_answered_by_model(self):
        gw = FileGateway([msg(sticker={"file_id": "S", "emoji": "🙂"})], fail_get=True)
        texts, logs = self.run_poll(gw)
        self.assertEqual(len(texts), 1)
        self.assertFalse(texts[0].images)
        self.assertIn("🙂", texts[0])
        self.assertEqual(self.sent(gw), [])  # 'Cannot see' fallback is not sent to owner
        self.assertEqual(len(logs), 1)

    def test_video_frame_and_caption(self):
        v = {"file_id": "V", "thumbnail": {"file_id": "T", "file_size": 10}}
        gw = FileGateway([msg(video=v, caption="смотри")], body=JPG)
        texts, _ = self.run_poll(gw)
        self.assertEqual(len(texts[0].images), 1)
        self.assertIn("смотри", texts[0])
        self.assertIn("звук не слышен", texts[0])

    def test_video_note_without_transcriber_gets_frame(self):
        gw = FileGateway([msg(video_note={"file_id": "N", "duration": 5, "thumbnail": {"file_id": "T"}})], body=JPG)
        texts, _ = self.run_poll(gw)
        self.assertEqual(len(texts[0].images), 1)
        self.assertEqual(self.sent(gw), [])

    def test_sniff(self):
        self.assertEqual(sniff_image(PNG), "image/png")
        self.assertEqual(sniff_image(b"RIFFxxxxWEBPzz"), "image/webp")
        self.assertEqual(sniff_image(b"MZ"), "")


class ProviderImageTests(unittest.TestCase):
    def test_stream_json_line(self):
        line = stdin_with_images("привет", [("image/png", PNG)])
        self.assertTrue(line.endswith(b"\n"))
        data = json.loads(line)
        blocks = data["message"]["content"]
        self.assertEqual(blocks[0]["type"], "image")
        self.assertEqual(blocks[0]["source"]["media_type"], "image/png")
        self.assertEqual(blocks[1], {"type": "text", "text": "привет"})

    def test_parse_result_stream(self):
        from apogeus.llm.providers import parse_result
        out = "\n".join([
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps({"type": "assistant", "message": {"content": []}}),
            "не json",
            json.dumps({"type": "result", "result": "красная картинка", "total_cost_usd": 0.01}),
        ])
        self.assertEqual(parse_result(out)["result"], "красная картинка")
        self.assertEqual(parse_result('{"result": "один json"}')["result"], "один json")
        self.assertEqual(parse_result(""), {})

    def test_claude_args_with_images(self):
        import subprocess
        from unittest import mock
        from apogeus.llm.providers import ClaudeCodeProvider
        seen = {}

        def fake_run(args, **kw):
            seen["args"] = args
            seen["input"] = kw["input"]
            res = json.dumps({"type": "result", "result": "вижу", "is_error": False})
            return subprocess.CompletedProcess(args, 0, ("{\"type\":\"system\"}\n" + res).encode(), b"")
        with tempfile.TemporaryDirectory() as d, \
                mock.patch("apogeus.llm.providers.subprocess.run", fake_run):
            p = ClaudeCodeProvider(claude_path="claude", workdir=Path(d))
            self.assertEqual(p.complete("s", "что тут?", images=[("image/png", PNG)]).text, "вижу")
            a = seen["args"]
            self.assertEqual(a[a.index("--output-format") + 1], "stream-json")
            self.assertEqual(a[a.index("--input-format") + 1], "stream-json")
            self.assertIn("--verbose", a)
            self.assertEqual(p.complete("s", "без картинки").text, "вижу")
            a = seen["args"]
            self.assertEqual(a[a.index("--output-format") + 1], "json")
            self.assertNotIn("--input-format", a)

    def test_assistant_passes_images_to_model(self):
        from tests.test_silent_errors import quiet_home
        from apogeus.app import App
        with tempfile.TemporaryDirectory() as d:
            prov = EchoProvider("вижу кота")
            app = App(quiet_home(d), provider=prov, send=lambda x: None)
            reply = app.assistant.handle_full("что на фото?", images=[("image/png", PNG)])
            self.assertEqual(prov.last_images, [("image/png", PNG)])
            self.assertIn("кота", reply.text)
            app.assistant.handle_full("а теперь без")
            self.assertEqual(prov.last_images, [])

    def test_background_calls_never_inherit_owner_image(self):
        import threading
        from apogeus.app import App
        from apogeus.modsystem import Tool
        from apogeus.llm.providers import Completion
        from tests.test_silent_errors import quiet_home

        entered, release = threading.Event(), threading.Event()
        calls = []

        class Provider(EchoProvider):
            def complete(self, system, prompt, images=None):
                calls.append(tuple(images or ()))
                if images and not entered.is_set():
                    entered.set()
                    if not release.wait(5):
                        raise AssertionError("owner provider gate was not released")
                    return Completion("@use example data", "test")
                return Completion("готово", "test")

        with tempfile.TemporaryDirectory() as d:
            app = App(quiet_home(d), provider=Provider("unused"))
            app.registry.tools["example"] = Tool("example", "test tool", lambda _: "данные", "core")
            images = (("image/png", PNG),)
            owner = threading.Thread(target=lambda: app.assistant.handle_full("изображение", images=images))
            owner.start()
            try:
                self.assertTrue(entered.wait(5))
                app.assistant.reflect_raw("события")
                app.assistant.triage_raw("сбой")
            finally:
                release.set()
                owner.join(5)
            self.assertFalse(owner.is_alive())
            app.assistant.handle_full("без изображения")
            self.assertEqual(calls, [images, (), (), images, ()])


if __name__ == "__main__":
    unittest.main()

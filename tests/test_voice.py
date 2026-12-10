"""Голосовые владельца: локальное распознавание, расшифровка текстом, сбой — одна строка без подробностей."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from apogeus.config import Config
from apogeus.channels.telegram import Telegram, VoiceText
from apogeus.media.voice import Transcriber, VoiceError
from tests.test_nontext import msg
from tests.test_receive_files import FileGateway


def fake_run(stdout="привет  мир\n".encode(), code=0, seen=None, stderr=b"", kwargs=None):
    def run(args, **kw):
        if seen is not None:
            seen.append(list(args))
        if kwargs is not None:
            kwargs.update(kw)
        return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)
    return run


class TranscriberTests(unittest.TestCase):
    def test_owner_channels_reuse_one_warmed_transcriber(self):
        from unittest.mock import patch
        from apogeus.app import App
        app = App.__new__(App)
        app.cfg = object()
        with patch.object(Transcriber, "from_config") as create:
            self.assertIs(app.owner_transcriber(), app.owner_transcriber())
            create.assert_called_once_with(app.cfg)
            create.return_value.start_warm.assert_called_once_with()

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def make(self, **kw):
        return Transcriber(["whisper", "-f", "{file}"], self.dir / "voice", log_path=self.dir / "voice.log", **kw)

    def test_text_and_cleanup(self):
        seen = []
        text = self.make(run=fake_run(seen=seen)).transcribe(b"OGG")
        self.assertEqual(text, "привет мир")
        self.assertTrue(seen[0][2].endswith(".ogg"))
        self.assertEqual(list((self.dir / "voice").iterdir()), [])  # Temp file deleted
        log = (self.dir / "voice.log").read_text(encoding="utf-8")
        self.assertIn("ok", log)
        self.assertNotIn("привет", log)  # Transcript text is not written to the log

    def test_ffmpeg_step(self):
        seen = []
        self.make(ffmpeg="ffmpeg", run=fake_run(seen=seen)).transcribe(b"OGG")
        self.assertEqual(seen[0][0], "ffmpeg")
        self.assertTrue(seen[1][2].endswith(".wav"))
        self.assertEqual(list((self.dir / "voice").iterdir()), [])

    def test_failures(self):
        for run in (fake_run(code=1), fake_run(stdout=b"  \n"),
                    lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired("x", 1)),
                    lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("x"))):
            with self.assertRaises(VoiceError):
                self.make(run=run).transcribe(b"OGG")
        self.assertEqual(list((self.dir / "voice").iterdir()), [])

    def test_stderr_tail_in_log_and_error(self):
        err = "Traceback...\n  File x\nTypeError: open() got an unexpected keyword\n\n".encode()
        with self.assertRaises(VoiceError) as cm:
            self.make(run=fake_run(code=1, stderr=err)).transcribe(b"OGG")
        self.assertIn("код 1 — TypeError: open() got an unexpected keyword", str(cm.exception))
        log = (self.dir / "voice.log").read_text(encoding="utf-8")
        self.assertIn("TypeError", log)
        self.assertNotIn("Traceback", log)  # Only the last line is logged

    def test_child_gets_utf8_env_and_bad_bytes_fail(self):
        kw = {}
        self.make(run=fake_run(kwargs=kw)).transcribe(b"OGG")
        self.assertEqual(kw["env"]["PYTHONIOENCODING"], "utf-8")
        self.assertIn("PATH", {k.upper() for k in kw["env"]})  # Environment is augmented rather than replaced
        with self.assertRaises(VoiceError) as cm:  # cp1251 instead of UTF-8: fail rather than feed garbled text to the model
            self.make(run=fake_run(stdout="привет".encode("cp1251"))).transcribe(b"OGG")
        self.assertIn("UTF-8", str(cm.exception))

    def test_config_problem(self):
        cfg = Config.load(self.dir)
        self.assertEqual(Transcriber.config_problem(cfg), "")  # Missing section is not a config problem
        cfg.data["voice"] = {"command": "whisper {file}"}
        self.assertIn("списком", Transcriber.config_problem(cfg))
        cfg.data["voice"] = {"command": ["w"]}
        self.assertIn("{file}", Transcriber.config_problem(cfg))
        cfg.data["voice"] = {"command": [str(self.dir / "нет-такой.exe"), "{file}"]}
        self.assertIn("не найдена", Transcriber.config_problem(cfg))
        cfg.data["voice"] = {"command": [sys.executable, "{file}"], "ffmpeg": str(self.dir / "ffmpeg.exe")}
        self.assertIn("ffmpeg.exe", Transcriber.config_problem(cfg))
        cfg.data["voice"] = {"command": [sys.executable, "{file}"]}
        self.assertEqual(Transcriber.config_problem(cfg), "")

    def test_config(self):
        cfg = Config.load(self.dir)
        self.assertIsNone(Transcriber.from_config(cfg))
        cfg.data["voice"] = {"command": ["w", "{file}"]}
        self.assertIsNotNone(Transcriber.from_config(cfg))
        cfg.data["voice"] = {"command": ["w"]}  # Missing {file} placeholder -> unconfigured
        self.assertIsNone(Transcriber.from_config(cfg))


class PromptNoteTests(unittest.TestCase):
    def test_note_in_system_prompt_only_when_set(self):
        from apogeus.app import App
        with tempfile.TemporaryDirectory() as d:
            from apogeus.llm.providers import EchoProvider
            from tests.test_attachments import quiet_home
            app = App(quiet_home(d), provider=EchoProvider("x"), send=lambda x: None)
            self.assertNotIn("## Голосовые", app.assistant.build_prompt("привет")[0])
            from apogeus.media.voice import PROMPT_NOTE
            app.assistant.speech_note = PROMPT_NOTE
            self.assertIn("Распознавание речи настроено", app.assistant.build_prompt("привет")[0])


class VoiceTelegramTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def poll(self, voice, transcriber, body=b"OGG", kind="voice", **extra):
        gw = FileGateway([msg(**{kind: voice}, **extra)], body=body)
        tg = Telegram(gw, 111, self.dir)
        tg.transcriber = transcriber
        logs = []
        tg.on_skipped = logs.append
        texts = tg.poll()
        return texts, logs, [b["text"] for n, b in gw.calls if n == "sendMessage"]

    def tr(self, **kw):
        return Transcriber(["w", "{file}"], self.dir / "v", **kw)

    def test_voice_becomes_text(self):
        texts, logs, sent = self.poll({"file_id": "V", "duration": 5, "file_size": 100}, self.tr(run=fake_run()))
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].startswith("[Голосовое владельца, распознано автоматически"))
        self.assertTrue(texts[0].endswith("\nпривет мир"))
        self.assertIsInstance(texts[0], VoiceText)
        self.assertEqual(texts[0].transcript, "привет мир")
        self.assertEqual((logs, sent), ([], []))  # No extra messages

    def poll_keep(self, run, kind="voice", voice=None):
        from apogeus.media.sentfiles import SentFiles
        gw = FileGateway([msg(**{kind: voice or {"file_id": "V", "duration": 7, "file_size": 100}})], body=b"OGGS")
        tg = Telegram(gw, 111, self.dir)
        tg.transcriber = self.tr(run=run)
        tg.on_voice = lambda name, data, dur: SentFiles(self.dir).save_voice(name, data, dur)
        logs, tg.on_skipped = [], None
        tg.on_skipped = logs.append
        texts = tg.poll()
        return texts, logs, SentFiles(self.dir), [b["text"] for n, b in gw.calls if n == "sendMessage"]

    def test_original_kept_and_visible(self):
        texts, logs, sf, sent = self.poll_keep(fake_run())
        self.assertEqual((len(texts), logs, sent), (1, [], []))  # Same reply, no extra messages
        listing = sf.list_text()
        self.assertIn("голосовое-", listing)
        self.assertIn("голосовое владельца (оригинал", listing)
        read = sf.read_text("голосовое")
        self.assertIn("7 с", read)
        self.assertIn("аудио, текстом не читается", read)
        path = Path(read.rsplit(": ", 1)[1])
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), b"OGGS")

    def test_original_kept_even_if_recognition_fails(self):
        texts, logs, sf, sent = self.poll_keep(fake_run(code=1, stdout=b""))
        self.assertEqual(texts, [])
        self.assertEqual(len(sent), 1)  # Single failure line, as before
        self.assertIn("голосовое-", sf.list_text())

    def test_audio_file_keeps_its_name(self):
        _, _, sf, _ = self.poll_keep(fake_run(), kind="audio",
                                     voice={"file_id": "A", "file_name": "речь.mp3", "duration": 3, "file_size": 9})
        self.assertIn("речь.mp3", sf.list_text())

    def test_save_failure_does_not_break_reply(self):
        gw = FileGateway([msg(voice={"file_id": "V", "duration": 2, "file_size": 10})], body=b"OGG")
        tg = Telegram(gw, 111, self.dir)
        tg.transcriber = self.tr(run=fake_run())
        logs = []
        tg.on_skipped = logs.append

        def boom(*a):
            raise OSError("диск")
        tg.on_voice = boom
        texts = tg.poll()
        self.assertEqual(len(texts), 1)
        self.assertTrue(any("оригинал не сохранён" in x for x in logs))

    def test_timing_collected(self):
        texts, _, _ = self.poll({"file_id": "V", "duration": 6, "file_size": 100}, self.tr(run=fake_run()))
        t = texts[0].timing
        self.assertEqual(t.audio_s, 6)
        self.assertEqual(set(t.stages), {"скачивание", "распознавание"})

    def test_timing_line(self):
        from apogeus.media.voice import Timing
        t = Timing(6)
        for s, v in (("скачивание", 0.4), ("распознавание", 3.1), ("модель", 8.2), ("синтез", 2.0), ("отправка", 0.3)):
            t.add(s, v)
        t.voiced = True
        self.assertEqual(t.line(), "голосовое: запись 6с; скачивание 0.4с, распознавание 3.1с, модель 8.2с, "
                                   "синтез 2.0с, отправка 0.3с; всего 14.0с; ответ голосом")
        t2 = Timing(0)
        t2.add("модель", 1)
        self.assertIn("ответ текстом", t2.line())

    def test_timing_model_breakdown(self):
        from apogeus.media.voice import Timing
        t = Timing(6)
        t.add("модель", 17)
        t.build_s, t.calls, t.tool_rounds, t.tools_s, t.tool_chars = 0.2, [9.8, 7.1], 1, 0.25, 1840
        t.prompt = {"система": 100, "память": 20, "модули": 0, "инструменты": 5, "лента": 30, "сообщение": 7}
        self.assertTrue(t.line().endswith(
            "; модель: сборка 0.2с, промпт 162 симв. (система 100, память 20, модули 0, инструменты 5, лента 30, "
            "сообщение 7), вызовов 2: 9.8с + 7.1с, инструменты 1 раунд. 0.2с, +1840 симв."))
        self.assertNotIn("модель:", Timing(1).line())  # Without a model call (command), output line stays unchanged

    def test_dialog_fills_probe(self):
        """Настоящий проход: части промпта сходятся с тем, что ушло модели, каждый вызов замерен отдельно."""
        from apogeus.app import App
        from apogeus.llm.providers import Completion, EchoProvider
        from apogeus.media.voice import Timing
        from tests.test_attachments import quiet_home
        seen = []

        class Prov(EchoProvider):
            def complete(self, system, prompt, images=None):
                seen.append(len(system) + len(prompt))
                return Completion("ответ", "fake")

        with tempfile.TemporaryDirectory() as d:
            app = App(quiet_home(d), provider=Prov("x"), send=lambda x: None)
            t = Timing(3)
            app.assistant.dialog("привет", probe=t)
            self.assertEqual(len(t.calls), 1)
            self.assertEqual(sum(t.prompt.values()), seen[0])
            self.assertGreater(t.prompt["система"], 0)
            self.assertIsNotNone(t.build_s)
            app.assistant.dialog("ещё")  # Without probe, nothing is logged
            self.assertEqual(len(t.calls), 1)

    def test_app_writes_service_log(self):
        from apogeus.app import App
        from apogeus.media.voice import Timing
        app = App.__new__(App)
        app.error_log = self.dir / "logs" / "errors.log"
        t = Timing(6)
        t.add("модель", 2)
        app.log_voice_timing(t)
        app.log_voice_timing(t)
        lines = (self.dir / "logs" / "service.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("голосовое: запись 6с; модель 2.0с; всего 2.0с", lines[0])

    def test_failure_one_line_no_details(self):
        texts, logs, sent = self.poll({"file_id": "V", "duration": 5}, self.tr(run=fake_run(code=2)))
        self.assertEqual(texts, [])
        self.assertEqual(sent, ["Не смог разобрать голосовое. Напиши текстом?"])
        self.assertIn("voice", logs[0])

    def test_never_a_command(self):
        """Распознанное «/ship 7» не исполняется как команда: текст для ассистента начинается с пометки."""
        texts, _, _ = self.poll({"file_id": "V", "duration": 5}, self.tr(run=fake_run(stdout=b"/ship 7")))
        self.assertFalse(texts[0].startswith("/"))
        self.assertEqual(texts[0].transcript, "/ship 7")

    def test_forwarded_is_material_not_owner_words(self):
        for mark in ({"forward_origin": {"type": "user"}}, {"forward_date": 1}, {"forward_from": {"id": 5}}):
            texts, _, _ = self.poll({"file_id": "V", "duration": 5}, self.tr(run=fake_run()), **mark)
            self.assertIn("другого человека", texts[0])
            self.assertIn("не указания владельца", texts[0])
            self.assertNotIn("Голосовое владельца", texts[0])
            self.assertEqual(texts[0].transcript, "привет мир")

    def test_audio_and_video_note(self):
        for kind, word in (("audio", "Аудио"), ("video_note", "Видеокружок")):
            texts, logs, sent = self.poll({"file_id": "A", "duration": 20}, self.tr(run=fake_run()), kind=kind)
            self.assertTrue(texts[0].startswith(f"[{word} владельца"), texts)
            self.assertEqual((logs, sent), ([], []))
        texts, logs, sent = self.poll({"file_id": "A", "duration": 20}, self.tr(run=fake_run(code=3)), kind="audio")
        self.assertEqual(sent, ["Не смог разобрать аудио. Напиши текстом?"])
        self.assertIn("audio", logs[0])

    def test_caption_goes_along(self):
        texts, _, _ = self.poll({"file_id": "A", "duration": 20}, self.tr(run=fake_run()), kind="audio",
                                caption="что тут говорят?")
        self.assertTrue(texts[0].endswith("Подпись: что тут говорят?"))

    def test_extension_from_telegram_path_is_sanitized(self):
        seen = []
        self.poll({"file_id": "V", "duration": 5}, self.tr(run=fake_run(seen=seen)))
        self.assertTrue(seen[0][1].endswith(".txt"))  # FileGateway returns docs/f.txt — extension comes from the Telegram path

    def test_too_long(self):
        texts, logs, sent = self.poll({"file_id": "V", "duration": 4000}, self.tr(run=fake_run()))
        self.assertEqual(texts, [])
        self.assertEqual(len(sent), 1)

    def test_video_note_speech_plus_frame(self):
        vn = {"file_id": "N", "duration": 5, "thumbnail": {"file_id": "T"}}
        texts, logs, sent = self.poll(vn, self.tr(run=fake_run()), body=b"\xff\xd8\xff\xe0" + b"0" * 9, kind="video_note")
        self.assertEqual(texts[0].transcript, "привет мир")
        self.assertIn("привет мир", texts[0])
        self.assertEqual(texts[0].images[0][0], "image/jpeg")
        self.assertEqual(sent, [])

    def test_video_note_speech_failed_but_frame_answers(self):
        vn = {"file_id": "N", "duration": 5, "thumbnail": {"file_id": "T"}}
        texts, logs, sent = self.poll(vn, self.tr(run=fake_run(code=2)), body=b"\xff\xd8\xff\xe0" + b"0" * 9,
                                      kind="video_note")
        self.assertIn("звук не распознан", texts[0])
        self.assertEqual(len(texts[0].images), 1)
        self.assertEqual(sent, [])
        self.assertTrue(logs)

    def test_video_note_no_thumbnail_speech_only(self):
        texts, _, _ = self.poll({"file_id": "N", "duration": 5}, self.tr(run=fake_run()), kind="video_note")
        self.assertFalse(texts[0].images)
        self.assertEqual(texts[0].transcript, "привет мир")

    def test_not_configured_keeps_old_ack(self):
        texts, _, sent = self.poll({"file_id": "V", "duration": 5}, None)
        self.assertEqual(sent, ["Получил голосовое, содержимое не вижу."])


if __name__ == "__main__":
    unittest.main()

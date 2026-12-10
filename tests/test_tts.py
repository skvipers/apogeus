"""Ответ голосом: очистка текста, условия озвучки, склейка, сбои → текст, причина в журнале."""
import io
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from apogeus.app import App
from apogeus.gateway import GatewayError
from apogeus.assistant import Reply
from apogeus.media.tts import Speaker, VoiceFail, clean_for_speech, join_wavs, speakable, split_sentences
from apogeus.media.voice import Timing


def wav_bytes(frames=2000, rate=22050):
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * frames)
    return b.getvalue()


def engine(seen, fail_ffmpeg=False, fail_synth=False):
    """Подмена subprocess.run: синтез пишет wav в {out} (последний аргумент), ffmpeg — ogg."""
    def run(args, **kw):
        seen.append((list(args), kw.get("input")))
        if args[0] == "ffmpeg":
            if fail_ffmpeg:
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"boom\nno libopus")
            Path(args[-1]).write_bytes(b"OggS" + b"\0" * 200)
        else:
            if fail_synth:
                return SimpleNamespace(returncode=2, stdout=b"", stderr=b"model not found")
            out = next(a for a in args if a.endswith(".wav"))
            Path(out).write_bytes(wav_bytes())
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
    return run


class TextTests(unittest.TestCase):
    def test_clean(self):
        t = clean_for_speech("**Готово**: см. [отчёт](http://x.y/z) и https://a.b 👍 `так`")
        self.assertEqual(t, "Готово: см. отчёт и так")

    def test_speakable(self):
        self.assertTrue(speakable("Поставил на завтра."))
        self.assertFalse(speakable("```\ncode\n```"))
        self.assertFalse(speakable("Варианты:\n- один\n- два"))
        self.assertFalse(speakable("1. раз\n2. два"))
        self.assertFalse(speakable("а" * 601))
        self.assertTrue(speakable("а" * 600))
        self.assertFalse(speakable("  "))

    def test_sentences(self):
        self.assertEqual(split_sentences("Раз. Два! Три?", 8), ["Раз.", "Два!", "Три?"])
        self.assertEqual(split_sentences("Раз. Два! Три?", 100), ["Раз. Два! Три?"])

    def test_join(self):
        out = join_wavs([wav_bytes(100), wav_bytes(300)])
        with wave.open(io.BytesIO(out)) as w:
            self.assertEqual(w.getnframes(), 400)
        with self.assertRaises(VoiceFail):
            join_wavs([wav_bytes(10, 22050), wav_bytes(10, 16000)])
        with self.assertRaises(VoiceFail):
            join_wavs([b"junk"])


class SpeakerTests(unittest.TestCase):
    def test_cosyvoice_profile_worker_configuration(self):
        import sys
        cfg = SimpleNamespace(data_dir=self.dir)
        section = {"engine": "cosyvoice", "command": ["piper", "--output_file", "{out}"],
                   "cosyvoice_server": [sys.executable, "-I", "cosy_serve.py", "--profile", "chosen"]}
        cfg.get = lambda name, default=None: section if name == "tts" else default
        speaker = Speaker.from_config(cfg)
        self.assertEqual(speaker.engine, "cosyvoice")
        self.assertEqual(speaker.worker.command, section["cosyvoice_server"])
        self.assertEqual(speaker.fallback, section["command"])
        with mock.patch.object(speaker.worker, "ensure", return_value=True) as load:
            self.assertTrue(speaker.warm())
            self.assertGreater(load.call_args.args[0], 300)

    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)

    def tearDown(self):
        self.t.cleanup()

    def make(self, run, **kw):
        return Speaker(["piper", "--output_file", "{out}"], "ffmpeg", self.dir / "tts", log_path=self.dir / "tts.log",
                       run=run, **kw)

    def test_speak_per_sentence_and_cleanup(self):
        seen = []
        data = self.make(engine(seen)).speak("Раз два. Три четыре!")
        self.assertTrue(data.startswith(b"OggS"))
        synth = [s for s in seen if s[0][0] == "piper"]
        self.assertEqual(len(synth), 1)  # Short sentences merged into one chunk
        self.assertEqual(synth[0][1], "Раз два. Три четыре!".encode())  # Text passed via stdin
        self.assertEqual(list((self.dir / "tts").iterdir()), [])
        log = (self.dir / "tts.log").read_text(encoding="utf-8")
        self.assertIn("ok", log)
        self.assertNotIn("Раз", log)  # Reply text is not written to the log

    def test_live_voice_returns_playable_pcm_without_transcoding(self):
        seen = []
        data = self.make(engine(seen, fail_ffmpeg=True)).speak("Привет.", wav=True)
        with wave.open(io.BytesIO(data)) as audio:
            self.assertEqual((audio.getnchannels(), audio.getnframes()), (1, 2000))
        self.assertEqual(len(seen), 1)

    def test_long_text_several_chunks(self):
        seen = []
        self.make(engine(seen)).speak(("Слово " * 30 + "конец. ") * 3)
        self.assertGreater(len([s for s in seen if s[0][0] == "piper"]), 1)

    def test_synth_fail_reason_logged(self):
        sp = self.make(engine([], fail_synth=True))
        with self.assertRaises(VoiceFail) as cm:
            sp.speak("Привет.")
        self.assertIn("model not found", str(cm.exception))
        self.assertIn("fail", (self.dir / "tts.log").read_text(encoding="utf-8"))
        self.assertEqual(list((self.dir / "tts").iterdir()), [])

    def test_ffmpeg_fail(self):
        with self.assertRaises(VoiceFail) as cm:
            self.make(engine([], fail_ffmpeg=True)).speak("Привет.")
        self.assertIn("no libopus", str(cm.exception))

    def test_cooldown_after_repeated_fails(self):
        now = [1000.0]
        sp = self.make(engine([], fail_synth=True), clock=lambda: now[0])
        for _ in range(3):
            with self.assertRaises(VoiceFail):
                sp.speak("Привет.")
        with self.assertRaises(VoiceFail) as cm:
            sp.speak("Привет.")
        self.assertIn("отключён", str(cm.exception))
        now[0] += 700
        with self.assertRaises(VoiceFail) as cm:  # Retry again (engine is still broken)
            sp.speak("Привет.")
        self.assertNotIn("отключён", str(cm.exception))

    def test_warm(self):
        self.assertTrue(self.make(engine([])).warm())
        self.assertFalse(self.make(engine([], fail_synth=True)).warm())
        self.assertIn("warm fail", (self.dir / "tts.log").read_text(encoding="utf-8"))

    def test_text_file_placeholder(self):
        seen = []
        sp = Speaker(["say", "{text_file}", "{out}"], "ffmpeg", self.dir / "tts", run=engine(seen))
        sp.speak("Привет.")
        self.assertIsNone(seen[0][1])
        self.assertTrue(seen[0][0][1].endswith(".txt"))

    def test_config_problem(self):
        def cfg(d):
            return SimpleNamespace(get=lambda k, default=None: (d if k == "tts" else
                                                                 d.get(k.split(".", 1)[1], default) if "." in k else default))
        self.assertEqual(Speaker.config_problem(cfg({})), "")
        self.assertIn("{out}", Speaker.config_problem(cfg({"command": ["x"], "ffmpeg": "f"})))
        self.assertIn("ffmpeg", Speaker.config_problem(cfg({"command": ["x", "{out}"]})))
        self.assertIn("не найдена", Speaker.config_problem(cfg({"command": ["no-such-tts-xyz", "{out}"], "ffmpeg": "no-ff-xyz"})))


class FakeTg:
    def __init__(self, fail_send=False):
        self.sent, self.fail_send = [], fail_send

    def recording(self):
        pass

    def send_voice(self, data, text):
        if self.fail_send:
            raise GatewayError("telegram sendVoice: HTTP 500")
        self.sent.append((data, text))


class ReplyByVoiceTests(unittest.TestCase):
    def app(self, speaker):
        a = App.__new__(App)
        a.speaker, a.errors = speaker, []
        a.log_error = lambda where, exc: a.errors.append((where, str(exc)))
        return a

    def speaker(self, **kw):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        return Speaker(["p", "{out}"], "ffmpeg", Path(t.name) / "w", log_path=Path(t.name) / "l.log",
                       run=engine([], **kw))

    def test_voice_ok(self):
        tg, a = FakeTg(), self.app(self.speaker())
        self.assertTrue(a.reply_by_voice(tg, Reply("Поставил на завтра.")))
        self.assertEqual(tg.sent[0][1], "Поставил на завтра.")

    def test_not_applicable(self):
        a = self.app(self.speaker())
        for r in (Reply("ок", buttons=[[("a", "b")]]), Reply("ок", files=[object()]), Reply("- а\n- б"),
                  Reply("а" * 700)):
            tg = FakeTg()
            self.assertFalse(a.reply_by_voice(tg, r))
            self.assertEqual(tg.sent, [])
        self.assertEqual(a.errors, [])
        self.assertFalse(self.app(None).reply_by_voice(FakeTg(), Reply("ок")))

    def test_synth_fail_falls_back_with_reason(self):
        a = self.app(self.speaker(fail_synth=True))
        self.assertFalse(a.reply_by_voice(FakeTg(), Reply("Привет.")))
        self.assertEqual(a.errors[0][0], "tts")
        self.assertIn("model not found", a.errors[0][1])

    def test_send_fail_falls_back(self):
        a = self.app(self.speaker())
        self.assertFalse(a.reply_by_voice(FakeTg(fail_send=True), Reply("Привет.")))
        self.assertIn("не ушло", a.errors[0][1])

    def test_text_reason_recorded(self):
        """Ответ ушёл текстом — причина без текста ответа попадает в строку тайминга (service.log)."""
        a = self.app(self.speaker())
        cases = [(Reply("ок", buttons=[[("a", "b")]]), "кнопки"), (Reply("ок", files=[object()]), "файл"),
                 (Reply("- а\n- б"), "список"), (Reply("а" * 700), "длинный ответ (700 > 600"),
                 (Reply("см. `x`"), "код")]
        for r, why in cases:
            timing = Timing(1)
            a.reply_by_voice(FakeTg(), r, timing)
            self.assertIn(why, timing.text_why)
        b = self.app(None)
        timing = Timing(1)
        b.reply_by_voice(FakeTg(), Reply("ок"), timing)
        self.assertIn("не настроена", timing.text_why)
        b._tts_off = "озвучка выключена: [tts]: программа не найдена: x"
        b.reply_by_voice(FakeTg(), Reply("ок"), timing)
        self.assertIn("программа не найдена", timing.text_why)
        c = self.app(self.speaker(fail_synth=True))
        c.reply_by_voice(FakeTg(), Reply("Привет."), timing)
        self.assertIn("сбой синтеза — синтез: код", timing.text_why)

    def test_timing_line_has_reason(self):
        from apogeus.media.voice import Timing
        t = Timing(3)
        t.text_why = "в ответе кнопки"
        self.assertIn("ответ текстом (не голосом: в ответе кнопки)", t.line())
        t.voiced = True
        self.assertNotIn("не голосом", t.line())


class BenchScriptTests(unittest.TestCase):
    def test_phrase_lines_and_failure_does_not_stop(self):
        import contextlib
        import importlib.util
        import sys
        spec = importlib.util.spec_from_file_location("tts_bench", Path(__file__).resolve().parents[1] / "tools" / "tts_bench.py")
        tb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tb)
        calls = []

        class Fake:
            command, trace = ["C:/e/piper.exe", "{out}"], None

            def warm(self):
                return True

            def speak(self, text):
                calls.append(text)
                self.trace("синтез", 0.3, "" if len(calls) != 2 else "синтез: код 1")
                if len(calls) == 2:
                    raise VoiceFail("синтез: код 1")
                self.trace("ffmpeg", 0.1, "")
                return b"x" * 4096

        buf = io.StringIO()
        with mock.patch.object(tb.Config, "load"), mock.patch.object(tb.Speaker, "config_problem", return_value=""), \
                mock.patch.object(tb.Speaker, "from_config", return_value=Fake()), \
                mock.patch.object(sys, "argv", ["tts_bench", "--home", "x"]), contextlib.redirect_stdout(buf):
            code = tb.main()
        out = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 3)
        self.assertIn("фраза 1/3: старт, ", out)
        self.assertIn("фраза 1/3: piper 0.3 с — ok", out)
        self.assertIn("фраза 1/3: ffmpeg 0.1 с — ok", out)
        self.assertIn("фраза 2/3: сбой за ", out)
        self.assertIn("итог: удачно 2 из 3 фраз", out)

    def test_cp1251_stdout_does_not_crash(self):
        """Было 18.11 (prod): stdout в cp1251, «→» после первой фразы → UnicodeEncodeError, «Замер не прошёл»."""
        import importlib.util
        import sys
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("tts_bench", root / "tools" / "tts_bench.py")
        tb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tb)

        class Fake:
            command, trace = ["C:/e/piper.exe", "{out}"], None

            def warm(self):
                return True

            def speak(self, text):
                self.trace("синтез", 0.7, "")
                self.trace("ffmpeg", 0.4, "")
                return b"x" * 17 * 1024

        raw, err = io.BytesIO(), io.BytesIO()
        out_stream = io.TextIOWrapper(raw, encoding="cp1251", errors="strict")   # Simulates a pipe on Russian Windows
        err_stream = io.TextIOWrapper(err, encoding="cp1251", errors="strict")
        with mock.patch.object(tb.Config, "load"), mock.patch.object(tb.Speaker, "config_problem", return_value=""), \
                mock.patch.object(tb.Speaker, "from_config", return_value=Fake()), \
                mock.patch.object(sys, "argv", ["tts_bench", "--home", "x"]), \
                mock.patch.object(sys, "stdout", out_stream), mock.patch.object(sys, "stderr", err_stream):
            code = tb.main()
            print("→ ✓", file=sys.stderr)   # stderr is no longer cp1251 either
            out_stream.flush()
            err_stream.flush()
        self.assertEqual(code, 0)
        text = raw.getvalue().decode("utf-8")
        self.assertIn("итог: удачно 3 из 3 фраз", text)
        self.assertNotIn("→", text)
        self.assertIn("симв -> 17 КБ за", text)
        self.assertIn("→ ✓", err.getvalue().decode("utf-8"))
        spec = importlib.util.spec_from_file_location("ttsetup_mod", root / "modules" / "system" / "ttsetup" / "module.py")
        tt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tt)
        v = tt.verdict(text)
        self.assertEqual(len(v["rows"]), 3)
        self.assertEqual(v["phrases"][0]["steps"], [("piper", 0.7), ("ffmpeg", 0.4)])
        self.assertNotIn("Замер не прошёл", tt.bench_message(v))


class TraceTests(unittest.TestCase):
    def test_each_program_run_traced(self):
        with tempfile.TemporaryDirectory() as d:
            seen = []
            sp = Speaker(["piper", "{out}"], "ffmpeg", Path(d) / "w", run=engine([]))
            sp.trace = lambda what, sec, err: seen.append((what, err))
            sp.speak("Привет.")
            self.assertEqual(seen, [("синтез", ""), ("ffmpeg", "")])
            seen.clear()
            sp = Speaker(["piper", "{out}"], "ffmpeg", Path(d) / "w", run=engine([], fail_ffmpeg=True))
            sp.trace = lambda what, sec, err: seen.append((what, err))
            with self.assertRaises(VoiceFail):
                sp.speak("Привет.")
            self.assertEqual(seen[0], ("синтез", ""))
            self.assertIn("no libopus", seen[1][1])

    def test_broken_trace_does_not_break_speech(self):
        with tempfile.TemporaryDirectory() as d:
            sp = Speaker(["piper", "{out}"], "ffmpeg", Path(d) / "w", run=engine([]))
            sp.trace = lambda *a: 1 / 0
            self.assertTrue(sp.speak("Привет.").startswith(b"OggS"))


if __name__ == "__main__":
    unittest.main()

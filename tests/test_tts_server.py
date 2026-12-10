"""Silero постоянным процессом: модель грузится один раз, при недоступности — Piper."""
import importlib.util
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from apogeus.media.tts import Speaker, VoiceFail, silero_server
from tests.test_tts import engine

REPO = Path(__file__).resolve().parent.parent
SILERO = REPO / "modules" / "system" / "ttsetup" / "silero_tts.py"

# Stub for the silero_tts.py --serve protocol: writes wav via stdlib, 'load' runs once per process.
FAKE = textwrap.dedent('''
    import json, sys, wave
    mode = sys.argv[1]
    if mode == "fatal":
        print(json.dumps({"fatal": "ModuleNotFoundError: torch"}), flush=True); sys.exit(3)
    print("warning: посторонняя строка", flush=True)
    print(json.dumps({"ready": True, "load_s": 9.5}), flush=True)
    n = 0
    for raw in sys.stdin.buffer:
        req = json.loads(raw.decode("utf-8")); n += 1
        if mode == "die" and n > 1:
            sys.exit(1)
        if mode == "error":
            print(json.dumps({"error": "RuntimeError: x"}), flush=True); continue
        with wave.open(req["out"], "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(b"\\x01\\x00" * 2000)
        print(json.dumps({"ok": True, "sec": 0.1}), flush=True)
''')


class ServerCommandTests(unittest.TestCase):
    def test_out_replaced_by_serve(self):
        cmd = ["py.exe", "silero_tts.py", "--model", "m.pt", "--speaker", "baya", "--out", "{out}"]
        self.assertEqual(silero_server(cmd), ["py.exe", "silero_tts.py", "--model", "m.pt", "--speaker", "baya", "--serve"])
        self.assertIsNone(silero_server(["my.exe", "{out}"]))  # Unrecognized script — per-phrase invocation
        self.assertIsNone(silero_server(None))


class WorkerSpeakerTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)
        self.fake = self.dir / "fake_silero.py"
        self.fake.write_text(FAKE, encoding="utf-8")
        self.speakers = []

    def tearDown(self):
        for sp in self.speakers:
            if sp.worker:
                sp.worker.close()
        self.t.cleanup()

    def make(self, mode, seen, fallback=True):
        sp = Speaker(["silero-per-call", "--out", "{out}"], "ffmpeg", self.dir / "tts", timeout_s=30,
                     log_path=self.dir / "tts.log", run=engine(seen), server=[sys.executable, str(self.fake), mode],
                     fallback=["piper", "--output_file", "{out}"] if fallback else None, load_timeout_s=30)
        sp.engine = "silero"
        self.speakers.append(sp)
        return sp

    def log(self):
        return (self.dir / "tts.log").read_text(encoding="utf-8")

    def test_model_loaded_once_and_used_for_all_phrases(self):
        seen, steps = [], []
        sp = self.make("ok", seen)
        sp.trace = lambda what, sec, err: steps.append((what, err))
        self.assertTrue(sp.warm())
        pid = sp.worker._proc.pid
        for text in ("Раз два три.", "Четыре пять.", "Шесть семь восемь девять."):
            self.assertTrue(sp.speak(text).startswith(b"OggS"))
        self.assertEqual(sp.worker._proc.pid, pid)              # Same process: model was not reloaded
        self.assertEqual([a[0][0] for a in seen], ["ffmpeg"] * 3)  # Neither Piper nor per-phrase Silero ran
        self.assertIn(("синтез", ""), steps)
        log = self.log()
        self.assertEqual(log.count("worker loaded"), 1)
        self.assertIn("warm ok", log)
        self.assertNotIn("Раз", log)
        self.assertEqual(list((self.dir / "tts").iterdir()), [])

    def test_worker_not_starting_falls_back_to_piper(self):
        seen, steps = [], []
        sp = self.make("fatal", seen)
        self.assertFalse(sp.warm())
        sp.trace = lambda what, sec, err: steps.append(what)
        self.assertTrue(sp.speak("Привет.").startswith(b"OggS"))
        self.assertEqual([a[0][0] for a in seen], ["piper", "ffmpeg"])
        self.assertEqual(steps, ["piper", "ffmpeg"])            # Benchmark accurately reports that Piper ran
        self.assertIn("worker fail работник не поднялся: ModuleNotFoundError: torch", self.log())
        seen.clear()
        sp.speak("Ещё.")                                          # During cooldown, worker restart is not retried
        self.assertEqual(self.log().count("worker fail"), 1)

    def test_worker_dies_midway_whole_reply_by_piper(self):
        seen = []
        sp = self.make("die", seen)
        self.assertTrue(sp.warm())
        sp.speak("Первая фраза здесь.")                            # Second request kills the worker process
        self.assertEqual([a[0][0] for a in seen], ["piper", "ffmpeg"])
        self.assertIn("ответ запасным движком", self.log())
        seen.clear()
        sp.speak("Снова.")                                         # Spawned a fresh worker
        self.assertEqual([a[0][0] for a in seen], ["ffmpeg"])
        self.assertEqual(self.log().count("worker loaded"), 2)

    def test_phrase_error_keeps_process(self):
        seen = []
        sp = self.make("error", seen)
        self.assertFalse(sp.warm())                               # Warmup phrase was not synthesized
        self.assertTrue(sp.worker.alive())
        sp.speak("Текст.")
        self.assertEqual([a[0][0] for a in seen], ["piper", "ffmpeg"])

    def test_no_piper_uses_per_call_command(self):
        seen = []
        sp = self.make("fatal", seen, fallback=False)
        sp.speak("Привет.")
        self.assertEqual([a[0][0] for a in seen], ["silero-per-call", "ffmpeg"])

    @unittest.skipIf(importlib.util.find_spec("torch"), "torch установлен: проверка рассчитана на окружение без него")
    def test_real_script_without_torch_reports_fatal(self):
        seen = []
        sp = Speaker(["x", "--out", "{out}"], "ffmpeg", self.dir / "tts", log_path=self.dir / "tts.log", run=engine(seen),
                     server=[sys.executable, str(SILERO), "--model", "m.pt", "--speaker", "baya", "--serve"],
                     fallback=["piper", "{out}"], load_timeout_s=60)
        self.speakers.append(sp)
        sp.speak("Привет.")
        self.assertIn("работник не поднялся: ModuleNotFoundError", self.log())
        self.assertEqual([a[0][0] for a in seen], ["piper", "ffmpeg"])


class BenchMessageTests(unittest.TestCase):
    def test_worker_down_says_return_piper(self):
        spec = importlib.util.spec_from_file_location("ttsetup_mod_srv", REPO / "modules" / "system" / "ttsetup" / "module.py")
        tt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tt)
        log = ("прогрев: сбой 1.4 с\nфраза 1/3: старт, 59 симв\nфраза 1/3: piper 0.9 с — ok\nфраза 1/3: ffmpeg 0.3 с — ok\n"
               "  59 симв -> 17 КБ за 1.2 с\nитог: удачно 1 из 3 фраз\n")
        text = tt.bench_message(tt.verdict(log), voice="baya")
        self.assertIn("(piper 0.9 с", text)
        self.assertIn("Silero сбоит, лучше вернуть Piper.", text)
        self.assertEqual(text.count("\n"), 4)   # Still a single message: header, warmup, phrase, score, verdict


class FromConfigTests(unittest.TestCase):
    def test_silero_gets_server_and_piper_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            py, script = d / "python.exe", d / "silero_tts.py"
            py.write_bytes(b"")
            script.write_text("", encoding="utf-8")
            section = {"command": ["piper.exe", "--output_file", "{out}"], "ffmpeg": "ffmpeg", "engine": "silero",
                       "voice": "aidar", "silero_command": [str(py), str(script), "--speaker", "{voice}", "--out", "{out}"]}

            class Cfg:
                data_dir = d

                def get(self, key, default=None):
                    return section if key == "tts" else section.get(key.split(".", 1)[1], default)

            sp = Speaker.from_config(Cfg())
            self.assertEqual(sp.engine, "silero")
            self.assertEqual(sp.worker.command, [str(py), str(script), "--speaker", "aidar", "--serve"])
            self.assertEqual(sp.fallback, ["piper.exe", "--output_file", "{out}"])
            section["engine"] = "piper"
            sp = Speaker.from_config(Cfg())
            self.assertIsNone(sp.worker)


if __name__ == "__main__":
    unittest.main()

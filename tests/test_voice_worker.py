"""Постоянный работник распознавания: модель грузится один раз, сбой работника — откат на команду."""
import sys
import tempfile
import unittest
from pathlib import Path

from apogeus.media.voice import Transcriber, VoiceError
from tests.test_voice import fake_run

FAKE = r'''
import json, sys, os
print(json.dumps({"ready": True, "load_s": 0.1}), flush=True)
n = 0
for line in sys.stdin:
    n += 1
    f = json.loads(line)["file"]
    mode = os.environ.get("FAKE_MODE", "")
    if mode == "die" and n == 2:
        sys.exit(1)
    if mode == "err":
        print(json.dumps({"error": "boom"}), flush=True)
    else:
        print("предупреждение библиотеки", flush=True)
        print(json.dumps({"text": "запрос %d" % n}), flush=True)
'''


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.dir = Path(self.t.name)
        (self.dir / "fake.py").write_text(FAKE, encoding="utf-8")
        self.made = []

    def tearDown(self):
        for tr in self.made:
            tr.close()
        self.t.cleanup()

    def make(self, **kw):
        tr = Transcriber(["whisper", "{file}"], self.dir / "voice", log_path=self.dir / "voice.log",
                         server=[sys.executable, str(self.dir / "fake.py")], load_timeout_s=30, timeout_s=30, **kw)
        self.made.append(tr)
        return tr

    def log(self):
        return (self.dir / "voice.log").read_text(encoding="utf-8")

    def test_model_loaded_once_between_messages(self):
        seen = []
        tr = self.make(run=fake_run(seen=seen))
        self.assertEqual(tr.transcribe(b"A"), "запрос 1")
        self.assertEqual(tr.transcribe(b"B"), "запрос 2")  # Same process: counter increments
        self.assertEqual(seen, [])  # One-shot command was not invoked
        self.assertEqual(self.log().count("worker loaded"), 1)
        self.assertEqual(list((self.dir / "voice").iterdir()), [])

    def test_warm_loads_before_first_message(self):
        tr = self.make()
        tr.warm()
        self.assertIn("worker ready", self.log())
        tr.transcribe(b"A")
        self.assertNotIn("worker loaded", self.log())  # Model is already loaded before the first voice message

    def test_error_falls_back_to_command(self):
        import os
        os.environ["FAKE_MODE"] = "err"
        self.addCleanup(os.environ.pop, "FAKE_MODE", None)
        seen = []
        self.assertEqual(self.make(run=fake_run(seen=seen)).transcribe(b"A"), "привет мир")
        self.assertEqual(len(seen), 1)
        self.assertIn("worker fail", self.log())

    def test_dead_worker_restarts(self):
        import os
        os.environ["FAKE_MODE"] = "die"
        self.addCleanup(os.environ.pop, "FAKE_MODE", None)
        tr = self.make(run=fake_run())
        self.assertEqual(tr.transcribe(b"A"), "запрос 1")
        self.assertEqual(tr.transcribe(b"B"), "привет мир")  # Worker died -> fallback command ran so the voice message is not lost
        os.environ.pop("FAKE_MODE")
        self.assertEqual(tr.transcribe(b"C"), "запрос 1")  # Spawned a new worker
        self.assertEqual(self.log().count("worker loaded"), 2)

    def test_broken_server_falls_back(self):
        tr = Transcriber(["whisper", "{file}"], self.dir / "voice", log_path=self.dir / "voice.log",
                         server=[str(self.dir / "нет.exe")], run=fake_run())
        self.assertEqual(tr.transcribe(b"A"), "привет мир")
        self.assertIn("worker fail", self.log())


if __name__ == "__main__":
    unittest.main()

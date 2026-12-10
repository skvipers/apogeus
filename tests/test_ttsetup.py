"""Модуль ttsetup: ничего не скачивается и не пишется до «да»; шаги, запись [tts], вердикт замера."""
import io
import json
import tempfile
import time
import tomllib
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from apogeus.app import App
from test_folders import Scripted, quiet_home

import importlib.util

_spec = importlib.util.spec_from_file_location("ttsetup_mod", Path(__file__).resolve().parents[1] / "modules" / "system" / "ttsetup" / "module.py")
tt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tt)


def make_zip(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


def fake_proc(out: str, code: int):
    """Popen замера: построчный stdout (байты) и код выхода."""
    p = mock.Mock()
    p.stdout = [ln.encode("utf-8") + b"\n" for ln in out.splitlines()]
    p.wait.return_value = code
    return p


BENCH_OUT = ("прогрев: ok 2.0 с\n  62 симв → 20 КБ за 1.2 с\n  80 симв → 26 КБ за 1.6 с\n 105 симв → 33 КБ за 2.1 с\n")


class Pure(unittest.TestCase):
    def test_verdict_fast_ok(self):
        v = tt.verdict(BENCH_OUT)
        self.assertTrue(v["ok"])
        self.assertEqual(len(v["rows"]), 3)
        self.assertIn("годится", tt.bench_message(v))
        self.assertIn("1.2 с", tt.bench_message(v))

    def test_verdict_slow_suggests_silero(self):
        v = tt.verdict("прогрев: ok 9.0 с\n 100 симв → 30 КБ за 8.0 с\n")
        self.assertFalse(v["ok"])
        self.assertIn("/ttsetup silero", tt.bench_message(v))

    def test_verdict_warm_fail_or_empty(self):
        self.assertFalse(tt.verdict("прогрев: сбой 1.0 с\n 100 симв → 30 КБ за 1.0 с\n")["ok"])
        self.assertIn("не получился", tt.bench_message(tt.verdict("мусор")))

    def test_procout_console_codepages(self):
        from apogeus.runtime import procout
        from apogeus.media import tts, voice
        s = "Не удается найти указанный файл: ru_RU-irina-medium.onnx"
        for enc in ("utf-8", "cp866", "cp1251"):
            for pages in (["cp866", "cp1251"], ["cp1251", "cp866"]):
                self.assertEqual(procout.decode(s.encode(enc), pages), s, (enc, pages))
        self.assertEqual(procout.decode(b"plain ascii"), "plain ascii")
        self.assertEqual(procout.decode(None), "")
        err = ("строка 1\n" + s + "\n\n").encode("cp866")
        self.assertEqual(tts._tail(err), s[:tts.STDERR_TAIL])
        self.assertEqual(voice._tail(err), s[:voice.STDERR_TAIL])

    def test_speaker_failure_reason_readable(self):
        """Сбой Piper со stderr в cp866 → причина в VoiceFail (и дальше в service.log/tts.log) читаемая."""
        from apogeus.media import tts
        with tempfile.TemporaryDirectory() as d:
            proc = mock.Mock(returncode=1, stderr="Отказано в доступе.".encode("cp866"), stdout=b"")
            sp = tts.Speaker(["piper", "--output_file", "{out}"], "ffmpeg", Path(d), run=lambda *a, **k: proc)
            seen = []
            sp.trace = lambda what, sec, err: seen.append(err)
            with self.assertRaises(tts.VoiceFail) as cm:
                sp.speak("Привет.")
        self.assertIn("Отказано в доступе.", str(cm.exception))
        self.assertNotIn("�", seen[0])

    def test_zip_slip_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(tt.SetupError):
                tt.safe_extract(make_zip({"../evil.txt": "x"}), Path(d) / "x")
            self.assertFalse((Path(d) / "evil.txt").exists())

    def test_not_a_zip(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaises(tt.SetupError):
            tt.safe_extract(b"<html>404</html>", Path(d))

    def test_section_is_valid_toml_with_out(self):
        s = tt.tts_section(Path("C:/p/piper.exe"), Path("C:/v/ru.onnx"), Path("C:/f/ffmpeg.exe"))
        t = tomllib.loads(s)["tts"]
        self.assertIn("{out}", t["command"])
        self.assertEqual(t["command"][:3], ["C:/p/piper.exe", "-m", "C:/v/ru.onnx"])
        self.assertEqual(t["ffmpeg"], "C:/f/ffmpeg.exe")


class ModuleFlow(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(quiet_home(Path(self._t.name) / "home"))
        self.mdir = self.home / "data" / "modules" / "ttsetup"
        self.conf = self.home / "config" / "apogeus.toml"

    def tearDown(self):
        self._t.cleanup()

    def app(self):
        a = App(self.home, provider=Scripted(["ok"]), send=lambda t: None)
        a.assistant.render = False
        return a

    def yes(self, a, r):
        return a.assistant.handle(f"/yes {r.buttons[0][0][1].split(':')[2]}")

    def test_status_offers_first_step(self):
        r = self.app().assistant.handle_full("/ttsetup")
        self.assertIn("· движок Piper", r.text)
        self.assertEqual(r.buttons[0][0][0], "Скачать")
        self.assertIn("/ttsetup get piper", r.text)

    def test_nothing_downloaded_before_yes(self):
        a = self.app()
        with mock.patch.object(a.registry.gateway, "request") as req:
            r = a.assistant.handle_full("/ttsetup get piper")
            req.assert_not_called()
        self.assertEqual([b[0] for b in r.buttons[0]], ["Скачать", "Всегда", "Отмена"])
        self.assertFalse((self.mdir / "engine").exists())

    def test_get_piper_extracts_after_yes(self):
        a = self.app()
        r = a.assistant.handle_full("/ttsetup get piper")
        data = make_zip({"piper/piper.exe": b"MZ" + b"0" * 200, "piper/espeak-ng-data/x": "1"})
        with mock.patch.object(a.registry.gateway, "request", return_value=(200, data)) as req:
            out = self.yes(a, r)
        self.assertEqual(req.call_args[0][0], "module.ttsetup")
        self.assertIn("Готово", out)
        self.assertIn("/ttsetup get voice", out)
        self.assertTrue((self.mdir / "engine" / "piper" / "piper" / "piper.exe").exists())
        self.assertIn("sha256=", (self.mdir / "ttsetup.log").read_text(encoding="utf-8"))

    def test_html_instead_of_zip_is_refused(self):
        a = self.app()
        r = a.assistant.handle_full("/ttsetup get ffmpeg")
        with mock.patch.object(a.registry.gateway, "request", return_value=(200, b"<html>" + b"x" * 300)):
            out = self.yes(a, r)
        self.assertIn("не архив", out)
        self.assertFalse((self.mdir / "engine" / "ffmpeg" / "bin").exists())

    def test_http_error_reported(self):
        a = self.app()
        r = a.assistant.handle_full("/ttsetup get voice")
        with mock.patch.object(a.registry.gateway, "request", return_value=(404, b"x" * 300)):
            out = self.yes(a, r)
        self.assertIn("404", out)

    def test_voice_needs_valid_json(self):
        a = self.app()
        r = a.assistant.handle_full("/ttsetup get voice")
        with mock.patch.object(a.registry.gateway, "request", side_effect=[(200, b"o" * 500), (200, b"not json" * 20)]):
            out = self.yes(a, r)
        self.assertIn("не разобралось", out)
        self.assertFalse((self.mdir / "engine" / "voice" / tt.VOICE_NAME).exists())

    def install_all(self):
        e = self.mdir / "engine"
        (e / "piper").mkdir(parents=True)
        (e / "piper" / "piper.exe").write_bytes(b"x")
        (e / "voice").mkdir()
        (e / "voice" / tt.VOICE_NAME).write_bytes(b"x")
        (e / "voice" / (tt.VOICE_NAME + ".json")).write_text("{}", encoding="utf-8")
        (e / "ffmpeg" / "bin").mkdir(parents=True)
        (e / "ffmpeg" / "bin" / "ffmpeg.exe").write_bytes(b"x")

    def test_config_asks_then_appends_with_backup(self):
        self.install_all()
        self.conf.parent.mkdir(parents=True, exist_ok=True)
        self.conf.write_text('[telegram]\nenabled = true\n', encoding="utf-8")
        a = self.app()
        r = a.assistant.handle_full("/ttsetup config")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), '[telegram]\nenabled = true\n')  # Untouched before confirmation
        out = self.yes(a, r)
        self.assertIn("перезапусти", out)
        t = tomllib.loads(self.conf.read_text(encoding="utf-8"))
        self.assertTrue(t["telegram"]["enabled"])
        self.assertIn("{out}", t["tts"]["command"])
        self.assertTrue(self.conf.with_suffix(".toml.bak").exists())

    def test_config_not_overwritten_if_tts_exists(self):
        self.install_all()
        self.conf.parent.mkdir(parents=True, exist_ok=True)
        self.conf.write_text('[tts]\ncommand = ["x", "{out}"]\n', encoding="utf-8")
        a = self.app()
        r = a.assistant.handle_full("/ttsetup config")
        out = self.yes(a, r)
        self.assertIn("уже есть", out)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), '[tts]\ncommand = ["x", "{out}"]\n')

    def test_config_refused_without_parts(self):
        a = self.app()
        r = a.assistant.handle_full("/ttsetup config")
        self.assertIn("Сначала нужны все три", self.yes(a, r))
        self.assertFalse(self.conf.exists())

    def test_bench_requires_config_then_reports(self):
        a = self.app()
        self.assertIn("ещё нет", a.assistant.handle("/ttsetup bench"))
        self.install_all()
        self.conf.parent.mkdir(parents=True, exist_ok=True)
        self.conf.write_text('[tts]\ncommand = ["x", "{out}"]\nffmpeg = "y"\n', encoding="utf-8")
        r = a.assistant.handle_full("/ttsetup bench")
        with mock.patch("subprocess.Popen") as popen:
            popen.assert_not_called()
            popen.return_value = fake_proc(BENCH_OUT, 0)
            out = self.yes(a, r)
            self.assertIn("Итог пришлю отдельным сообщением", out)   # Confirmation reply is a single line
            self.assertNotIn("Сделано", out)
            reply = a.outbox.get(timeout=5)                          # Result arrives as a separate message via outbox
        self.assertIn("годится", reply.text)
        self.assertIn("2.1 с", reply.text)
        self.assertEqual(reply.files, [])
        log = self.wait_log("итог передан на отправку")
        self.assertIn("ttsetup bench: старт", log)
        self.assertIn("ttsetup bench: прогрев: ok", log)
        self.assertIn("ttsetup bench: итог за ", log)

    def bench_ready(self):
        self.install_all()
        self.conf.parent.mkdir(parents=True, exist_ok=True)
        self.conf.write_text('[tts]\ncommand = ["x", "{out}"]\nffmpeg = "y"\n', encoding="utf-8")
        return self.app()

    def wait_log(self, needle: str) -> str:
        p = self.home / "data" / "logs" / "service.log"
        for _ in range(100):
            text = p.read_text(encoding="utf-8") if p.exists() else ""
            if needle in text:
                return text
            time.sleep(0.05)
        self.fail(f"в service.log нет «{needle}»: {text}")

    def test_bench_phrase_failure_logged_and_reported(self):
        a = self.bench_ready()
        r = a.assistant.handle_full("/ttsetup bench")
        out = ("прогрев: ok 1.0 с\nфраза 1/3: старт, 59 симв\nфраза 1/3: piper 0.4 с — ok\nфраза 1/3: ffmpeg 0.1 с — ok\n"
               "  59 симв → 17 КБ за 0.5 с\nфраза 2/3: старт, 79 симв\n"
               "фраза 2/3: piper 0.2 с — сбой: синтез: код 1 — no voice\n"
               "фраза 2/3: сбой за 0.2 с — синтез: код 1 — no voice\nитог: удачно 1 из 3 фраз\n")
        with mock.patch("subprocess.Popen", return_value=fake_proc(out, 0)):
            self.yes(a, r)
            reply = a.outbox.get(timeout=5)
        self.assertIn("Фраза 1 (59 симв.): 0.5 с (piper 0.4 с, ffmpeg 0.1 с).", reply.text)
        self.assertIn("Фраза 2 (79 симв.): не озвучилась за 0.2 с, синтез: код 1 — no voice.", reply.text)
        self.assertNotIn("годится", reply.text)
        log = self.wait_log("итог передан")
        self.assertIn("фраза 2/3: сбой за 0.2 с — синтез: код 1 — no voice", log)
        self.assertIn("сбоев 1", log)

    def test_bench_all_failed_console_encoding_readable(self):
        """Все фразы упали, причина в кодировке консоли: одно сообщение с причиной по каждой фразе, без «�»."""
        a = self.bench_ready()
        r = a.assistant.handle_full("/ttsetup bench")
        reason = "синтез: код 1 — Не удается найти указанный файл."
        lines = [b"\xd0\xbf\xd1\x80\xd0\xbe\xd0\xb3\xd1\x80\xd0\xb5\xd0\xb2: ok 0.5 \xd1\x81\n"]   # Warmup ok line in UTF-8
        for i, n in enumerate((57, 79, 104), 1):
            lines.append(f"фраза {i}/3: старт, {n} симв\n".encode("utf-8"))
            enc = "cp1251" if i == 2 else "utf-8"     # Line emitted in console encoding instead of UTF-8
            lines.append(f"фраза {i}/3: сбой за 0.3 с — {reason}\n".encode(enc))
        lines.append("итог: удачно 0 из 3 фраз\n".encode("utf-8"))
        p = mock.Mock()
        p.stdout, p.wait.return_value = lines, 1
        with mock.patch("subprocess.Popen", return_value=p):
            self.yes(a, r)
            reply = a.outbox.get(timeout=5)
        self.assertNotIn("�", reply.text)
        self.assertNotIn("Замер не прошёл", reply.text)
        for i, n in enumerate((57, 79, 104), 1):
            self.assertIn(f"Фраза {i} ({n} симв.): не озвучилась за 0.3 с, синтез: код 1 — Не удается найти "
                          "указанный файл.", reply.text)
        self.assertIn("не работает", reply.text)
        log = self.wait_log("итог передан")
        self.assertNotIn("�", log)
        self.assertIn("ttsetup bench: прогрев: ok 0.5 с", log)
        self.assertIn(f"фраза 1/3: сбой за 0.3 с — {reason}", log)

    def test_bench_crash_reason_logged(self):
        a = self.bench_ready()
        r = a.assistant.handle_full("/ttsetup bench")
        with mock.patch("subprocess.Popen", return_value=fake_proc("[tts]: программа не найдена: x\n", 1)):
            self.yes(a, r)
            reply = a.outbox.get(timeout=5)
        self.assertIn("Замер не прошёл: [tts]: программа не найдена", reply.text)
        self.assertIn("ttsetup bench: сбой: код 1: [tts]: программа не найдена", self.wait_log("итог передан"))

    def test_bench_not_started_twice(self):
        a = self.bench_ready()
        gate = __import__("threading").Event()
        proc = fake_proc(BENCH_OUT, 0)
        lines = iter(proc.stdout)
        proc.stdout = (gate.wait(5) and ln for ln in lines)   # First benchmark hangs until released
        with mock.patch("subprocess.Popen", return_value=proc):
            self.yes(a, a.assistant.handle_full("/ttsetup bench"))
            second = self.yes(a, a.assistant.handle_full("/ttsetup bench"))
            gate.set()
            a.outbox.get(timeout=5)
        self.assertIn("уже идёт", second)

    def test_silero_needs_piper_first(self):
        r = self.app().assistant.handle_full("/ttsetup silero")
        self.assertIn("Сначала нужен Piper", r.text)
        self.assertEqual(r.buttons[0][0][0], "К установке Piper")


class SileroFlow(unittest.TestCase):
    PIPER = '[tts]\ncommand = ["x", "{out}"]\nffmpeg = "y"\ntimeout_s = 60\n\n[other]\nk = 1\n'
    app, yes, tearDown = ModuleFlow.app, ModuleFlow.yes, ModuleFlow.tearDown

    def setUp(self):
        ModuleFlow.setUp(self)
        self.conf.parent.mkdir(parents=True, exist_ok=True)
        self.conf.write_text(self.PIPER, encoding="utf-8")
        self.sdir = self.mdir / "engine" / "silero"

    def step(self, a, cmd):
        """Вопрос шага → «да» → итог из outbox (фоновый поток)."""
        r = a.assistant.handle_full(cmd)
        labels = {"venv": "Создать", "pkgs": "Поставить", "model": "Скачать", "config": "Включить"}
        self.assertEqual(r.buttons[0][0][0], labels[cmd.split()[-1]], r.text)
        out = self.yes(a, r)
        self.assertIn("итог пришлю отдельным сообщением", out)
        return self.report(a)

    @staticmethod
    def report(a):
        rep = a.outbox.get(timeout=5)
        rep.buttons = list(getattr(rep, "cmd_buttons", []))   # Command buttons; attached by the main loop in Telegram
        return rep

    def service_log(self):
        p = self.home / "data" / "logs" / "service.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def with_venv(self):
        py = self.sdir / "venv" / ("Scripts/python.exe" if __import__("os").name == "nt" else "bin/python")
        py.parent.mkdir(parents=True)
        py.write_bytes(b"py")
        (self.sdir / "packages.ok").write_text("x", encoding="utf-8")

    def fake_run(self, args, **kw):
        if args[2:3] and args[2].endswith("silero_fetch.py"):       # Simulated venv download: creates .part file
            Path(args[4]).write_bytes(b"PK" + b"0" * 500)
        if "venv" in args:
            py = Path(args[-1]) / ("Scripts/python.exe" if __import__("os").name == "nt" else "bin/python")
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_bytes(b"py")
        self.calls.append(args)
        return mock.Mock(returncode=0, stdout=b"", stderr=b"")

    def test_full_flow_each_step_asks_then_rollback(self):
        a, self.calls = self.app(), []
        r = a.assistant.handle_full("/ttsetup silero")
        self.assertIn("· окружение Python", r.text)
        self.assertEqual(r.buttons[0][0][0], "Создать окружение")
        with mock.patch("subprocess.run") as run:          # Nothing runs before confirmation
            a.assistant.handle_full("/ttsetup silero venv")
            run.assert_not_called()
        self.assertFalse(self.sdir.exists())
        with mock.patch("subprocess.run", side_effect=self.fake_run):
            rep = self.step(a, "/ttsetup silero venv")
            self.assertIn("Готово: окружение Python", rep.text)
            self.assertEqual(rep.buttons, [("/ttsetup silero pkgs", "Поставить пакеты")])
            q = a.assistant.handle_full("/ttsetup silero pkgs")
            self.assertIn("мимо шлюза", q.text)
            rep = self.step(a, "/ttsetup silero pkgs")
        self.assertIn("torch", self.calls[1])
        self.assertIn("--index-url", self.calls[1])
        self.assertEqual(rep.buttons[0][0], "/ttsetup silero model")
        q = a.assistant.handle_full("/ttsetup silero model")
        self.assertIn("models.silero.ai мимо шлюза", q.text)
        self.calls = []
        with mock.patch("subprocess.run", side_effect=self.fake_run), \
                mock.patch.object(a.registry.gateway, "request") as req:
            rep = self.step(a, "/ttsetup silero model")
        req.assert_not_called()                                          # Gateway is not involved
        fetch = self.calls[0]
        self.assertTrue(fetch[0].endswith("python.exe" if __import__("os").name == "nt" else "python"))
        self.assertTrue(fetch[2].endswith("silero_fetch.py"))
        self.assertIn("models.silero.ai", fetch[3])
        self.assertEqual(rep.buttons, [("/ttsetup silero config", "Включить Silero")])
        self.assertTrue((self.sdir / "model" / "v4_ru.pt").is_file())
        self.assertFalse((self.sdir / "model" / "v4_ru.pt.part").exists())
        self.assertIn("ttsetup silero model: скачано", self.service_log())
        rep = self.step(a, "/ttsetup silero config")
        self.assertEqual(rep.buttons, [("/ttsetup bench", "Замерить")])
        t = tomllib.loads(self.conf.read_text(encoding="utf-8"))
        self.assertEqual((t["tts"]["engine"], t["tts"]["voice"]), ("silero", "baya"))
        self.assertEqual(t["tts"]["command"], ["x", "{out}"])            # Piper stays configured as fallback
        self.assertIn("{voice}", t["tts"]["silero_command"])
        self.assertEqual(t["other"], {"k": 1})
        self.assertTrue((self.sdir / "silero_tts.py").is_file())
        self.assertTrue(self.conf.with_suffix(".toml.bak").exists())
        # Benchmark: same tts_bench flow as Piper, plus engine-choice buttons
        r = a.assistant.handle_full("/ttsetup bench")
        self.assertIn("Запущу Silero", r.text)
        out = BENCH_OUT.replace("прогрев: ok 2.0 с\n", "прогрев: ok 2.0 с\nфраза 1/3: старт, 62 симв\n"
                                "фраза 1/3: silero 1.0 с — ok\nфраза 1/3: ffmpeg 0.2 с — ok\n")
        with mock.patch("subprocess.Popen", return_value=fake_proc(out, 0)):
            self.yes(a, r)
            rep = self.report(a)
        self.assertIn("Замер Silero, голос Baya.", rep.text)
        self.assertIn("Фраза 1 (62 симв.): 1.2 с (silero 1.0 с, ffmpeg 0.2 с).", rep.text)
        self.assertEqual(rep.buttons, tt.SILERO_BUTTONS)
        self.assertIn("Оставил Silero", a.assistant.handle("/ttsetup keep"))
        # Voice stored as a string in config
        self.yes(a, a.assistant.handle_full("/ttsetup voice aidar"))
        self.assertEqual(tomllib.loads(self.conf.read_text(encoding="utf-8"))["tts"]["voice"], "aidar")
        # Rollback: requires confirmation, removes folder, sets engine = piper
        r = a.assistant.handle_full("/ttsetup piper")
        self.assertTrue(self.sdir.exists())
        self.assertIn("Вернул Piper", self.yes(a, r))
        self.assertFalse(self.sdir.exists())
        t = tomllib.loads(self.conf.read_text(encoding="utf-8"))["tts"]
        self.assertEqual(t["engine"], "piper")
        self.assertNotIn("silero_command", t)
        self.assertEqual(t["command"], ["x", "{out}"])

    def test_pip_failure_offers_retry(self):
        a = self.app()
        (self.sdir / "venv" / ("Scripts" if __import__("os").name == "nt" else "bin")).mkdir(parents=True)
        tt_py = self.sdir / "venv" / ("Scripts/python.exe" if __import__("os").name == "nt" else "bin/python")
        tt_py.write_bytes(b"py")
        fail = mock.Mock(returncode=1, stdout=b"", stderr=b"ERROR: No matching distribution found for torch\n")
        with mock.patch("subprocess.run", return_value=fail):
            rep = self.step(a, "/ttsetup silero pkgs")
        self.assertIn("Не вышло: пакеты torch и numpy, код 1 — ERROR: No matching distribution", rep.text)
        self.assertEqual(rep.buttons, [("/ttsetup silero pkgs", "Повторить")])
        self.assertFalse((self.sdir / "packages.ok").exists())

    def test_model_download_failure_logged_with_url(self):
        a = self.app()
        self.with_venv()
        fail = mock.Mock(returncode=2, stdout=b"",
                         stderr="сбой: HTTPError: HTTP Error 403: Forbidden\n".encode("utf-8"))
        with mock.patch("subprocess.run", return_value=fail):
            rep = self.step(a, "/ttsetup silero model")
        self.assertIn("Не вышло: модель Silero v4, код 2 — сбой: HTTPError: HTTP Error 403: Forbidden", rep.text)
        self.assertIn("logs/service.log", rep.text)
        self.assertEqual(rep.buttons, [("/ttsetup silero model", "Повторить")])
        log = self.service_log()
        self.assertIn("ttsetup silero model: сбой за", log)
        self.assertIn("HTTP Error 403: Forbidden; адрес https://models.silero.ai/models/tts/ru/v4_ru.pt", log)
        self.assertFalse((self.sdir / "model" / "v4_ru.pt").exists())

    def test_model_not_zip_rejected(self):
        a = self.app()
        self.with_venv()

        def html(args, **kw):
            Path(args[4]).write_bytes(b"<html>" + b"x" * 500)
            return mock.Mock(returncode=0, stdout=b"ok\n", stderr=b"")
        with mock.patch("subprocess.run", side_effect=html):
            rep = self.step(a, "/ttsetup silero model")
        self.assertIn("скачался не файл модели", rep.text)
        self.assertFalse((self.sdir / "model" / "v4_ru.pt").exists())
        self.assertFalse((self.sdir / "model" / "v4_ru.pt.part").exists())
        self.assertIn("скачался не файл модели (возможно, адрес переехал); адрес https://", self.service_log())

    def test_fetch_script_reports_bad_args(self):
        import subprocess
        import sys
        p = subprocess.run([sys.executable, "-I", str(tt.SILERO_FETCH), "http://x", "y"], capture_output=True, timeout=30)
        self.assertEqual(p.returncode, 2)
        self.assertIn("сбой: ArgumentError", p.stderr.decode("utf-8"))

    def test_step_order_enforced(self):
        r = self.app().assistant.handle_full("/ttsetup silero config")
        self.assertIn("Сначала окружение Python", r.text)


class EnginePick(unittest.TestCase):
    def test_piper_default_and_silero_switch(self):
        from apogeus.media.tts import pick_engine
        with tempfile.TemporaryDirectory() as d:
            py, sc = Path(d) / "python.exe", Path(d) / "silero_tts.py"
            py.write_bytes(b"x"), sc.write_text("x")
            sec = {"command": ["piper", "{out}"], "ffmpeg": "f"}
            self.assertEqual(pick_engine(sec)[:2], ("piper", ["piper", "{out}"]))
            sec.update(engine="silero", voice="aidar", silero_command=[str(py), str(sc), "--speaker", "{voice}", "--out", "{out}"])
            name, cmd, note = pick_engine(sec)
            self.assertEqual((name, note), ("silero", ""))
            self.assertIn("aidar", cmd)
            sc.unlink()                                   # Silero removed -> falls back to Piper with a notice
            name, cmd, note = pick_engine(sec)
            self.assertEqual((name, cmd), ("piper", ["piper", "{out}"]))
            self.assertIn("silero_tts.py", note)
            sec["voice"] = "irina"
            self.assertIn("голос", pick_engine(sec)[2])

    def test_set_tts_keys_keeps_rest(self):
        new = tt.set_tts_keys('a = 1\n[tts]\ncommand = ["x"]\nvoice = "baya"\n\n[z]\nq = 2\n',
                              {"engine": '"silero"', "voice": '"aidar"'})
        t = tomllib.loads(new)
        self.assertEqual(t["tts"], {"command": ["x"], "voice": "aidar", "engine": "silero"})
        self.assertEqual((t["a"], t["z"]), (1, {"q": 2}))
        self.assertNotIn("voice", tomllib.loads(tt.set_tts_keys(new, {"voice": None}))["tts"])


if __name__ == "__main__":
    unittest.main()

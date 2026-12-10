"""Модуль cosyvoice: ничего не запускается до «да»; вердикт железа; замер рядом с Silero — одно сообщение."""
import contextlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apogeus.app import App
from test_folders import Scripted, quiet_home

_COSY_PATH = Path(__file__).resolve().parents[1] / "modules" / "installed" / "cosyvoice" / "module.py"
if _COSY_PATH.is_file():
    _spec = importlib.util.spec_from_file_location("cosy_mod", _COSY_PATH)
    cv = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(cv)
else:
    cv = None


def setUpModule():
    if cv is None:
        raise unittest.SkipTest("private module cosyvoice is not present")

SMI_OK = "NVIDIA GeForce RTX 3060, 12288, 11264\n"
SMI_SMALL = "NVIDIA GeForce GTX 1050 Ti, 4096, 3900\n"
SMI_4050 = "NVIDIA GeForce RTX 4050 Laptop GPU, 6141, 5420\n"
SILERO_CMD = ('[tts]\nengine = "silero"\nvoice = "baya"\nsilero_command = ["py", "silero_tts.py", "--model", "m.pt", '
              '"--speaker", "{voice}", "--out", "{out}"]\n')


def proc(out: str = "", code: int = 0, err: bytes = b""):
    return mock.Mock(returncode=code, stdout=out.encode("utf-8"), stderr=err)


class Pure(unittest.TestCase):
    def test_clean_env_keeps_what_nvidia_smi_needs(self):
        # Without PROGRAMFILES, nvidia-smi exits 255 'Failed to initialize NVML' (regression #91)
        fake = {"ProgramFiles": "C:\\Program Files", "ProgramW6432": "C:\\Program Files", "SystemRoot": "C:\\WINDOWS",
                "TELEGRAM_TOKEN": "x", "ANTHROPIC_API_KEY": "y"}
        with mock.patch.dict(cv.os.environ, fake, clear=True):
            from apogeus.modsystem.api import ModuleAPI
            env = {k.upper(): v for k, v in ModuleAPI.child_env().items()}  # On Windows os.environ stores keys in uppercase
        self.assertEqual(env.get("PROGRAMFILES"), "C:\\Program Files")
        self.assertIn("PROGRAMW6432", env)
        self.assertNotIn("TELEGRAM_TOKEN", env)
        self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_parse_gpus(self):
        g = cv.parse_gpus(SMI_OK + "мусор\n")
        self.assertEqual(g, [{"name": "RTX 3060", "total_gb": 12.0, "free_gb": 11.0}])

    def test_verdict_ok_small_none_disk(self):
        ok = cv.hw_verdict(cv.parse_gpus(SMI_OK), 120)
        self.assertEqual((ok["ok"], ok["level"]), (True, "ok"))
        small = cv.hw_verdict(cv.parse_gpus(SMI_SMALL), 120)
        self.assertEqual((small["ok"], small["level"]), (True, "warn"))   # Low VRAM is a warning/choice, not a hard stop
        self.assertIn("видеопамяти 4 ГБ, а рекомендую от 8 ГБ", small["why"])
        self.assertEqual([b[1] for b in cv.hw_buttons(small)], ["Пробовать", "Отказаться"])
        none = cv.hw_verdict([], 120)
        self.assertEqual(none["level"], "stop")
        self.assertIn("Стоп:", cv.hw_message(none))
        disk = cv.hw_verdict(cv.parse_gpus(SMI_OK), 10)
        self.assertEqual(disk["level"], "stop")
        self.assertIn("на диске свободно 10 ГБ", disk["why"])
        self.assertEqual(cv.level_of({"ok": False, "why": "x"}), "stop")   # Legacy hw.json format

    def test_rtx4050_laptop_warns(self):
        v = cv.hw_verdict(cv.parse_gpus(SMI_4050), 104.1)
        m = cv.hw_message(v)
        self.assertEqual(v["level"], "warn")
        self.assertIn("Видеокарта: RTX 4050 Laptop GPU, 6 ГБ видеопамяти", m)
        self.assertIn("Диск: свободно 104 ГБ", m)
        self.assertIn("⚠ Впритык", m)
        self.assertNotIn("\\", m)
        self.assertNotIn("nvidia-smi", m)

    def test_smi_candidates_windows_paths(self):
        env = {"SYSTEMROOT": r"C:\Windows", "ProgramFiles": r"C:\Program Files"}
        c = cv.smi_candidates(env, which=lambda n: None, extra=r"D:\x\nvidia-smi.exe")
        self.assertEqual(c[0], r"D:\x\nvidia-smi.exe")
        joined = "\n".join(c).replace("/", "\\")
        self.assertIn(r"C:\Windows\System32\nvidia-smi.exe", joined)
        self.assertIn(r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe", joined)
        self.assertEqual(len(c), len({p.lower().replace("/", "\\") for p in c}))   # No duplicates
        self.assertEqual(cv.smi_candidates(env, which=lambda n: r"C:\bin\nvidia-smi.exe")[0], r"C:\bin\nvidia-smi.exe")

    def test_bench_message_numbers_no_paths(self):
        hw = cv.hw_verdict(cv.parse_gpus(SMI_OK), 118.4)
        cosy = [{"load_s": 24.0, "cuda": True}] + [{"i": i, "first": 1.5, "total": 4.0, "audio": 3.0} for i in (1, 2, 3)]
        sil = [{"load_s": 4.1}] + [{"i": i, "sec": 0.5} for i in (1, 2, 3)]
        m = cv.bench_message(hw, cosy, sil)
        self.assertIn("RTX 3060, 12 ГБ", m)
        self.assertIn("Фраза 1, ", m)
        self.assertIn("первый звук 1.5 с, всего 4.0 с; Silero — 0.5 с", m)
        self.assertIn("медленнее Silero в 3.0 раза", m)
        self.assertNotIn("/", m.replace("/cosyvoice", ""))
        self.assertNotIn(".wav", m)

    def test_pip_failure_patterns(self):
        self.assertEqual(cv.pip_failure("ERROR: Failed to build installable wheels for some pyproject.toml based "
                                        "projects (openai-whisper)")[0], "openai-whisper")
        self.assertEqual(cv.pip_failure("ERROR: No matching distribution found for onnxruntime-gpu==1.18.0")[0],
                         "onnxruntime-gpu")
        self.assertEqual(cv.pip_failure("Collecting deepspeed==0.15\n  Downloading x.tar.gz\n"
                                        "  × Getting requirements to build wheel did not run successfully.\n")[0],
                         "deepspeed")
        self.assertEqual(cv.pip_failure("что-то непонятное")[0], "")
        self.assertEqual(cv.hide_paths(r'File "C:\Users\me\AppData\x\setup.py", line 3'), 'File "setup.py", line 3')
        self.assertEqual(cv.hide_paths(r'in "C:\Program Files\Py\lib\x.py"'), 'in "x.py"')
        self.assertEqual(cv.hide_paths(r"cl.exe C:\work\venv\a.c failed"), "cl.exe a.c failed")

    def test_venv_version_and_candidates(self):
        self.assertEqual(cv.venv_version("home = C:\\x\nversion = 3.10.11\n"), (3, 10))
        self.assertEqual(cv.venv_version("version_info = 3.12.4.final.0\n"), (3, 12))
        self.assertIsNone(cv.venv_version(""))
        self.assertTrue(cv.py_version_ok("3.10\nC:\\py.exe\n"))
        self.assertFalse(cv.py_version_ok("3.12\n"))
        c = cv.py_candidates({"LOCALAPPDATA": "C:/U/AppData/Local", "ProgramFiles": "C:/Program Files"},
                             which=lambda n: "C:/Windows/py.exe" if n == "py" else None, extra="D:/my/python.exe")
        self.assertEqual(c[0], ["D:/my/python.exe"])
        self.assertEqual(c[1], ["C:/Windows/py.exe", "-3.10"])
        self.assertIn([str(Path("C:/U/AppData/Local") / "Programs" / "Python" / "Python310" / "python.exe")], c)
        self.assertIn(["C:/Python310/python.exe"], c)

    def test_bench_message_fatal(self):
        m = cv.bench_message(cv.hw_verdict(cv.parse_gpus(SMI_OK), 100), [{"fatal": "ImportError: x"}], [])
        self.assertIn("CosyVoice не запустился", m)
        self.assertIn("замер неполный", m)


class Flow(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(quiet_home(Path(self._t.name) / "home"))
        self.mdir = self.home / "data" / "modules" / "cosyvoice"
        self.mdir.mkdir(parents=True, exist_ok=True)
        (self.mdir / "config.json").write_text('{"min_disk_gb": 0.001}', encoding="utf-8")

    def tearDown(self):
        self._t.cleanup()

    def app(self):
        a = App(self.home, provider=Scripted(["ok"]), send=lambda t: None)
        a.assistant.render = False
        return a

    def step(self, a, cmd):
        r = a.assistant.handle_full(cmd)
        self.assertEqual(r.buttons[0][0][0], cv.ASKS[cmd.split()[-1]][1], r.text)
        out = a.assistant.handle(f"/yes {r.buttons[0][0][1].split(':')[2]}")
        self.assertIn("итог пришлю отдельным сообщением", out)
        rep = a.outbox.get(timeout=5)
        rep.buttons = list(getattr(rep, "cmd_buttons", []))
        return rep

    def test_status_offers_hw(self):
        r = self.app().assistant.handle_full("/cosyvoice")
        self.assertIn("железо ещё не проверено", r.text)

    def test_nothing_runs_before_yes(self):
        a = self.app()
        with mock.patch("subprocess.run") as run:
            a.assistant.handle_full("/cosyvoice hw")
            run.assert_not_called()

    def test_hw_ok_offers_install(self):
        a = self.app()
        with mock.patch("subprocess.run", return_value=proc(SMI_OK)):
            rep = self.step(a, "/cosyvoice hw")
        self.assertIn("Тянет", rep.text)
        self.assertIn("RTX 3060", rep.text)
        self.assertEqual([b[0] for b in rep.buttons], ["/cosyvoice setup venv", "/cosyvoice drop"])
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("cosyvoice hw: итог тянет", log)

    def test_no_gpu_stops(self):
        a = self.app()
        with mock.patch("subprocess.run", side_effect=FileNotFoundError()):
            rep = self.step(a, "/cosyvoice hw")
        self.assertIn("Стоп: драйвер NVIDIA не ответил", rep.text)
        self.assertEqual([b[0] for b in rep.buttons], ["/cosyvoice hw", "/cosyvoice drop"])
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("не запустилось (FileNotFoundError)", log)   # Reason goes to the log, not to the owner
        r = a.assistant.handle_full("/cosyvoice setup venv")
        self.assertIn("ничего не ставлю", r.text)

    def test_smi_error_logged_with_code_and_stderr(self):
        a = self.app()
        with mock.patch("subprocess.run", return_value=proc("", 9, b"NVIDIA-SMI has failed")):
            rep = self.step(a, "/cosyvoice hw")
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("код 9 — NVIDIA-SMI has failed", log)
        self.assertNotIn("NVIDIA-SMI", rep.text)

    def test_small_vram_offers_choice(self):
        a = self.app()
        with mock.patch("subprocess.run", return_value=proc(SMI_4050)):
            rep = self.step(a, "/cosyvoice hw")
        self.assertIn("RTX 4050 Laptop GPU, 6 ГБ", rep.text)
        self.assertEqual(rep.buttons, [("/cosyvoice setup venv", "Пробовать"), ("/cosyvoice drop", "Отказаться")])
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("cosyvoice hw: итог впритык", log)
        r = a.assistant.handle_full("/cosyvoice setup venv")   # Choosing 'Try anyway' leads to ASK, not rejection
        self.assertEqual(r.buttons[0][0][0], "Создать", r.text)

    def test_bench_one_message_with_silero(self):
        a = self.app()
        (self.mdir / "hw.json").write_text(json.dumps(cv.hw_verdict(cv.parse_gpus(SMI_OK), 100)), encoding="utf-8")
        work = self.mdir / "work"
        for f in ("venv/Scripts/python.exe", "venv/bin/python", "code/ok", "packages.ok", "model/ok"):
            (work / f).parent.mkdir(parents=True, exist_ok=True)
            (work / f).write_text("x", encoding="utf-8")
        (work / "venv" / "pyvenv.cfg").write_text("home = C:\\Py310\nversion = 3.10.11\n", encoding="utf-8")
        (self.home / "config").mkdir(parents=True, exist_ok=True)
        (self.home / "config" / "apogeus.toml").write_text(SILERO_CMD, encoding="utf-8")
        seen = []

        def fake(args, **kw):
            seen.append(args)
            if "--serve" in args:
                reqs = [json.loads(x) for x in kw["input"].decode("utf-8").splitlines()]
                Path(reqs[0]["out"]).write_bytes(b"RIFF")
                return proc('{"ready": true, "load_s": 4.0}\n' + '{"ok": true, "sec": 0.6}\n' * 4)
            return proc('{"load_s": 20.0, "cuda": true}\n' +
                        "".join(json.dumps({"i": i, "first": 1.2, "total": 3.0, "audio": 2.5}) + "\n" for i in (1, 2, 3)))

        with mock.patch("subprocess.run", side_effect=fake):
            rep = self.step(a, "/cosyvoice bench")
        silero_args = seen[0]
        self.assertIn("aidar", silero_args)
        self.assertNotIn("{out}", silero_args)
        self.assertIn("первый звук 1.2 с, всего 3.0 с; Silero — 0.6 с", rep.text)
        self.assertEqual([b[1] for b in rep.buttons], ["Образец голоса", "Отказаться"])
        self.assertEqual(rep.files, [])
        self.assertIn('engine = "silero"', (self.home / "config" / "apogeus.toml").read_text(encoding="utf-8"))

    def ready_for(self, step):
        (self.mdir / "hw.json").write_text(json.dumps(cv.hw_verdict(cv.parse_gpus(SMI_OK), 100)), encoding="utf-8")
        work = self.mdir / "work"
        files = {"venv/Scripts/python.exe": "x", "venv/bin/python": "x", "venv/pyvenv.cfg": "version = 3.10.11\n",
                 "code/ok": "x", "code/CosyVoice-main/requirements.txt": "torch\n"} if step == "pkgs" else {}
        for f, body in files.items():
            (work / f).parent.mkdir(parents=True, exist_ok=True)
            (work / f).write_text(body, encoding="utf-8")
        return work

    def no_system_python(self, which):
        """Кандидаты только из теста: PATH — через which, стандартные папки — в пустой временной."""
        empty = str(Path(self._t.name) / "nowhere")
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch("shutil.which", which))
        stack.enter_context(mock.patch.dict("os.environ", {"LOCALAPPDATA": empty, "ProgramFiles": empty,
                                                           "ProgramW6432": empty, "ProgramFiles(x86)": empty}))
        return stack

    def test_pkgs_failure_names_package_and_tail(self):
        a = self.app()
        work = self.ready_for("pkgs")
        tail = "\n".join(f"  строка {i}" for i in range(30))
        err = (f"Collecting pyworld==0.3.4\n  Building wheel for pyworld (pyproject.toml) ... error\n{tail}\n"
               f"  File \"{work}\\venv\\Lib\\site-packages\\setuptools\\build_meta.py\", line 1\n"
               "note: This error originates from a subprocess, and is likely not a problem with pip.\n"
               "ERROR: Failed building wheel for pyworld\n").encode("utf-8")
        with mock.patch("subprocess.run", return_value=proc("Collecting torch\n", 1, err)):
            rep = self.step(a, "/cosyvoice setup pkgs")
        self.assertTrue(rep.text.startswith("Не вышло: пакеты (torch с CUDA), упало на пакете pyworld."), rep.text)
        self.assertIn("build_meta.py", rep.text)
        self.assertNotIn(str(work), rep.text)
        self.assertNotIn("cosyvoice.log", rep.text)
        self.assertNotIn("originates", rep.text)
        body = rep.text.split("```")[1].strip().splitlines()
        self.assertLessEqual(len(body), cv.PIP_TAIL)
        self.assertEqual([b[0] for b in rep.buttons], ["/cosyvoice setup pkgs", "/cosyvoice drop"])
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("cosyvoice pkgs: pip упал на пакете pyworld", log)
        self.assertFalse((work / "packages.ok").exists())

    def test_pkgs_installs_build_tools_then_whisper_then_requirements(self):
        a = self.app()
        work = self.ready_for("pkgs")
        (work / "code/CosyVoice-main/requirements.txt").write_text(
            "--extra-index-url https://download.pytorch.org/whl/cu121\ntorch==2.3.1\nopenai-whisper==20231117\n",
            encoding="utf-8")
        seen = []

        def fake(args, **kw):
            seen.append([str(x) for x in args])
            return proc()

        with mock.patch("subprocess.run", side_effect=fake):
            rep = self.step(a, "/cosyvoice setup pkgs")
        pips = [s[s.index("install") + 1:] for s in seen if "pip" in s]
        self.assertEqual(len(pips), 3, seen)
        self.assertIn("setuptools<81", pips[0])
        self.assertIn("wheel", pips[0])
        self.assertIn("--no-build-isolation", pips[1])
        self.assertIn("openai-whisper==20231117", pips[1])
        self.assertIn("-r", pips[2])
        self.assertIn("Готово: пакеты", rep.text)
        self.assertTrue((work / "packages.ok").exists())
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("cosyvoice pkgs: openai-whisper==20231117 поставлен без изоляции сборки", log)

    def test_pkgs_whisper_failure_logs_error_head(self):
        a = self.app()
        work = self.ready_for("pkgs")
        calls = []
        err = ("Processing whisper\n  Preparing metadata (setup.py) ... error\n"
               "  error: subprocess-exited-with-error\n"
               f"  File \"{work}\\venv\\Lib\\site-packages\\setup.py\", line 5\n"
               "  ModuleNotFoundError: No module named 'pkg_resources'\n"
               + "".join(f"  мусор {i}\n" for i in range(40))).encode("utf-8")

        def fake(args, **kw):
            calls.append(args)
            return proc("", 1, err) if "--no-build-isolation" in args else proc()

        with mock.patch("subprocess.run", side_effect=fake):
            rep = self.step(a, "/cosyvoice setup pkgs")
        self.assertTrue(rep.text.startswith("Не вышло: пакеты (torch с CUDA), упало на пакете openai-whisper."), rep.text)
        self.assertFalse(any("-r" in c for c in calls))   # Requirements are not installed after whisper fails
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("pip упал на пакете openai-whisper (whisper)", log)
        self.assertIn("cosyvoice pkgs pip: Preparing metadata (setup.py) ... error", log)
        self.assertIn("No module named 'pkg_resources'", log)
        self.assertNotIn(str(work), log)
        self.assertNotIn("мусор 30", log)
        self.assertFalse((work / "packages.ok").exists())

    def test_whisper_spec_and_error_head(self):
        self.assertEqual(cv.whisper_spec("torch\nopenai-whisper == 20240930\n"), "openai-whisper==20240930")
        self.assertEqual(cv.whisper_spec("torch\n"), cv.WHISPER)
        self.assertEqual(cv.pip_error_head("ok\nfine\n"), [])
        self.assertEqual(cv.pip_error_head("a\nERROR: x\nb\n", 2), ["ERROR: x", "b"])

    def test_venv_refuses_without_py310(self):
        a = self.app()
        self.ready_for("venv")
        with self.no_system_python(lambda n: "C:/fake/py.exe" if n == "py" else None), \
                mock.patch("subprocess.run", return_value=proc("", 103, b"No suitable Python runtime found")) as run:
            rep = self.step(a, "/cosyvoice setup venv")
        self.assertIn("Python 3.10 не нашёл", rep.text)
        self.assertNotIn("No suitable", rep.text)
        self.assertFalse(any("venv" in a_[0][0] and "-m" in a_[0][0] for a_ in run.call_args_list))
        self.assertFalse((self.mdir / "work" / "venv").exists())
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("Python 3.10 не найден", log)

    def test_venv_skips_other_version_and_builds_on_310(self):
        a = self.app()
        work = self.ready_for("venv")
        bad = self.mdir / "py312.exe"
        bad.write_text("x")
        seen = []

        def fake(args, **kw):
            seen.append(args)
            if "-c" in args:
                return proc("3.12\nC:\\Py312\\python.exe\n" if args[0] == str(bad) else "3.10\nnot-a-file\n")
            vdir = Path(args[-1])
            (vdir / "Scripts").mkdir(parents=True, exist_ok=True)
            (vdir / "bin").mkdir(parents=True, exist_ok=True)
            (vdir / "Scripts" / "python.exe").write_text("x")
            (vdir / "bin" / "python").write_text("x")
            (vdir / "pyvenv.cfg").write_text("version = 3.10.11\n")
            return proc()

        (self.mdir / "config.json").write_text(json.dumps({"min_disk_gb": 0.001, "python310": str(bad)}), encoding="utf-8")
        with self.no_system_python(lambda n: "C:/fake/py.exe" if n == "py" else None), \
                mock.patch("subprocess.run", side_effect=fake):
            rep = self.step(a, "/cosyvoice setup venv")
        self.assertIn("Готово: окружение Python", rep.text)
        # sys.executable from output is not a file: use the candidate command verbatim with -3.10
        self.assertEqual(seen[-1][:4], ["C:/fake/py.exe", "-3.10", "-m", "venv"])
        self.assertTrue((work / "venv" / "pyvenv.cfg").is_file())
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("версия 3.12, нужна 3.10", log)
        self.assertIn("cosyvoice venv: окружение на Python 3.10 создано", log)

    def test_old_312_venv_is_not_ready(self):
        a = self.app()
        work = self.ready_for("pkgs")
        (work / "venv" / "pyvenv.cfg").write_text("version = 3.12.4\n", encoding="utf-8")
        r = a.assistant.handle_full("/cosyvoice setup pkgs")
        self.assertIn("Сначала окружение Python", r.text)

    def test_drop_without_work(self):
        out = self.app().assistant.handle("/cosyvoice drop")
        self.assertIn("голос остаётся Silero", out)


if __name__ == "__main__":
    unittest.main()

"""Глаза агента-разработчика (снимок prod) и проверка эффекта доработки после выкатки."""
import json
import subprocess
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from apogeus.selfdev import devsight
from apogeus.app import App
from apogeus.selfdev.improve import AGENT_PROMPT
from apogeus.llm.providers import EchoProvider

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
BOT_TOKEN = "123456789:" + "A" * 35


def sh(args, cwd):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        self.home = self.root / "home"
        (self.home / "data" / "modules" / "projects").mkdir(parents=True)
        (self.home / "data" / "modules" / "projects" / "config.json").write_text('{"roots": []}', encoding="utf-8")
        self.notes = []

    def tearDown(self):
        self._t.cleanup()

    def app(self):
        a = App(self.home, provider=EchoProvider("ok"), send=lambda t: None)
        a.assistant.render = False
        a.improver.notify = lambda t, buttons=None, files=None: self.notes.append(t)
        return a


class SnapshotTests(Base):
    def make_home(self):
        ext = self.root / "voice"
        ext.mkdir()
        (ext / "transcribe.py").write_text("# декодер свой: decode_audio несовместим с PyAV\n", encoding="utf-8")
        (ext / "models").mkdir()
        (ext / ".env").write_text("KEY=real", encoding="utf-8")
        (self.home / "secrets").mkdir()
        (self.home / "secrets" / "telegram.env").write_text("TOKEN=real", encoding="utf-8")
        (self.home / "secrets" / "run.py").write_text("print('secret')", encoding="utf-8")
        (self.home / "config").mkdir()
        cfg = (f'[voice]\ncommand = ["{(ext / "transcribe.py").as_posix()}", "{{file}}"]\n'
               f'env = "{(ext / ".env").as_posix()}"\nhelper = "{(self.home / "secrets" / "run.py").as_posix()}"\n'
               f'[telegram]\nbot_token = "{BOT_TOKEN}"\n')
        (self.home / "config" / "apogeus.toml").write_text(cfg, encoding="utf-8")
        logs = self.home / "data" / "logs"
        logs.mkdir(parents=True)
        (logs / "voice.log").write_text("".join(f"line {i}\n" for i in range(200)) + f"url ?token={BOT_TOKEN}\n",
                                        encoding="utf-8")
        (self.home / "deploy.json").write_text('{"current": "v1"}', encoding="utf-8")

    def test_snapshot_has_prod_view_without_secrets(self):
        self.make_home()
        dst = self.root / "wt" / ".prod"
        devsight.snapshot(self.home, self.home / "data", dst)
        everything = "".join(f.read_text(encoding="utf-8") for f in dst.rglob("*") if f.is_file())
        self.assertNotIn(BOT_TOKEN, everything)
        self.assertNotIn("real", everything)          # Neither .env beside the script nor secrets/ leaks
        self.assertNotIn("print('secret')", everything)
        self.assertIn("bot_token = \"<скрыто>\"", (dst / "config" / "apogeus.toml").read_text(encoding="utf-8"))
        log = (dst / "logs" / "voice.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(log), devsight.LOG_TAIL_LINES)
        self.assertNotIn("line 0", log)
        ext = [f for f in (dst / "external").iterdir()]
        self.assertEqual(len(ext), 1)
        self.assertIn("decode_audio", ext[0].read_text(encoding="utf-8"))
        readme = (dst / "README.md").read_text(encoding="utf-8")
        self.assertIn("models/", readme)               # Sibling entries of external scripts are visible by name
        self.assertIn("transcribe.py", readme)

    def test_snapshot_survives_missing_home_parts(self):
        notes = devsight.snapshot(self.home, self.home / "data", self.root / "wt" / ".prod")
        self.assertTrue(any("config/apogeus.toml" in n for n in notes))  # Unreadable file is reported, not silently skipped
        self.assertIn("Не удалось прочитать", (self.root / "wt" / ".prod" / "README.md").read_text(encoding="utf-8"))

    def test_prompt_points_agent_to_snapshot_and_check(self):
        self.assertIn("./.prod/", AGENT_PROMPT)
        self.assertIn("ПРОВЕРКА: logs/", AGENT_PROMPT)
        AGENT_PROMPT.format(branch="b", base="v", id=1, title="t", text="x")  # Format braces are intact


class ChildEnvTests(unittest.TestCase):
    def test_secrets_out_system_in(self):
        from apogeus.runtime.childenv import child_env
        fake = {"PROGRAMFILES": "C:\\Program Files", "SYSTEMROOT": "C:\\WINDOWS", "SESSIONNAME": "Console",
                "ANTHROPIC_API_KEY": "a", "GITHUB_TOKEN": "b", "TELEGRAM_BOT": "c", "DB_PASSWORD": "d",
                "CLAUDE_CODE_OAUTH": "e", "AWS_SECRET_ACCESS_KEY": "f", "MY_SERVICE_KEY": "g"}
        with unittest.mock.patch.dict("os.environ", fake, clear=True):
            env = {k.upper(): v for k, v in child_env({"EXP_MAX_USD": 1.5}).items()}
        self.assertEqual({k for k in env if k in fake}, {"PROGRAMFILES", "SYSTEMROOT", "SESSIONNAME"})
        self.assertEqual((env["PYTHONIOENCODING"], env["PYTHONDONTWRITEBYTECODE"], env["EXP_MAX_USD"]),
                         ("utf-8", "1", "1.5"))

    def test_modules_have_no_whitelists_left(self):
        # An allowlist broke tools (nvidia-smi without PROGRAMFILES) — all modules use apogeus.childenv
        root = Path(__file__).resolve().parents[1] / "modules"
        offenders = [f.parent.name for f in root.glob("*/module.py") if "ENV_KEEP" in f.read_text(encoding="utf-8")]
        self.assertEqual(offenders, [])


class ProbeTests(Base):
    def test_probes_resolved_and_run_with_module_env(self):
        import sys as _sys
        cfg = (f'[dev]\nmodel = "opus"\n[dev.probes]\npy = "{Path(_sys.executable).as_posix()}"\n'
               f'nope = "D:/нет/такой.exe"\n"bad name!" = "x"\n')
        (self.home / "config").mkdir()
        (self.home / "config" / "apogeus.toml").write_text(cfg, encoding="utf-8")
        wt = self.root / "wt"
        wt.mkdir()
        devsight.snapshot(self.home, self.home / "data", wt / ".prod")
        probes = json.loads((wt / ".prod" / "probes.json").read_text(encoding="utf-8"))
        self.assertEqual(set(probes), {"py", "nope"})
        self.assertEqual(probes["nope"], "")
        self.assertIn("Пробные запуски", (wt / ".prod" / "README.md").read_text(encoding="utf-8"))
        tool = Path(__file__).resolve().parents[1] / "tools" / "probe.py"
        run = lambda *a: subprocess.run([_sys.executable, str(tool), *a], cwd=wt, capture_output=True,  # noqa: E731
                                        env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8",
                                             "GITHUB_TOKEN": "leak"}).stdout.decode("utf-8")
        self.assertIn("Разрешены: py", run())
        self.assertIn("не разрешена", run("rm", "-rf"))
        out = run("py", "-c", "import os; print('GH', 'GITHUB_TOKEN' in os.environ); raise SystemExit(3)")
        self.assertIn("py: код 3", out)
        self.assertIn("GH False", out)  # Module child env strips secrets before reaching the subprocess
        log = (wt / ".prod" / "probes.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(log), 1)  # Denied probe does not count as a run

    def test_prompt_mentions_probe_and_success_only_check(self):
        from apogeus.selfdev.improve import AGENT_TOOLS
        self.assertIn("PowerShell(python tools/probe.py:*)", AGENT_TOOLS)
        self.assertIn("python tools/probe.py", AGENT_PROMPT)
        self.assertIn("ТОЛЬКО при успехе", AGENT_PROMPT)


class CheckParseTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(devsight.parse_check("бла\nПРОВЕРКА: logs/voice.log | «worker ok»\nРЕЗЮМЕ: x"),
                         {"file": "logs/voice.log", "pattern": "worker ok"})
        self.assertEqual(devsight.parse_check("ПРОВЕРКА: logs\\service.log | голосовое:")["file"], "logs/service.log")
        for bad in ("ПРОВЕРКА: ../secrets/x.log | a b", "ПРОВЕРКА: D:/x.log | ab", "ПРОВЕРКА: logs/a.py | ab",
                    "ПРОВЕРКА: logs/a.log | x", "нет строки"):
            self.assertIsNone(devsight.parse_check(bad), bad)


class EffectTests(Base):
    def setup(self):
        a = self.app()
        logs = self.home / "data" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        self.log = logs / "voice.log"
        self.log.write_text("worker ok sec=1 (старый процесс до выкатки)\n", encoding="utf-8")
        p = a.proposals.add("Голос", "быстрее", "owner")
        check = {"file": "logs/voice.log", "pattern": "worker ok",
                 "offset": devsight.log_size(self.home / "data", "logs/voice.log")}
        a.proposals.update(p["id"], status="shipping", tag="v9.0.1", ship_ts=round(time.time()), worktree="x",
                           check=check)
        (self.home / "deploy.json").write_text(json.dumps({"current": "v9.0.1", "pending": None}), encoding="utf-8")
        a.improver.reconcile()
        return a

    def test_seen_after_deploy(self):
        a = self.setup()
        self.assertIn("проверю по logs/voice.log", self.notes[-1])
        a.improver.check_effects(now=time.time() + 100)
        self.assertIsNone(a.proposals.get(1)["check"].get("result"))  # Old log line from before deploy does not count
        with self.log.open("a", encoding="utf-8") as f:
            f.write("2026-11-18 worker ok sec=1.5\n")
        a.improver.check_effects(now=time.time() + 200)
        self.assertEqual(a.proposals.get(1)["check"]["result"], "seen")
        self.assertIn("сработала", self.notes[-1])
        n = len(self.notes)
        a.improver.check_effects(now=time.time() + 400)  # One notification per proposal
        self.assertEqual(len(self.notes), n)

    def test_missing_after_deadline(self):
        a = self.setup()
        a.improver.check_effects(now=time.time() + devsight.CHECK_WAIT_H * 3600 + 120)
        self.assertEqual(a.proposals.get(1)["check"]["result"], "missing")
        self.assertIn("эффекта не видно", self.notes[-1])

    def test_without_check_owner_is_told(self):
        a = self.app()
        p = a.proposals.add("X", "y", "owner")
        a.proposals.update(p["id"], status="shipping", tag="v9.0.1", ship_ts=round(time.time()), worktree="x")
        (self.home / "deploy.json").write_text(json.dumps({"current": "v9.0.1", "pending": None}), encoding="utf-8")
        a.improver.reconcile()
        self.assertIn("сам не проверю", self.notes[-1])


class VerifyTests(Base):
    """Приёмка: снимок не попадает в коммит, признак и расход — в отчёте «готово»."""

    def make_wt(self):
        repo = self.root / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n"
                                                   "    def test(self):\n        pass\n")
        (repo / "a.txt").write_text("one\n")
        sh(["git", "init", "-q", "."], repo)
        sh(GIT + ["add", "."], repo)
        sh(GIT + ["commit", "-qm", "v1"], repo)
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
        wt = self.root / "wt"
        sh(["git", "worktree", "add", "-q", "-b", "improve/p1", str(wt), base], repo)
        (wt / "a.txt").write_text("two\nnote('worker ok sec=%.1f')\n")
        sh(GIT + ["commit", "-qam", "patch"], wt)
        (wt / ".prod").mkdir()
        (wt / ".prod" / "README.md").write_text("снимок", encoding="utf-8")
        (wt / ".prod" / "probes.log").write_text('{"name": "nvidia-smi"}\n{"name": "nvidia-smi"}\n', encoding="utf-8")
        return wt, base

    def test_ready_report_has_check_and_cost(self):
        wt, base = self.make_wt()
        a = self.app()
        p = a.proposals.add("Голос", "быстрее", "owner")
        data = {"result": "ПРОВЕРКА: logs/voice.log | worker ok\nРЕЗЮМЕ: держу модель", "total_cost_usd": 2.85}
        a.improver._verify(p["id"], wt, base, "v1", data, "держу модель", [], time.time())
        got = a.proposals.get(p["id"])
        self.assertEqual(got["status"], "ready")
        self.assertEqual(got["check"], {"file": "logs/voice.log", "pattern": "worker ok"})
        self.assertTrue(got["at_limit"])
        self.assertFalse((wt / ".prod").exists())
        files = subprocess.run(["git", "ls-files"], cwd=wt, capture_output=True, text=True).stdout
        self.assertNotIn(".prod", files)
        self.assertIn("worker ok", self.notes[-1])
        self.assertIn("$2.85 из $3", self.notes[-1])
        self.assertIn("упёрся в лимит", self.notes[-1])
        self.assertIn("Пробных запусков: 2", self.notes[-1])
        self.assertEqual(got["probes"], 2)

    def test_check_not_in_patch_is_dropped(self):
        # Regression #90: summary line was also written on failure, causing false 'verified' reports
        wt, base = self.make_wt()
        a = self.app()
        p = a.proposals.add("Голос", "быстрее", "owner")
        data = {"result": "ПРОВЕРКА: logs/service.log | cosyvoice hw: итог\nРЕЗЮМЕ: x", "total_cost_usd": 0.4}
        a.improver._verify(p["id"], wt, base, "v1", data, "x", [], time.time())
        got = a.proposals.get(p["id"])
        self.assertIsNone(got["check"])
        self.assertIn("не найден в новых строках патча", self.notes[-1])
        self.assertNotIn("упёрся", self.notes[-1])


if __name__ == "__main__":
    unittest.main()

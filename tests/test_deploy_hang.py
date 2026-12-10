"""Зависшая/упавшая выкатка не должна блокировать следующие (19.11: тег от таймаута, бэкап venv + модели 9 ГБ)."""
import importlib.util
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from apogeus.selfdev import improve
from apogeus.selfdev.test_runner import ProjectTestRunner, RunnerUnavailable
from tests.test_recover import GIT, Base, sh

ROOT = Path(__file__).resolve().parent.parent


def load_deploy():
    spec = importlib.util.spec_from_file_location("deploy_tool", ROOT / "tools" / "deploy.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class FailedDeployFreesTag(Base):
    def _wt(self, script: str) -> Path:
        wt = self.root / "wt"
        (wt / "tools").mkdir(parents=True)
        (wt / "f.txt").write_text("a", encoding="utf-8")
        sh(["git", "init", "-q"], wt)
        sh([*GIT, "add", "-A"], wt)
        sh([*GIT, "commit", "-qm", "base"], wt)
        (wt / "tools" / "deploy.py").write_text(script, encoding="utf-8")
        sh([*GIT, "add", "-A"], wt)
        sh([*GIT, "commit", "-qm", "v9: Икс (предложение №1)"], wt)
        sh([*GIT, "tag", "v9"], wt)
        return wt

    def _trusted_launcher(self, script):
        trusted = self.root / "installed"
        (trusted / "tools").mkdir(parents=True)
        (trusted / "tools" / "deploy.py").write_text(script, encoding="utf-8")
        return mock.patch.object(improve, "RELEASE_DIR", trusted)

    def _app(self):
        notes = []
        a = self.app()
        a.improver.notify = lambda t, buttons=None: notes.append(t)
        a.assistant.handle("/propose Икс: игрек")
        a.proposals.update(1, status="shipping", tag="v9")
        return a, notes

    def test_failed_deploy_removes_tag_and_version_commit(self):
        wt = self._wt("from pathlib import Path\nPath('candidate-ran').touch()\n")
        a, notes = self._app()
        pin = improve.git(wt, "rev-parse", "HEAD")
        trusted = ("import sys\nfrom pathlib import Path\n"
                   "assert Path.cwd().name == 'installed'\n"
                   f"assert sys.argv[sys.argv.index('--commit') + 1] == {pin!r}\n"
                   "print('installed launcher')\nraise SystemExit(1)\n")
        with self._trusted_launcher(trusted):
            a.improver._run_deploy(1, wt, "v9", pin)
        self.assertFalse((wt / "candidate-ran").exists())
        tags = subprocess.run(["git", "tag"], cwd=wt, capture_output=True, text=True).stdout
        head = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=wt, capture_output=True, text=True).stdout
        self.assertNotIn("v9", tags)
        self.assertEqual(head.strip(), "base")
        log = (self.home / "data" / "logs" / "deploy.log").read_text(encoding="utf-8")
        self.assertIn("installed launcher", log)
        self.assertIn("номер свободен", log)
        self.assertEqual(a.proposals.get(1)["status"], "ready")

    def test_tag_kept_when_deploy_json_points_to_it(self):
        wt = self._wt("raise SystemExit(1)\n")
        (self.home / "deploy.json").write_text('{"current": "v9", "pending": null}', encoding="utf-8")
        a, _ = self._app()
        with self._trusted_launcher("raise SystemExit(1)\n"):
            a.improver._run_deploy(1, wt, "v9")
        tags = subprocess.run(["git", "tag"], cwd=wt, capture_output=True, text=True).stdout
        self.assertIn("v9", tags)
        self.assertEqual(a.proposals.get(1)["status"], "shipping")

    def test_moved_tag_is_not_deleted_after_pinned_deploy_refusal(self):
        wt = self._wt("raise SystemExit('candidate launcher ran')\n")
        a, _ = self._app()
        pin = improve.git(wt, "rev-parse", "HEAD")
        sh([*GIT, "tag", "-f", "v9", "HEAD~1"], wt)
        with self._trusted_launcher("raise SystemExit(1)\n"):
            a.improver._run_deploy(1, wt, "v9", pin)
        self.assertEqual(improve.git(wt, "rev-parse", "v9"), improve.git(wt, "rev-parse", "HEAD~1"))
        self.assertEqual(improve.git(wt, "rev-parse", "HEAD"), pin)

    def test_timeout_kills_and_keeps_stage_output(self):
        wt = self._wt("raise SystemExit('candidate launcher ran')\n")
        a, notes = self._app()
        t0 = time.time()
        with (mock.patch.object(improve, "DEPLOY_TIMEOUT", 3),
              self._trusted_launcher("import sys, time\nsys.stdout.reconfigure(encoding='utf-8')\n"
                                     "print('Бэкап…')\ntime.sleep(60)\n")):
            a.improver._run_deploy(1, wt, "v9")
        self.assertLess(time.time() - t0, 30)
        log = (self.home / "data" / "logs" / "deploy.log").read_text(encoding="utf-8")
        self.assertIn("Бэкап…", log)
        self.assertIn("не уложился", log)
        self.assertIn("номер свободен", log)


class StaleRelease(Base):
    def test_release_from_other_commit_set_aside(self):
        d = load_deploy()
        rel = self.home / "releases" / "v9"
        rel.mkdir(parents=True)
        (rel / d.STAMP).write_text("old", encoding="utf-8")
        aside = d.set_aside_stale(self.home, rel, "new")
        self.assertFalse(rel.exists())
        self.assertTrue(aside.exists())

    def test_release_without_stamp_set_aside(self):
        d = load_deploy()
        rel = self.home / "releases" / "v9"
        rel.mkdir(parents=True)
        self.assertIsNotNone(d.set_aside_stale(self.home, rel, "new"))

    def test_same_commit_kept(self):
        d = load_deploy()
        rel = self.home / "releases" / "v9"
        rel.mkdir(parents=True)
        (rel / d.STAMP).write_text("abc\n", encoding="utf-8")
        self.assertIsNone(d.set_aside_stale(self.home, rel, "abc"))
        self.assertTrue(rel.exists())

    def test_strict_release_tests_never_fall_back(self):
        d = load_deploy()
        with TemporaryDirectory() as tmp, mock.patch.object(d, "sh") as local:
            with self.assertRaisesRegex(RunnerUnavailable, "execution.test_image"):
                d.release_tests(self.home, Path(tmp), runner=ProjectTestRunner(required=True))
        local.assert_not_called()


class BackupSkipsReinstallable(Base):
    def test_backup_skips_venv_and_big_files(self):
        d = load_deploy()
        data = self.home / "data"
        venv = data / "modules" / "m" / "work" / "venv"
        (venv / "Lib").mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("home = x", encoding="utf-8")
        (venv / "Lib" / "x.py").write_text("x", encoding="utf-8")
        (data / "modules" / "m" / "work" / "model.bin").write_bytes(b"0" * 2048)
        (data / "modules" / "m" / "work" / "small.json").write_text("{}", encoding="utf-8")
        with mock.patch.object(d, "BIG_FILE", 1024):
            b = d.backup(self.home, "v9")
        self.assertTrue((b / "modules" / "m" / "work" / "small.json").exists())
        self.assertFalse((b / "modules" / "m" / "work" / "venv").exists())
        self.assertFalse((b / "modules" / "m" / "work" / "model.bin").exists())
        skipped = (b / "SKIPPED.txt").read_text(encoding="utf-8")
        self.assertIn("venv", skipped)
        self.assertIn("model.bin", skipped)


class ReleasePreflight(Base):
    def test_legacy_release_checks_explicit_provider_without_using_or_rewriting_config(self):
        d = load_deploy()
        rel = self.home / "releases" / "v0.8.100"
        pkg = rel / "apogeus"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text('__version__ = "0.8.100"\n', encoding="utf-8")
        (pkg / "providers.py").write_text('raise AssertionError("do not import the release")\n'
                                         'def make_provider(cfg, gateway):\n'
                                         '    kind = cfg.get("provider.kind")\n'
                                         '    if kind == "claude_code":\n        pass\n', encoding="utf-8")
        claude = self.home / "claude.exe"
        claude.touch()
        cfg = {"provider": {"kind": "codex", "claude_path": str(claude)}}
        with self.assertRaisesRegex(ValueError, "codex"):
            d.launch_plan(rel, "commit", self.home, cfg, "codex")
        self.assertEqual(d.launch_plan(rel, "commit", self.home, cfg, "claude_code"),
                             {"provider": "claude_code", "sha": "commit", "version": "0.8.100", "protocol": 1,
                              "telegram_required": False, "telegram_poll_limit": None, "delivery_protocol": 0})
        self.assertEqual(cfg["provider"]["kind"], "codex")

    def test_no_handoff_on_legacy_stale_or_changed_supervisor(self):
        d = load_deploy()
        installed = self.home / "supervisor.py"
        installed.write_text("installed", encoding="utf-8")
        marker = self.home / ".supervisor.ready.json"
        with self.assertRaises(ValueError):
            d.require_supervisor(self.home)
        import hashlib
        import json

        data = {"protocol": 2, "sha256": hashlib.sha256(installed.read_bytes()).hexdigest(), "ts": time.time() - 60}
        marker.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ValueError):
            d.require_supervisor(self.home)
        data["ts"] = time.time()
        marker.write_text(json.dumps(data), encoding="utf-8")
        d.require_supervisor(self.home)
        installed.write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError):
            d.require_supervisor(self.home)

    def test_deploy_sh_uses_clean_child_environment(self):
        import json
        import os
        import sys

        d = load_deploy()
        injected = {
            "OPENAI_API_KEY": "sk-secret-openai",
            "GITHUB_TOKEN": "ghp_secret_token",
            "APOGEUS_DEV_TOKEN": "dev-secret-token",
            "LOCUGARD_SERVICE_TOKEN_APOGEUS": "lg-secret-token",
            "CUSTOM_PASSWORD": "pw-secret-value",
            "SAFE_DEPLOY_TEST_VAR": "visible-ok",
        }
        with mock.patch.dict(os.environ, injected, clear=False):
            r = d.sh([sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"])
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        child = json.loads(r.stdout.decode("utf-8"))
        for secret_key in ("OPENAI_API_KEY", "GITHUB_TOKEN", "APOGEUS_DEV_TOKEN",
                           "LOCUGARD_SERVICE_TOKEN_APOGEUS", "CUSTOM_PASSWORD"):
            self.assertNotIn(secret_key, child)
        self.assertEqual(child.get("SAFE_DEPLOY_TEST_VAR"), "visible-ok")
        self.assertEqual(child.get("PYTHONIOENCODING"), "utf-8")
        self.assertEqual(child.get("PYTHONUTF8"), "1")
        self.assertEqual(child.get("PYTHONDONTWRITEBYTECODE"), "1")


if __name__ == "__main__":
    unittest.main()

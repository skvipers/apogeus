"""Выкатка и разработка в неудобные моменты: перезапуск посреди разработки, prod ушёл вперёд."""
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from apogeus.selfdev import improve
from apogeus.app import App
from apogeus.llm.providers import EchoProvider

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]


def quiet_home(path):
    d = Path(path) / "data" / "modules" / "projects"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text('{"roots": []}', encoding="utf-8")
    return path


def sh(args, cwd):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        self.home = Path(quiet_home(self.root / "home"))

    def tearDown(self):
        self._t.cleanup()

    def app(self):
        a = App(self.home, provider=EchoProvider("ok"), send=lambda t: None)
        a.assistant.render = False
        return a


class EventTests(Base):
    def test_commands_go_to_history(self):
        a = self.app()
        a.assistant.handle("/propose Икс: игрек")
        a.assistant.handle("/drop 1")
        events = [h["text"] for h in a.assistant.history() if h["role"] == "event"]
        self.assertTrue(any(e.startswith("владелец: /drop 1 → ") for e in events), events)

    def test_ship_refused_while_building(self):
        a = self.app()
        a.assistant.handle("/propose Икс: игрек")
        a.proposals.update(1, status="ready", base="v1", worktree="x", build="abc")
        a.improver.busy = 7
        self.assertIn("Идёт разработка №7", a.improver.ship(1))

    def test_ship_queued_during_probation_or_other_shipping(self):
        """Было: отказ «повтори /ship» терялся в чате, и №14 так и не выкатился."""
        a = self.app()
        a.assistant.handle("/propose Икс: игрек")
        a.proposals.update(1, status="ready", base="v1", worktree="x", build="abc")
        (self.home / "deploy.json").write_text(json.dumps({"current": "v1", "pending": {"tag": "v1"}}),
                                               encoding="utf-8")
        self.assertIn("испытательный срок", a.improver.ship(1))
        self.assertTrue(a.proposals.get(1)["ship_queued"])
        # deploy.json not written yet, but another proposal is already shipping — counts as active deploy
        (self.home / "deploy.json").write_text(json.dumps({"current": "v1", "pending": None}), encoding="utf-8")
        a.proposals.update(1, ship_queued=None)
        a.assistant.handle("/propose Два: два")
        a.proposals.update(2, status="shipping", ship_ts=round(time.time()))
        self.assertIn("сам сразу после", a.improver.ship(1))
        a.improver.problem = lambda: None
        started = []
        a.improver._build_safe = lambda pid: started.append(pid)
        a.assistant.handle("/propose Три: три")
        self.assertIn("в очереди", a.improver.start_build(3))  # Regression: #18 started during this window
        a.improver.pump()
        self.assertEqual(started, [])
        a.proposals.update(2, ship_ts=round(time.time()) - 3600)  # Stalled deploy does not block the queue
        self.assertFalse(a.improver._deploy_in_progress())

    def test_ship_with_rebase_runs_in_background(self):
        a = self.app()
        notes = []
        a.improver.notify = lambda t, buttons=None, files=None: notes.append(t)
        a.assistant.handle("/propose Икс: игрек")
        wt = self.root / "wtb"
        (wt / ".git").mkdir(parents=True)
        a.proposals.update(1, status="ready", base="v1", worktree=str(wt), build="abc")
        (self.home / "deploy.json").write_text(json.dumps({"current": "v2", "pending": None}), encoding="utf-8")
        a.improver._rebase_to_prod = lambda p: "при переносе на v2 конфликт"
        a.improver.worktree_head = lambda pid: "abc"
        out = a.improver.ship(1, "abc")
        self.assertIn("Переношу", out)
        for _ in range(100):
            if notes:
                break
            time.sleep(0.02)
        self.assertIn("конфликт", notes[0])
        self.assertEqual(a.proposals.get(1)["status"], "ready")

    def test_failed_deploy_reported_and_back_to_ready(self):
        notes = []
        a = self.app()
        a.improver.notify = lambda t, buttons=None: notes.append(t)
        a.assistant.handle("/propose Икс: игрек")
        wt = self.root / "wt"
        wt.mkdir()
        trusted = self.root / "installed"
        (trusted / "tools").mkdir(parents=True)
        (trusted / "tools" / "deploy.py").write_text(
            "import sys\nsys.stdout.reconfigure(encoding='utf-8')\n"
            "print('Тесты v9 не прошли — выкатки нет.')\nraise SystemExit(1)\n", encoding="utf-8")
        a.proposals.update(1, status="shipping", tag="v9")
        with mock.patch.object(improve, "RELEASE_DIR", trusted):
            a.improver._run_deploy(1, wt, "v9")
        p = a.proposals.get(1)
        self.assertEqual(p["status"], "ready")
        self.assertIn("не прошли", notes[-1])
        self.assertIn("v9", (self.home / "data" / "logs" / "deploy.log").read_text(encoding="utf-8"))

    def test_interrupted_build_without_copy_fails_cleanly(self):
        a = self.app()
        a.assistant.handle("/propose Икс: игрек")
        a.proposals.update(1, status="building", started=time.time() - 3600)
        a.improver.repo = self.root  # Non-None: there is a repo to recover from
        a.improver.recover_interrupted(time.time())
        self.assertEqual(a.proposals.get(1)["status"], "failed")
        a.outbox.get(timeout=10)  # Failure analysis runs in background: wait so the thread does not write into a deleted temp dir

    def test_build_started_in_this_process_is_left_alone(self):
        a = self.app()
        a.assistant.handle("/propose Икс: игрек")
        a.proposals.update(1, status="building", started=time.time())
        a.improver.repo = self.root
        a.improver.recover_interrupted(time.time() - 10)
        self.assertEqual(a.proposals.get(1)["status"], "building")


class RebaseTests(Base):
    """Патч собран от v1, а в prod уже v2: /ship переносит и гоняет тесты."""

    def make_repo(self, prod_change: str):
        repo = self.root / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n"
                                                   "    def test(self):\n        pass\n")
        (repo / "a.txt").write_text("one\n")
        (repo / "b.txt").write_text("base\n")
        sh(["git", "init", "-q", "."], repo)
        sh(GIT + ["add", "."], repo)
        sh(GIT + ["commit", "-qm", "v1"], repo)
        sh(["git", "tag", "v1"], repo)
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
        (repo / prod_change).write_text("prod\n")
        sh(GIT + ["commit", "-qam", "v2"], repo)
        sh(["git", "tag", "v2"], repo)
        wt = self.root / "wt"
        sh(["git", "worktree", "add", "-q", "-b", "improve/p1", str(wt), "v1"], repo)
        (wt / "b.txt").write_text("patch\n")
        sh(GIT + ["commit", "-qam", "patch"], wt)
        (self.home / "deploy.json").write_text(json.dumps({"current": "v2"}), encoding="utf-8")
        return repo, wt, base

    def setup_app(self, repo, wt, base):
        a = self.app()
        a.improver.repo = repo
        a.assistant.handle("/propose Икс: игрек")
        a.proposals.update(1, status="ready", base="v1", base_sha=base, worktree=str(wt))
        return a

    def test_clean_rebase(self):
        repo, wt, base = self.make_repo("a.txt")
        a = self.setup_app(repo, wt, base)
        self.assertIsNone(a.improver._rebase_to_prod(a.proposals.get(1)))
        p = a.proposals.get(1)
        self.assertEqual(p["base"], "v2")
        self.assertEqual((wt / "a.txt").read_text(), "prod\n")    # prod changes preserved
        self.assertEqual((wt / "b.txt").read_text(), "patch\n")   # Patch changes preserved too

    def test_conflict_aborts(self):
        repo, wt, base = self.make_repo("b.txt")  # prod modified the same file
        a = self.setup_app(repo, wt, base)
        why = a.improver._rebase_to_prod(a.proposals.get(1))
        self.assertIn("конфликт", why)
        self.assertEqual((wt / "b.txt").read_text(), "patch\n")   # Worktree restored to its prior state
        self.assertEqual(a.proposals.get(1)["base"], "v1")


if __name__ == "__main__":
    unittest.main()

class UnionRebaseTests(Base):
    """Было: №14 «пересобери» из-за того, что две доработки дописали по строке в конец CLAUDE.md и тестов."""

    def make(self, patch_test: str):
        repo = self.root / "repo"
        (repo / "tests").mkdir(parents=True)
        cls = "import unittest\n\n\nclass A(unittest.TestCase):\n    def test_a(self):\n        pass\n"
        (repo / "tests" / "test_x.py").write_text(cls)
        (repo / "CLAUDE.md").write_text("# map\n- a\n")
        (repo / ".gitattributes").write_text((Path(__file__).resolve().parents[1] / ".gitattributes").read_text())
        sh(["git", "init", "-q", "."], repo)
        sh(GIT + ["add", "."], repo)
        sh(GIT + ["commit", "-qm", "v1"], repo)
        sh(["git", "tag", "v1"], repo)
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
        (repo / "CLAUDE.md").write_text("# map\n- a\n- prod\n")
        (repo / "tests" / "test_x.py").write_text(cls + "\n\nclass B(unittest.TestCase):\n    def test_b(self):\n        pass\n")
        sh(GIT + ["commit", "-qam", "v2"], repo)
        sh(["git", "tag", "v2"], repo)
        wt = self.root / "wt"
        sh(["git", "worktree", "add", "-q", "-b", "improve/p1", str(wt), "v1"], repo)
        (wt / "CLAUDE.md").write_text("# map\n- a\n- patch\n")
        (wt / "tests" / "test_x.py").write_text(cls + patch_test)
        sh(GIT + ["commit", "-qam", "patch"], wt)
        (self.home / "deploy.json").write_text(json.dumps({"current": "v2"}), encoding="utf-8")
        a = self.app()
        a.improver.repo = repo
        a.assistant.handle("/propose Икс: игрек")
        a.proposals.update(1, status="ready", base="v1", base_sha=base, worktree=str(wt))
        return a, wt

    def test_both_appended_are_kept(self):
        a, wt = self.make("\n\nclass C(unittest.TestCase):\n    def test_c(self):\n        pass\n")
        self.assertIsNone(a.improver._rebase_to_prod(a.proposals.get(1)))
        self.assertIn("- prod\n- patch", (wt / "CLAUDE.md").read_text())
        text = (wt / "tests" / "test_x.py").read_text()
        self.assertIn("class B", text)
        self.assertIn("class C", text)

    def test_glued_duplicate_test_is_refused(self):
        a, wt = self.make("\n\nclass B(unittest.TestCase):\n    def test_b(self):\n        self.fail()\n")
        why = a.improver._rebase_to_prod(a.proposals.get(1))
        self.assertIn("задвоились", why)
        self.assertEqual(a.proposals.get(1)["base"], "v1")

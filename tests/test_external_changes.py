import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

from apogeus.app import App
from apogeus.config import Config
from apogeus.selfdev.coordination import Workspace, scope
from apogeus.selfdev.external_changes import publish, sha, transfer_git
from apogeus.selfdev.improve import Improver, Proposals
from apogeus.llm.providers import EchoProvider
from tests.test_folders import quiet_home


class CoordinationTests(unittest.TestCase):
    def test_claim_collision_and_private_mailbox_across_clients(self):
        with tempfile.TemporaryDirectory() as root:
            codex = Workspace(Path(root))
            kimi = Workspace(Path(root))
            with ThreadPoolExecutor(max_workers=2) as pool:
                def claim(ws, task, agent, path):
                    try:
                        return ws.claim(task, agent, [scope(path)])
                    except ValueError:
                        return None

                attempts = [pool.submit(claim, codex, "telegram", "codex", "Apogeus"),
                            pool.submit(claim, kimi, "provider", "kimi", "apogeus/providers.py")]
                self.assertEqual(sum(attempt.result() is not None for attempt in attempts), 1)
            record, = codex.tasks()
            codex.done(record["id"], record["agent"], "коммит готов")
            kimi.claim("tests", "kimi", ["apogeus/providers.py"])
            direct = codex.send("codex", "kimi", "tests", "Проверь интерфейс")
            everyone = kimi.send("kimi", "all", None, "Готово")
            self.assertEqual([m["id"] for m in codex.messages("codex", 0, None)], [everyone["id"]])
            self.assertEqual([m["id"] for m in kimi.messages("kimi", 0, "tests")], [direct["id"]])
            self.assertEqual([m["id"] for m in kimi.messages("kimi", direct["id"], None)], [everyone["id"]])


class ExternalPatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        transfer_git(self.repo, "init", "-q")
        (self.repo / "shared.txt").write_text("first\n", encoding="utf-8")
        fixtures = {
            "tools/deploy.py": "# deployment fixture\n",
            "modules/installed/addon/module.py": "# module fixture\n",
            "modules/legacy/module.toml": 'id = "legacy"\nname = "Legacy"\nstatus = "active"\n'
                                          'tier = "system"\nhypothesis = "fixture"\ncreated = "2024-01-01"\n',
        }
        for path, contents in fixtures.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents, encoding="utf-8")
        self.commit(self.repo, "base")
        transfer_git(self.repo, "tag", "v1")
        self.agent = self.root / "agent"
        transfer_git(self.root, "clone", "--no-local", str(self.repo), str(self.agent))
        self.home = self.root / "home"
        (self.home / "config").mkdir(parents=True)
        self.inbox = self.root / "shared" / "intake"
        config = {"repo": str(self.repo), "external_inbox": str(self.inbox),
                  "worktrees": str(self.root / "worktrees")}
        (self.home / "config" / "apogeus.toml").write_text(
            "[dev]\n" + "\n".join(f"{key} = {json.dumps(value)}" for key, value in config.items()),
            encoding="utf-8")
        self.state("v1")
        self.proposals = Proposals(Config.load(self.home).data_dir)
        self.notes = Mock()
        self.improver = Improver(Config.load(self.home), self.proposals, self.notes, Mock())
        self.improver._run_tests = Mock(return_value=(0, "OK"))
        self.improver._tag_and_deploy = Mock(return_value="ship")

    def commit(self, repo, message):
        transfer_git(repo, "add", "-A")
        transfer_git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
                     "commit", "-qm", message)

    def state(self, tag, pending=None):
        (self.home / "deploy.json").write_text(json.dumps({"current": tag, "pending": pending}),
                                             encoding="utf-8")

    def submit(self):
        return publish(self.inbox, self.agent, "v1", agent="kimi", task="delivery",
                       title="Правка доставки", summary="Проверил тесты")

    def wait_worker(self):
        for worker in threading.enumerate():
            if worker.name == "external-1":
                worker.join(10)
        self.assertIsNone(self.improver.busy)

    def test_waits_for_deployment_and_verifies_on_actual_new_tag(self):
        (self.agent / "agent.txt").write_text("external\n", encoding="utf-8")
        self.commit(self.agent, "external")
        request = self.submit()
        self.state("v1", {"tag": "v2"})
        self.improver.pump()
        self.assertEqual(self.proposals.get(1)["external_phase"], "queued")
        self.assertIsNone(self.improver.busy)
        (self.inbox / request["id"] / "receipt.json").unlink()
        self.improver.pump()
        self.assertEqual(len(self.proposals.all()), 1)
        (self.repo / "prod.txt").write_text("released\n", encoding="utf-8")
        self.commit(self.repo, "new production")
        transfer_git(self.repo, "tag", "v2")
        self.state("v2")
        self.improver.busy = 9
        self.improver.pump()
        self.assertEqual(self.proposals.get(1)["external_phase"], "queued")
        self.improver.busy = None
        self.improver.pump()
        self.wait_worker()
        p = self.proposals.get(1)
        self.assertEqual((p["external_phase"], p["base"]), ("awaiting_tests", "v2"), p.get("error"))
        self.assertTrue((Path(p["worktree"]) / "prod.txt").exists())
        self.assertIn(b"agent.txt", self.improver.diff(1))
        self.improver._run_tests.assert_not_called()
        self.assertIn("не готово", self.improver.ship(1))
        app = App(quiet_home(self.home), provider=EchoProvider())
        app.assistant.improver = self.improver
        self.assertIn("Запустил", app.assistant.handle("/verify 1"))
        self.wait_worker()
        self.improver._run_tests.assert_called_once_with(Path(p["worktree"]))
        self.assertEqual(self.proposals.get(1)["status"], "ready")
        same_title = self.proposals.add(p["title"], "Независимая внутренняя задача", "owner")
        self.assertNotEqual(same_title["id"], p["id"])
        self.assertIsNone(self.improver.already_done(same_title))
        self.assertEqual(self.improver.ship(1, p["build"]), "ship")
        transfer_git(self.repo, "tag", "v3")
        self.state("v3")
        self.assertIn("новая проверка", self.improver.ship(1, p["build"]))
        self.assertEqual(self.proposals.get(1)["external_phase"], "queued")
        self.improver._tag_and_deploy.assert_called_once()

    def test_conflict_keeps_bundle_and_does_not_run_tests(self):
        (self.agent / "shared.txt").write_text("external\n", encoding="utf-8")
        self.commit(self.agent, "external")
        request = self.submit()
        (self.repo / "shared.txt").write_text("production\n", encoding="utf-8")
        self.commit(self.repo, "conflict")
        transfer_git(self.repo, "tag", "v2")
        self.state("v2")
        self.improver.pump()
        self.wait_worker()
        self.assertEqual(self.proposals.get(1)["status"], "failed")
        self.assertTrue((self.inbox / request["id"] / "change.bundle").exists())
        self.assertEqual((self.repo / "shared.txt").read_text(encoding="utf-8"), "production\n")
        self.improver._run_tests.assert_not_called()

    def test_prepare_blocks_protected_rename_endpoints_and_module_changes(self):
        (self.agent / "tools/deploy.py").rename(self.agent / "notes.txt")
        (self.agent / "shared.txt").rename(self.agent / "tools/SUPERVISOR.PY")
        (self.agent / "modules/installed/addon/module.py").unlink()
        system = self.agent / "modules/System/core"
        system.mkdir(parents=True)
        (system / "module.py").write_text("# fixture\n", encoding="utf-8")
        self.commit(self.agent, "sample changes")
        request = self.submit()
        self.improver.pump()
        self.wait_worker()
        proposal = self.proposals.get(1)
        self.assertEqual((proposal["status"], proposal["external_phase"]), ("failed", "failed"))
        for name in ("tools/deploy.py", "tools/supervisor.py", "addon", "core"):
            self.assertIn(name, proposal["error"])
        self.assertFalse(any(self.improver.worktrees.iterdir()))
        receipt = json.loads((self.inbox / request["id"] / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["state"], "failed")
        self.assertTrue((self.inbox / request["id"] / "change.bundle").is_file())
        self.assertEqual(sha(self.repo, "HEAD"), sha(self.repo, "v1"))
        self.improver._run_tests.assert_not_called()
        self.improver._tag_and_deploy.assert_not_called()

    def test_stored_candidates_rechecked_before_tests_and_ship(self):
        (self.agent / "modules/legacy/module.toml").rename(self.agent / "legacy.txt")
        self.commit(self.agent, "remove legacy manifest")
        request = self.submit()
        self.improver.collect_external()
        for phase in ("awaiting_tests", "ready"):
            with self.subTest(phase=phase):
                self.proposals.update(1, external_phase=phase, status="new" if phase == "awaiting_tests" else "ready",
                                      worktree=str(self.agent), base="v1", base_sha=request["base"],
                                      candidate_sha=request["commit"], build=request["commit"][:8])
                if phase == "awaiting_tests":
                    self.improver.verify_external(1)
                    self.wait_worker()
                else:
                    self.assertIn("legacy", self.improver.ship(1, request["commit"][:8]))
                proposal = self.proposals.get(1)
                self.assertEqual((proposal["status"], proposal["external_phase"]), ("failed", "failed"))
                self.assertIn("legacy", proposal["error"])
                self.improver._run_tests.assert_not_called()
                self.improver._tag_and_deploy.assert_not_called()

    def test_uncommitted_agent_changes_are_not_published(self):
        (self.agent / "shared.txt").write_text("uncommitted\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "закоммить"):
            self.submit()
        self.assertFalse(self.inbox.exists())

    def test_unavailable_external_folder_does_not_stop_native_queue(self):
        from unittest.mock import patch

        pending = self.proposals.add("Внутренняя задача", "Правка текста", "owner")
        self.proposals.update(pending["id"], queued=1)
        self.improver.start_build = Mock(return_value="запустил")
        with patch("apogeus.selfdev.external_changes.request_ids", side_effect=PermissionError):
            self.improver.pump()
        self.improver.start_build.assert_called_once_with(pending["id"], auto=False)

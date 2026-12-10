"""Remote patch jobs negotiate evidence independently of the desktop catalog version."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apogeus.config import Config
from apogeus.llm.coderunner import CodeRunResult
from apogeus.permissions import Permissions
from apogeus.selfdev.workspace import ProjectManager, WorkspaceError
from tools.desktop_models import handle


class DesktopPatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "project"
        self.folder.mkdir()
        self.perm = Permissions(self.root / "owner")
        self.ws = ProjectManager(self.root / "state", permissions=self.perm)
        self.device = "test-desktop"
        self.machine = self.ws.announce_machine(device_id=self.device, hostname="desktop")[0]["id"]
        self.poll()
        project = self.ws.create_project("Demo", machine_id=self.machine, path=str(self.folder))
        self.tid = self.ws.create_thread(project["id"], model_id="codex")["id"]
        self.contract = {"path": "result.md", "contains": "verified"}

    def poll(self, result=None, **kw):
        return self.ws.executor_exchange(self.device, self.machine, True, result, **kw)

    def queue(self):
        self.poll(patch_contract=True)
        req = self.ws.request_run(self.tid, "Update the result", patch=self.contract)
        self.perm.confirm(req.pending_id)
        return self.poll(patch_contract=True)["job"]

    def test_explicit_poll_capability_and_downgrade(self):
        with patch("tools.desktop_models.discover_providers", return_value=[]):
            advertised = handle(self.root / "client", {"action": "discover"})
        self.assertIs(advertised["patch_contract"], True)
        for protocol in (1, 2, 3):
            with self.subTest(protocol=protocol):
                self.poll(protocol=protocol)
                with self.assertRaises(WorkspaceError):
                    self.ws.request_run(self.tid, "Update", patch=self.contract)
        with self.assertRaises(WorkspaceError):
            self.poll(patch_contract="true")
        job = self.queue()
        for protocol in (1, 2, 3):
            self.assertIsNone(self.poll(protocol=protocol)["job"])
        self.assertEqual(self.poll(patch_contract=True)["job"], job)

    def test_verified_new_file_without_git_survives_remote_round_trip(self):
        job = self.queue()
        self.assertEqual(job["patch"], self.contract)

        def write_target(folder, prompt, **kwargs):
            self.assertEqual(folder, self.folder)
            self.assertEqual(kwargs["via"], "codex")
            (folder / "result.md").write_text("verified", encoding="utf-8")
            return CodeRunResult("Done", cost_usd=0.07, runner_id="codex")

        home = self.root / "client"
        with patch("apogeus.llm.coderunner.CodeRouter.run", side_effect=write_target) as runner:
            result = handle(home, {**job, "action": "run"})
        runner.assert_called_once()
        self.assertEqual(result["changed_files"], ["result.md"])
        self.assertTrue(result["target_changed"])
        self.assertEqual(result["result_kind"], "changed")
        self.assertFalse(result["failed"])
        with (Config.load(home).data_dir / "logs" / "model.jsonl").open(encoding="utf-8") as log:
            self.assertEqual(json.loads(log.readlines()[-1])["cost_usd"], 0.07)
        result["run_id"] = job["run_id"]
        for _ in range(2):
            self.assertEqual(self.poll(result, patch_contract=True)["ack"], job["run_id"])
        thread = self.ws.get_thread(self.tid)
        self.assertEqual(len(thread["runs"]), 1)
        run = thread["runs"][0]
        self.assertEqual((run["status"], run["result_kind"], run["changed_files"]),
                         ("completed", "changed", ["result.md"]))

    def test_incomplete_or_downgraded_result_fails_closed(self):
        results = [
            (True, {"text": "finished"}),
            (True, {"text": "finished", "failed": False, "result_kind": "changed"}),
            (True, {"text": "failed", "failed": True}),
            (True, {"text": "failed", "failed": True, "result_kind": "check_failed", "target_changed": False}),
            (False, {"text": "finished", "failed": False, "result_kind": "changed",
                     "reason": "target_changed", "target_changed": True}),
        ]
        for capability, fields in results:
            with self.subTest(fields=fields, capability=capability):
                job = self.queue()
                self.poll({"run_id": job["run_id"], **fields}, patch_contract=capability)
                run = self.ws.get_thread(self.tid)["runs"][-1]
                self.assertEqual(run["status"], "failed")
                self.assertNotIn(run["result_kind"], ("changed", "already_satisfied", "answer"))
                self.assertTrue(run["reason"])
                self.assertFalse(self.ws.snapshot()["locks"])

    def test_diagnostic_uses_same_desktop_connection_and_remaining_budget(self):
        job = self.queue()
        home = self.root / "client"
        with patch("apogeus.llm.coderunner.CodeRouter.run", side_effect=[
                CodeRunResult("Done", cost_usd=1.94, runner_id="codex"),
                CodeRunResult("{}", cost_usd=0.01, runner_id="codex")]) as runner:
            result = handle(home, {**job, "action": "run"})
        first, diagnostic = runner.call_args_list
        self.assertEqual((first.kwargs["via"], diagnostic.kwargs["via"]), ("codex", "codex"))
        self.assertLessEqual(diagnostic.kwargs["timeout_s"], 60)
        self.assertAlmostEqual(diagnostic.kwargs["budget_usd"], 0.06)
        self.assertAlmostEqual(result["cost_usd"], 1.95)
        self.poll({**result, "run_id": job["run_id"]}, patch_contract=True)
        run = self.ws.get_thread(self.tid)["runs"][-1]
        self.assertEqual((run["status"], run["result_kind"]), ("failed", "no_result"))
        self.assertEqual(run["access"]["scope"], "separate_diagnostic_run")

    def test_plain_answer_from_legacy_desktop(self):
        self.perm.confirm(self.ws.request_run(self.tid, "Explain the project").pending_id)
        job = self.poll()["job"]
        self.assertNotIn("patch", job)
        self.poll({"run_id": job["run_id"], "text": "Notes"})
        run = self.ws.get_thread(self.tid)["runs"][-1]
        self.assertEqual((run["status"], run["result_kind"]), ("completed", "answer"))

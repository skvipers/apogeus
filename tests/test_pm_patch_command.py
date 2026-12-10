"""Patch contracts enter through the owner command and HTTP API and reach the real workspace."""
import asyncio
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock

from apogeus.app import App
from apogeus.llm.coderunner import CodeRunResult, CodexCodeRunner
from apogeus.llm.providers import EchoProvider
from tests.test_modules import quiet_home

try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
except ImportError:
    TestClient = None


class ProjectPatchCommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.app = App(quiet_home(root / "home"), provider=EchoProvider())
        self.addCleanup(lambda: self.app.memory._db and self.app.memory._db.close())
        self.folder = root / "проект"
        self.folder.mkdir()
        ws = self.app.workspace
        self.router = ws.code_router = Mock()
        self.router.available_runners.return_value = {"codex": CodexCodeRunner("codex")}
        self.done = threading.Event()
        ws.notify = lambda message: self.done.set()
        self.project = ws.create_project("Demo", path=str(self.folder))["id"]
        self.tid = ws.create_thread(self.project, model_id="codex")["id"]

    def confirm(self, reply):
        self.assertTrue(reply.buttons, reply.text)
        confirmation = reply.buttons[0][0][1]
        self.assertTrue(confirmation.startswith("perm:yes:"))
        self.done.clear()
        outcome, _ = self.app.assistant.handle_callback(confirmation)
        self.assertTrue(self.done.wait(4), outcome.text)
        return self.app.workspace.get_thread(self.tid)["runs"][-1]

    def test_run_and_continue_preserve_quoted_paths_literal_and_task(self):
        target = self.folder / "текст с пробелами.md"
        guide = self.folder / "мои правила" / "SKILL.md"
        guide.parent.mkdir()
        guide.write_text("Use the agreed format.", encoding="utf-8")
        contract = {"path": target.name, "contains": "слово и число 7", "skill": "мои правила/SKILL.md"}
        options = f"""--patch "{target.name}" --contains '{contract["contains"]}' --skill "{contract["skill"]}" -- """
        task = 'Сохрани фразу "как есть" -- точно.'
        reply = self.app.assistant.handle_full(f"/pm run {self.tid} {options}{task}")
        for value in contract.values():
            self.assertIn(value, reply.text)
        self.assertFalse(target.exists())
        self.router.run.assert_not_called()

        def write(folder, prompt, **kwargs):
            self.assertEqual(folder, self.folder)
            self.assertIn(task, prompt)
            self.assertIn(guide.parent.name, prompt)
            target.write_text(contract["contains"], encoding="utf-8")
            return CodeRunResult("Готово", runner_id="codex")

        self.router.run.side_effect = write
        first = self.confirm(reply)
        self.assertEqual((first["status"], first["result_kind"], first["patch"], first["changed_files"]),
                         ("completed", "changed", contract, [target.name]))
        self.assertEqual(first["task"], task)
        self.router.run.side_effect = None
        self.router.run.return_value = CodeRunResult("Уже записано", runner_id="codex")
        second = self.confirm(self.app.assistant.handle_full(f"/pm continue {self.project} {options}Проверь снова"))
        self.assertEqual((second["status"], second["result_kind"], second["patch"], second["changed_files"]),
                         ("completed", "already_satisfied", contract, []))
        self.assertEqual(self.router.run.call_count, 2)

    def test_plain_review_and_empty_turn_keep_their_own_result_kinds(self):
        self.router.run.return_value = CodeRunResult("Проверил: всё в порядке", runner_id="codex")
        review = self.confirm(self.app.assistant.handle_full(f"/pm run {self.tid} /review"))
        self.assertTrue(self.router.run.call_args.kwargs["review"])
        self.assertEqual(review["result_kind"], "answer")
        self.assertNotIn("patch", review)
        self.router.run.return_value = CodeRunResult("", runner_id="codex")
        empty = self.confirm(self.app.assistant.handle_full("/pm continue Посмотри ещё раз"))
        self.assertEqual(empty["result_kind"], "no_result")
        self.assertNotIn("patch", empty)


@unittest.skipUnless(TestClient, "aiohttp not installed")
class ProjectPatchHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def test_thread_run_validates_contract_and_returns_persisted_evidence(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
            core = ChannelApp(quiet_home(root / "home"), provider_kind="echo")
            cleanup.callback(lambda: core.memory._db and core.memory._db.close())
            folder = root / "project"
            folder.mkdir()
            ws = core.workspace
            project = ws.create_project("API", path=str(folder))
            tid = ws.create_thread(project["id"], model_id="codex")["id"]
            ws.code_router = Mock()
            ws.code_router.run.return_value = CodeRunResult("Есть", runner_id="codex")
            token = "test-only" * 5
            headers = {"Authorization": "Bearer " + token}
            contract = {"path": "notes.md", "contains": "existing"}
            (folder / "notes.md").write_text("existing", encoding="utf-8")
            async with TestClient(TestServer(application(core, token))) as http:
                async def post(path, payload, key, status):
                    pending = asyncio.create_task(http.post("/api/v1/" + path, json=payload,
                                                  headers={**headers, "Idempotency-Key": key}))
                    async with asyncio.timeout(4):
                        while not pending.done():
                            core.pump()
                            await asyncio.sleep(.01)
                    response = pending.result()
                    self.assertEqual(response.status, status, await response.text())
                    return await response.json()

                route = f"workspace/threads/{tid}"
                await post(route + "/run", {"task": "Check", "patch": {"path": "../bad.md"}}, "bad", 422)
                self.assertEqual(ws.get_thread(tid)["runs"], [])
                body = await post(route + "/run", {"task": "Check", "patch": contract, "sync": True}, "valid", 202)
                ws.code_router.run.assert_not_called()
                await post(f"actions/{body['action_id']}/decision", {"choice": "once"}, "confirm", 200)
                response = await http.get("/api/v1/" + route, headers=headers)
                self.assertEqual(response.status, 200)
                run = (await response.json())["runs"][-1]
                self.assertEqual((run["status"], run["patch"], run["result_kind"]),
                                 ("completed", contract, "already_satisfied"))

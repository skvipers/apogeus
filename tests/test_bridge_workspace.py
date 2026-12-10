"""Integration tests for Bridge Owner API workspace endpoints (Proposal #116)."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
    _HAS_AIOHTTP = True
except ImportError:
    _HAS_AIOHTTP = False


@unittest.skipUnless(_HAS_AIOHTTP, "aiohttp not installed")
class BridgeWorkspaceApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_project_template_creation_is_idempotent(self):
        with tempfile.TemporaryDirectory() as home:
            token = "test-only" * 5
            core = ChannelApp(home, provider_kind="echo")
            dest = Path(home) / "new-project"
            headers = {"Authorization": "Bearer " + token, "Idempotency-Key": "project-template"}
            body = {"name": "Visual", "path": str(dest), "template": "visual"}
            try:
                async with TestClient(TestServer(application(core, token))) as http:
                    ids = []
                    for _ in range(2):
                        task = asyncio.create_task(http.post("/api/v1/workspace/projects", json=body, headers=headers))
                        async with asyncio.timeout(4):
                            while not task.done():
                                core.pump()
                                await asyncio.sleep(.01)
                        response = task.result()
                        self.assertEqual(response.status, 201, await response.text())
                        ids.append((await response.json())["project"]["id"])
                    self.assertEqual(ids[0], ids[1])
                    self.assertTrue((dest / "reviews/checklist.md").is_file())
                    self.assertEqual(len(core.workspace.list_projects()), 1)
            finally:
                if core.memory._db:
                    core.memory._db.close()

    async def test_workspace_crud_phone_continue_conflict_offline_and_confirm(self):
        with tempfile.TemporaryDirectory() as home:
            token = "test-only" * 5
            core = ChannelApp(home, provider_kind="echo")
            proj_dir = Path(home) / "demo_repo"
            proj_dir.mkdir()
            ran = []
            contexts = []

            def run_project(project, thread, handoff, task):
                ran.append((thread["id"], task))
                contexts.append((thread["model_id"], handoff))
                return {"summary": f"done:{task}", "changed_files": ["a.py"]}

            core.workspace.runner_fn = run_project
            headers = {"Authorization": "Bearer " + token}
            try:
                async with TestClient(TestServer(application(core, token))) as http:
                    base = "/api/v1/"

                    async def write(path, data, key, method="POST", expected=200):
                        task = asyncio.create_task(
                            http.request(
                                method,
                                base + path,
                                json=data,
                                headers={**headers, "Idempotency-Key": key},
                            )
                        )
                        async with asyncio.timeout(4):
                            while not task.done():
                                core.pump()
                                await asyncio.sleep(0.01)
                        resp = task.result()
                        self.assertEqual(resp.status, expected, await resp.text())
                        return await resp.json()

                    # 1. Create a project and an offline laptop machine
                    p_res = await write(
                        "workspace/projects",
                        {"name": "Aethon", "path": str(proj_dir), "goal": "Модуль 116"},
                        "ws-p1",
                        expected=201,
                    )
                    pid = p_res["project"]["id"]
                    await write(
                        "workspace/machines",
                        {"id": "laptop", "label": "Ноут", "kind": "remote", "status": "offline"},
                        "ws-m1",
                        expected=201,
                    )
                    await write(
                        "workspace/projects",
                        {"project_id": pid, "action": "bind", "machine_id": "laptop", "path": "/work/aethon"},
                        "ws-bind",
                        expected=201,
                    )

                    second = str(Path(home) / "second")
                    add = {"project_id": pid, "action": "bind", "append": True,
                           "machine_id": "main", "path": second, "expected_path": ""}
                    for key in ("ws-second", "ws-second", "ws-second-retry"):
                        result = await write("workspace/projects", add, key, expected=201)
                        binding = result["project"]["bindings"]["main"]
                        self.assertEqual((binding["path"], binding["additional_paths"]), (str(proj_dir), [second]))
                    await write("workspace/projects", dict(add, machine_id="laptop"), "ws-add-offline", expected=409)
                    folder_chat = await write("workspace/threads/start", {
                        "project_id": pid, "machine_id": "main", "folder_path": second, "text": "Вторая папка"
                    }, "ws-start-second", expected=201)
                    self.assertEqual(folder_chat["thread"]["folder_path"], second)

                    # 2. Create a thread on main and a thread on offline laptop
                    t_main = (
                        await write(
                            "workspace/threads",
                            {"project_id": pid, "title": "Основная ветка", "origin": "pc"},
                            "ws-t1",
                            expected=201,
                        )
                    )["thread"]
                    t_lap = (
                        await write(
                            "workspace/threads",
                            {"project_id": pid, "title": "На ноуте", "machine_id": "laptop"},
                            "ws-t2",
                            expected=201,
                        )
                    )["thread"]

                    # 3. Run on offline laptop -> 409 without queueing
                    await write(
                        f"workspace/threads/{t_lap['id']}/run",
                        {"task": "починить", "origin": "phone"},
                        "ws-run-off",
                        expected=409,
                    )

                    # 4. Message from phone and switch model in t_main
                    await write(
                        f"workspace/threads/{t_main['id']}/message",
                        {"text": "Продолжаем с телефона", "origin": "phone"},
                        "ws-msg",
                        expected=201,
                    )
                    await write(
                        f"workspace/threads/{t_main['id']}/model",
                        {"model_id": "default"},
                        "ws-mod",
                    )

                    # 5. Request run on main -> 202 + action_id -> approve via actions/<id>/decision
                    run_req = await write(
                        f"workspace/threads/{t_main['id']}/run",
                        {"task": "проверить сборку", "origin": "phone", "sync": True},
                        "ws-run-ok",
                        expected=202,
                    )
                    aid = run_req["action_id"]
                    self.assertTrue(aid)
                    await write(f"actions/{aid}/decision", {"choice": "once"}, "ws-approve")
                    self.assertEqual(ran, [(t_main["id"], "проверить сборку")])

                    # 6. GET /workspace, /workspace/projects/<id>/resume, /workspace/threads/<id>
                    r_ws = await http.get(base + "workspace", headers=headers)
                    self.assertEqual(r_ws.status, 200)
                    ws_data = await r_ws.json()
                    self.assertEqual(len(ws_data["projects"]), 1)

                    r_res = await http.get(base + f"workspace/projects/{pid}/resume", headers=headers)
                    self.assertEqual(r_res.status, 200)
                    res_data = await r_res.json()
                    self.assertEqual(res_data["most_recent"]["id"], t_main["id"])

                    r_thr = await http.get(base + f"workspace/threads/{t_main['id']}", headers=headers)
                    self.assertEqual(r_thr.status, 200)
                    thr_data = await r_thr.json()
                    self.assertEqual(thr_data["runs"][-1]["changed_files"], ["a.py"])

                    # 7. Current machine main cannot be deleted (409), while remote laptop can be deleted with force=True
                    await write("workspace/machines/main/delete", {}, "ws-del-main", expected=409)
                    await write("workspace/machines/laptop/delete", {}, "ws-del-lap-conflict", expected=409)
                    del_res = await write("workspace/machines/laptop/delete", {"force": True}, "ws-del-lap-ok")
                    self.assertEqual(del_res["removed"]["deleted"], "laptop")
                    self.assertFalse(any(m["id"] == "laptop" for m in del_res["machines"]))

                    payload = {"project_id": pid, "text": "Проверить сборку\nПод Windows"}
                    started = await write("workspace/threads/start", payload, "first-msg", expected=201)
                    retry = await write("workspace/threads/start", payload, "first-msg", expected=201)
                    self.assertEqual(started["thread"]["id"], retry["thread"]["id"])
                    self.assertEqual(started["thread"]["title"], "Проверить сборку")
                    self.assertEqual([m["text"] for m in retry["thread"]["messages"]], [payload["text"]])

                    chat_id = started["thread"]["id"]
                    self.assertEqual(started["action_id"], retry["action_id"])
                    await write(f"actions/{started['action_id']}/decision", {"choice": "once"}, "start-ok")

                    async def completed_turns(count):
                        async with asyncio.timeout(4):
                            while True:
                                view = await (await http.get(base + f"workspace/threads/{chat_id}", headers=headers)).json()
                                if len(view["messages"]) == count and view["messages"][-1]["role"] == "assistant":
                                    return view["messages"]
                                await asyncio.sleep(0.01)

                    self.assertEqual((await completed_turns(2))[-1]["source"], {"kind": "agent"})
                    await write(f"workspace/threads/{chat_id}/model", {"model_id": "default"}, "switch")
                    follow = await write(f"workspace/threads/{chat_id}/message", {"text": "continue"}, "next", expected=201)
                    await write(f"actions/{follow['action_id']}/decision", {"choice": "once"}, "next-ok")
                    turns = await completed_turns(5)
                    self.assertEqual([m["text"] for m in turns if m["role"] in ("owner", "assistant")],
                                     [payload["text"], "done:" + payload["text"], "continue", "done:continue"])

                    self.assertEqual(contexts[-1][0], "default")
                    self.assertIn("done:", contexts[-1][1])

                    # 8. Auto-register laptop via /workspace/machines/announce
                    ann = await write(
                        "workspace/machines/announce",
                        {"hostname": "WorkLaptop", "os": "windows"},
                        "ws-ann-1",
                    )
                    self.assertEqual(ann["machine"]["id"], "worklaptop")
                    self.assertTrue(ann["machine"]["is_current"])
                    self.assertFalse(ann["machine"]["is_server"])
                    main_from_lap = next(m for m in ann["machines"] if m["id"] == "main")
                    self.assertTrue(main_from_lap["is_server"])
                    self.assertFalse(main_from_lap["is_current"])
            finally:
                if core.memory._db:
                    core.memory._db.close()


if __name__ == "__main__":
    unittest.main()

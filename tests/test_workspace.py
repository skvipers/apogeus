"""Тесты модуля управления проектами (доработка №116): стабильные ID, машины, блокировки папок,
смена модели с portable handoff, подтверждения, перенос между машинами и «Первый тест»."""
from __future__ import annotations

import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from apogeus.app import App
from apogeus.llm.coderunner import CodexCodeRunner
from apogeus.llm.providers import EchoProvider
from apogeus.permissions import Permissions
from apogeus.selfdev.workspace import (
    AmbiguousTargetError,
    FolderBusyError,
    MachineOfflineError,
    ProjectManager,
    WorkspaceError,
)


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=path, check=True)
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)


class WorkspaceCoreTests(unittest.TestCase):
    def test_delivery_failure_is_logged_after_the_run_result_is_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = App(Path(tmp), provider=EchoProvider("ok"))
            ws = app.workspace
            project = ws.create_project("Demo", path=tmp)
            tid = ws.create_thread(project["id"])["id"]
            ws.notify = Mock(side_effect=OSError("private-marker"))
            for failed, expected in ((False, "completed"), (True, "failed")):
                ws.runner_fn = Mock(return_value={"summary": "fixture", "failed": failed})
                request = ws.request_run(tid, "task", sync=True)
                app.permissions.confirm(request.pending_id)
                run = ws.get_thread(tid)["runs"][-1]
                self.assertEqual(run["status"], expected)
                log = app.error_log.read_text(encoding="utf-8")
                for value in ("workspace.notify", run["run_id"], tid, "OSError"):
                    self.assertIn(value, log)
                self.assertNotIn("private-marker", log)
            self.assertEqual(ws.notify.call_count, 2)

    def test_neon_remote_catalog_and_thread_effort_reach_desktop_executor(self):
        from unittest.mock import patch
        from tools.desktop_models import handle

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            perm = Permissions(root)
            ws = ProjectManager(root / "ws", permissions=perm)
            device = "synthetic-pc"
            mid = ws.announce_machine(device_id=device, hostname="desktop")[0]["id"]
            options = [{"id": "thinking_level", "values": ["low", "high"], "default": "high"}]
            model = "gemini-4-neon"
            catalog = [{"kind": "antigravity", "status": "ready", "models": [{"id": model, "options": options}]}]
            ws.executor_exchange(device, mid, False, None, catalog, protocol=3)
            ag = next(m for m in ws.executor_catalog() if m["id"] == mid)["provider_catalog"][0]
            self.assertEqual(ag["models"][0]["options"], [{**options[0], "id": "thought_level"}])
            ws.project_connection(mid, {"id": "neon", "kind": "antigravity", "model": model, "thinking_level": "high"})
            project = ws.create_project("Remote", machine_id=mid, path=str(root))
            thread = ws.create_thread(project["id"], model_id="neon")
            self.assertTrue(thread["effort_available"])
            self.assertEqual(thread["effort_levels"], ["low", "high"])
            with self.assertRaises(WorkspaceError):
                ws.thread_control(thread["id"], {"effort": "xhigh"})
            ws.thread_control(thread["id"], {"effort": "low"})
            perm.confirm(ws.request_run(thread["id"], "fixture").pending_id)
            job = ws.executor_exchange(device, mid, False, None, protocol=3)["job"]
            self.assertEqual((job["effort"], job["connection"]["thought_level"]), ("low", "low"))
            with (patch("apogeus.llm.coderunner.find_antigravity", return_value=("stub", [])),
                  patch("apogeus.llm.coderunner.ask_acp", return_value={"text": "ok"}) as acp):
                result = handle(root, {**job, "action": "run"})
            self.assertFalse(result["failed"])
            self.assertEqual(acp.call_args.kwargs["session_options"], {"thought_level": "low"})
            connections = next(m for m in ws.executor_catalog() if m["id"] == mid)["project_connections"]
            self.assertEqual(connections["neon"]["thought_level"], "high")

    def test_remote_project_never_uses_server_catalog_or_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            router = Mock()
            lookup = Mock(return_value=[])
            ws = ProjectManager(root / "ws", permissions=Permissions(root), code_router=router,
                                known_projects_fn=lookup)
            ws.upsert_machine("laptop", status="online")
            project = ws.create_project("Demo", machine_id="laptop")
            lookup.assert_not_called()
            ws.bind_folder(project["id"], "laptop", "/work/demo")
            thread = ws.create_thread(project["id"], first_message="hello")
            self.assertEqual((thread["machine_id"], thread["model_id"]), ("laptop", ""))
            with self.assertRaises(WorkspaceError):
                ws.request_run(thread["id"], "hello")
            self.assertFalse(router.mock_calls)

    def test_executor_restart_device_binding_and_result_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            perm = Permissions(root)
            ws = ProjectManager(root / "ws", permissions=perm)
            mid = ws.announce_machine(device_id="desktop-id", hostname="fixture-desktop")[0]["id"]
            ws.executor_exchange("desktop-id", mid, True, None)
            proj = ws.create_project("Remote", machine_id=mid, path="/remote-only")
            thr = ws.create_thread(proj["id"], first_message="read the readme")
            tid = thr["id"]
            ws.thread_control(tid, {"effort": "medium"})
            turn = ws.request_run(tid, "read the readme", message_id=thr["messages"][0]["id"])
            perm.confirm(turn.pending_id, always=True)
            ws = ProjectManager(root / "ws", permissions=perm)
            with self.assertRaises(WorkspaceError):
                ws.executor_exchange("other", mid, True, None)
            job = ws.executor_exchange("desktop-id", mid, True, None)["job"]
            self.assertEqual((job["folder"], job["effort"]), ("/remote-only", "medium"))
            self.assertEqual(ws.executor_exchange("desktop-id", mid, True, None)["job"], job)
            ws.thread_control(tid, {"stop": True})
            self.assertTrue(ws.executor_exchange("desktop-id", mid, True, None)["job"]["cancel"])
            result = {"run_id": job["run_id"], "text": "finished",
                      "command_results": ["unittest: 8 passed"], "changed_files": ["doc.md"]}
            for _ in range(2):
                reply = ws.executor_exchange("desktop-id", mid, True, result)
                self.assertIsNone(reply["job"])
                self.assertEqual(reply["ack"], job["run_id"])
            self.assertEqual([m["text"] for m in ws.get_thread(tid)["messages"]], ["read the readme", "finished"])
            self.assertFalse(ws.snapshot()["locks"])
            completed = ws.get_thread(tid)
            handoff = ws.build_handoff_prompt({}, proj, completed, "continue", target_model="next")
            for value in (job["run_id"], "unittest: 8 passed", "doc.md", "/remote-only"):
                self.assertIn(value, handoff)
            ticket = ws.inspect_project(tid, "read", "README.md")["ticket"]
            view = ws.executor_exchange("desktop-id", mid, True, None)["inspection"]
            self.assertEqual((view["run_id"], view["relative"]), (ticket, "README.md"))
            ws.executor_exchange("desktop-id", mid, True, {"run_id":ticket,"text":"fixture"})
            self.assertEqual(ws.inspect_project(tid, "read", "README.md", ticket), {"text":"fixture"})

    def test_handoff_separates_missing_checks_from_model_claims(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = ProjectManager(root / "ws", permissions=Permissions(root))
            proj = ws.create_project("Demo", path=str(root))
            thread = ws.create_thread(proj["id"], first_message="Keep the existing interface")
            thread["runs"] = [dict(run_id="r42", model_id="old", machine_id="main", status="interrupted",
                                   started_at="2025", summary="all tests passed", error="process interrupted")]
            thread["messages"].extend(dict(id=str(n), role="assistant", text="old repeated prose", ts="2024")
                                      for n in range(28))
            thread["messages"].append(dict(id="late-owner", role="owner", text="keep the new fixture", ts="2026"))
            handoff = ws.build_handoff_prompt({}, proj, thread, "Finish it", target_model="new")
            for value in ("r42", "interrupted", "проверок от исполнителя отсутствуют", "Отчёт предыдущей модели",
                          "Keep the existing interface", "keep the new fixture", "Finish it"):
                self.assertIn(value, handoff)
            self.assertNotIn("old repeated prose", handoff)

    def test_observed_changes_keep_first_filename_and_unicode_in_subfolder(self):
        from apogeus.selfdev.workspace import changed_since, git_inspect_dir, git_snapshot
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "README.md").write_text("dirty", encoding="utf-8")
            self.assertEqual(git_inspect_dir(root)["dirty_files"], ["README.md"])
            folder = root / "папка"
            folder.mkdir()
            before = git_snapshot(folder)
            (folder / "новый файл.md").write_text("data", encoding="utf-8")
            self.assertEqual(changed_since(folder, before), ["папка/новый файл.md"])
            subprocess.run(["git", "add", "."], cwd=folder, check=True)
            subprocess.run(["git", "commit", "-qm", "observed change"], cwd=folder, check=True)
            self.assertEqual(changed_since(folder, before), ["папка/новый файл.md"])

    def test_named_desktop_connections_and_scan_acknowledgement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            perm = Permissions(root)
            ws = ProjectManager(root / "ws", permissions=perm)
            mid = ws.announce_machine(device_id="pc-id", hostname="fixture-desktop")[0]["id"]
            machine = next(m for m in ws.executor_catalog(mid) if m["id"] == mid)
            scan = machine["scan_requested"]
            catalog = [{"kind": "codex", "status": "ready", "suggested_models": ["one"]},
                       {"kind": "claude_code", "status": "needs_auth"}]
            response = ws.executor_exchange("pc-id", mid, True, None, catalog, scan, 2)
            self.assertFalse(response["scan"])
            machine = next(m for m in ws.executor_catalog() if m["id"] == mid)
            self.assertEqual(machine["scan_completed"], scan)
            spec = {"id":"custom", "kind":"codex", "model":"one", "create":True}
            ws.project_connection(mid, spec)
            with self.assertRaises(WorkspaceError):
                ws.project_connection(mid, spec)
            pid = ws.create_project("Demo", machine_id=mid, path="/remote-only")["id"]
            tid = ws.create_thread(pid, model_id="custom")["id"]
            request = ws.request_run(tid, "inspect")
            perm.confirm(request.pending_id)
            job = ws.executor_exchange("pc-id", mid, True, None, protocol=2)["job"]
            self.assertEqual((job["provider"], job["model"]), ("codex", "one"))
            self.assertIsNone(ws.executor_exchange("pc-id", mid, True, None)["job"])

    def test_choose_remote_connection_for_existing_server_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            perm = Permissions(root)
            ws = ProjectManager(root / "ws", permissions=perm)
            mid = ws.announce_machine(device_id="desktop", hostname="fixture-pc")[0]["id"]
            ws.executor_exchange("desktop", mid, False, None, [{"kind":"gemini", "status":"ready"}], protocol=3)
            ws.project_connection(mid, {"id":"custom", "kind":"gemini", "model":"fixture",
                                        "path":"/bin/gemini", "limits":{"max_requests_per_day":4}})
            ws.project_connection(mid, {"id":"chat", "kind":"echo"})
            pid = ws.create_project("Demo", path="/old-path")["id"]
            tid = ws.create_thread(pid)["id"]
            request = ws.request_transfer(tid, mid, folder="/desktop-only", model="custom", make_default=True)
            self.assertNotIn(mid, ws.resolve_project(pid)["bindings"])
            perm.confirm(request.pending_id)
            thr = ws.get_thread(tid)
            self.assertEqual((thr["machine_id"], thr["folder_path"], thr["model_id"]), (mid, "/desktop-only", "custom"))
            self.assertEqual(thr["executor_models"], ["custom"])
            self.assertEqual(ws.create_thread(pid)["machine_id"], mid)
            perm.confirm(ws.request_run(tid, "inspect").pending_id)
            job = ws.executor_exchange("desktop", mid, False, None, protocol=3)["job"]
            self.assertEqual(job["connection"]["limits"]["max_requests_per_day"], 4)
            self.assertEqual(job["connection"]["path"], "/bin/gemini")
            ticket = ws.machine_model_action(mid, "test", "chat", request_key="one")["ticket"]
            self.assertEqual(ws.machine_model_action(mid, "test", "chat", request_key="one")["ticket"], ticket)
            with self.assertRaises(WorkspaceError):
                ws.executor_exchange("other", mid, False, {"run_id":ticket,"text":"wrong"}, protocol=3)
            self.assertIsNone(ws.executor_exchange("desktop", mid, False, None, protocol=2)["job"])

    def test_add_and_manage_folders_by_machine_and_observed_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = ProjectManager(Path(tmp) / "ws", permissions=Permissions(Path(tmp)))
            first, second = [ws.announce_machine(device_id=device, hostname="desktop")[0]["id"]
                             for device in ("one", "two")]
            pid = ws.create_project("Demo", machine_id=first, path="/source")["id"]
            original = ws.create_thread(pid, machine_id=first)["id"]
            self.assertNotEqual(first, second)
            for mid in (first, first, second):
                ws.bind_folder(pid, mid, "/extra", append=True, expected_path="")
            self.assertEqual(ws.lookup_bindings(pid, first)[-1]["path"], "/extra")
            renamed, _ = ws.announce_machine(device_id="one", hostname="renamed")
            self.assertEqual(renamed["id"], first)
            extra = ws.create_thread(pid, machine_id=first, folder_path="/extra")["id"]
            ws.bind_folder(pid, first, "/new", expected_path="/extra")
            self.assertEqual(ws.get_thread(extra)["folder_path"], "/new")
            self.assertEqual(ws.get_thread(original)["folder_path"], "/source")
            with self.assertRaises(WorkspaceError):
                ws.create_thread(pid, machine_id=second, folder_path="/new")
            ws.bind_folder(pid, first, "", remove=True, expected_path="/source")
            bindings = ws.resolve_project(pid)["bindings"]
            self.assertEqual((bindings[first]["path"], bindings[second]["path"]), ("/new", "/extra"))
            self.assertEqual(ws.get_thread(original)["folder_path"], "")
            self.assertEqual(ws.get_thread(extra)["folder_path"], "/new")
            ws.upsert_machine("away", status="offline", auto_probe=False)
            with self.assertRaises(MachineOfflineError):
                ws.bind_folder(pid, "away", "/extra", append=True)
            self.assertEqual(ws.resolve_project(pid)["bindings"], bindings)

    def test_binding_changes_update_chats_and_detach_without_losing_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            perm = Permissions(root)
            ws = ProjectManager(root / "ws", permissions=perm)
            pid = ws.create_project("Demo", path="/old")["id"]
            tid = ws.create_thread(pid, first_message="hello")["id"]
            pending = ws.request_run(tid, "inspect")
            ws.bind_folder(pid, "main", "/new", expected_path="/old")
            self.assertEqual(ws.get_thread(tid)["folder_path"], "/new")
            self.assertIn("изменились", perm.confirm(pending.pending_id).text)
            with self.assertRaises(WorkspaceError):
                ws.bind_folder(pid, "main", "", remove=True, expected_path="/old")
            ws.bind_folder(pid, "main", "", remove=True, expected_path="/new")
            self.assertEqual(ws.get_thread(tid)["messages"][0]["text"], "hello")
            with self.assertRaises(WorkspaceError):
                ws.inspect_project(tid, "list", "")
            with self.assertRaises(WorkspaceError):
                ws.request_run(tid, "inspect")
            ws.bind_folder(pid, "main", "/restored")
            self.assertEqual(ws.get_thread(tid)["folder_path"], "/restored")

    def test_project_files_read_and_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "repo"
            folder.mkdir()
            (folder / "README.md").write_text("# Example", encoding="utf-8")
            ws = ProjectManager(root / "ws", permissions=Permissions(root))
            project = ws.create_project("Files", path=str(folder))
            tid = ws.create_thread(project["id"])["id"]
            self.assertEqual(ws.inspect_project(tid, "list", "")["entries"], [{"name":"README.md","dir":False}])
            self.assertEqual(ws.inspect_project(tid, "read", "README.md")["text"], "# Example")
            with self.assertRaises(WorkspaceError):
                ws.inspect_project(tid, "read", "../other")

    def test_folder_permission_survives_turn_but_not_project_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            permissions = Permissions(root)
            router = Mock()
            router.available_runners.return_value = {"coder": CodexCodeRunner("coder")}
            router.run.return_value = SimpleNamespace(text="ok", runner_id="coder", is_error=False)
            ws = ProjectManager(root / "ws", permissions=permissions, code_router=router)
            def turn(thread):
                msg = ws.append_message(thread["id"], "owner", "hello")
                return ws.request_run(thread["id"], "hello", sync=True, message_id=msg["id"])
            def create(name):
                project = ws.create_project(name, path=str(root))
                return ws.create_thread(project["id"], model_id="coder")
            thread = create("first")
            first = turn(thread)
            self.assertTrue(permissions.can_always(first.pending_id))
            permissions.confirm(first.pending_id, always=True)
            self.assertEqual(turn(thread).status, "reported")
            self.assertEqual(turn(create("second")).status, "pending")
            self.assertEqual(router.run.call_count, 2)

    def test_first_message_uses_available_task_rule_then_project_preference(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {"workspace.model_rules": [
                {"contains": ["review"], "model": "offline"},
                {"contains": ["review"], "model": "reviewer"},
            ]}
            router = SimpleNamespace(cfg=cfg, select=lambda: [
                SimpleNamespace(id=i) for i in ("primary", "reviewer", "project-default")
            ])
            ws = ProjectManager(root / "workspace", permissions=Permissions(root), code_router=router)
            pid = ws.create_project("Sample", path=str(root))["id"]
            cfg["workspace.project_models"] = {pid: "project-default"}
            for text, model in (("Review changes", "reviewer"), ("Fix the view", "project-default")):
                thread = ws.create_thread(pid, first_message=text, creation_key=text)
                self.assertEqual(thread["model_id"], model)
                replay = ws.create_thread(pid, first_message=text, creation_key=text)
                self.assertEqual(replay, thread)
            self.assertEqual(len(ws.snapshot()["threads"]), 2)

    def test_first_scenario_two_projects_phone_continue_lock_conflict_and_ambiguous_clarification(self):
        """Первый тест из №116: два проекта, работа на main ПК, продолжение с телефона,
        конфликт блокировки папки с указанием чата, продолжение после освобождения и уточнение при двусмысленности."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dir_a = root / "proj_alpha"
            dir_b = root / "proj_beta"
            dir_a.mkdir()
            dir_b.mkdir()

            perms = Permissions(root / "data")
            started = threading.Event()
            release = threading.Event()
            ran_tasks: list[tuple[str, str, str]] = []
            notes: list[str] = []

            def fake_runner(proj, thr, handoff, task):
                ran_tasks.append((thr["id"], thr["machine_id"], task))
                if task == "первый запуск на ПК":
                    started.set()
                    release.wait(timeout=5)
                return {
                    "summary": f"Готово: {task}",
                    "changed_files": ["src/main.py"],
                    "command_results": ["pytest: 5 passed"],
                }

            ws = ProjectManager(
                root / "data" / "workspace",
                permissions=perms,
                home=root,
                notify=notes.append,
                runner_fn=fake_runner,
            )

            # 1. Open two projects bound to main
            pa = ws.create_project("Alpha", path=str(dir_a), goal="Сделать релиз Alpha")
            pb = ws.create_project("Beta", path=str(dir_b), goal="Прототип Beta")
            self.assertTrue(pa["id"].startswith("prj_"))
            self.assertTrue(pb["id"].startswith("prj_"))
            self.assertEqual(pa["default_machine"], "main")

            # Two threads in Alpha sharing one folder (main) + a thread in Beta
            thr_a1 = ws.create_thread(pa["id"], "Фича 1", origin="pc")
            thr_a2 = ws.create_thread(pa["id"], "Фича 2", origin="phone")
            thr_b1 = ws.create_thread(pb["id"], "Задача Beta", origin="pc")
            self.assertEqual(thr_a1["machine_id"], "main")
            self.assertEqual(thr_a2["machine_id"], "main")

            # 2. Start work in Alpha Chat 1 on the main PC (via ASK confirmation)
            out1 = ws.request_run(thr_a1["id"], "первый запуск на ПК", origin="pc")
            self.assertEqual(out1.status, "pending")
            self.assertIn(pa["id"], out1.text)
            self.assertIn(thr_a1["id"], out1.text)
            self.assertIn("main", out1.text)
            self.assertIn(str(dir_a), out1.text)

            perms.confirm(out1.pending_id)
            self.assertTrue(started.wait(timeout=3))

            # 3. Try to resume Alpha Chat 2 in the same folder from phone — lock conflict!
            with self.assertRaises(FolderBusyError) as ctx:
                ws.request_run(thr_a2["id"], "продолжить с телефона", origin="phone")
            self.assertEqual(ctx.exception.lock["thread_id"], thr_a1["id"])
            self.assertIn(thr_a1["id"], str(ctx.exception))
            self.assertIn("Фича 1", str(ctx.exception))

            # 4. Release the folder — Chat 1 completes
            release.set()
            for _ in range(50):
                if not ws.snapshot()["locks"]:
                    break
                threading.Event().wait(0.05)
            self.assertEqual(ws.snapshot()["locks"], [])

            # 5. Request and approve continuing the same thread on the PC from phone
            out2 = ws.request_run(thr_a2["id"], "продолжить с телефона", origin="phone", sync=True)
            self.assertEqual(out2.status, "pending")
            res2 = perms.confirm(out2.pending_id)
            self.assertIn("завершён", res2.text)
            self.assertEqual(ran_tasks[-1], (thr_a2["id"], "main", "продолжить с телефона"))

            # 6. General chat with two active projects and no project specified -> asks to clarify!
            with self.assertRaises(AmbiguousTargetError) as amb:
                ws.resolve_thread_for_continue("")
            self.assertEqual(amb.exception.kind, "проект")
            self.assertEqual({c["id"] for c in amb.exception.candidates}, {pa["id"], pb["id"]})

    def test_offline_machine_rejects_without_queueing_and_rechecks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            perms = Permissions(root / "data")
            online_flag = {"laptop": "offline"}

            ws = ProjectManager(
                root / "data" / "workspace",
                permissions=perms,
                home=root,
                machine_probe=lambda m: online_flag.get(m["id"], "online"),
                runner_fn=lambda p, t, h, task: {"summary": "ok"},
            )
            ws.upsert_machine("laptop", label="Ноутбук", kind="remote", status="offline")
            p = ws.create_project("Game", path=str(root / "g_main"))
            ws.bind_folder(p["id"], "laptop", "/work/game")
            thr = ws.create_thread(p["id"], "Правки на ноуте", machine_id="laptop")

            # Machine offline -> immediate status, not queued and no pending action created
            with self.assertRaises(MachineOfflineError) as ctx:
                ws.request_run(thr["id"], "починить баг", origin="phone")
            self.assertIn("laptop", str(ctx.exception))
            self.assertEqual(perms.list_pending(), [])

            # Recheck reachability: machine woke up
            online_flag["laptop"] = "online"
            checked = ws.check_machine("laptop")
            self.assertEqual(checked["status"], "online")

            out = ws.request_run(thr["id"], "починить баг", origin="phone", sync=True)
            self.assertEqual(out.status, "pending")
            res = perms.confirm(out.pending_id)
            self.assertIn("завершён", res.text)

    def test_model_switch_handoff_and_confirmation_fingerprint_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "repo"
            pdir.mkdir()
            perms = Permissions(root / "data")
            captured_handoffs: list[str] = []

            def fake_runner(proj, thr, handoff, task):
                captured_handoffs.append(handoff)
                return {
                    "summary": f"Сделал {task}",
                    "changed_files": ["apogeus/app.py", "tests/test_workspace.py"],
                    "command_results": ["unittest: OK (100%)"],
                }

            ws = ProjectManager(
                root / "data" / "workspace",
                permissions=perms,
                home=root,
                runner_fn=fake_runner,
            )
            p = ws.create_project("Apogeus", path=str(pdir), goal="Сделать управление проектами")
            thr = ws.create_thread(p["id"], "Реализация 116", model_id="model_a")
            ws.update_project_notes(
                p["id"],
                add_decision="Выбрать формат lock_key",
                next_step="Написать тесты handoff",
                thread_id=thr["id"],
            )

            # First run on model_a
            o1 = ws.request_run(thr["id"], "Шаг 1", sync=True)
            perms.confirm(o1.pending_id)

            # Request a second run on model_a, then switch model to model_b BEFORE approval -> old confirmation invalidated!
            o_stale = ws.request_run(thr["id"], "Шаг 2", sync=True)
            ws.set_thread_model(thr["id"], "model_b")
            stale_res = perms.confirm(o_stale.pending_id)
            self.assertIn("новое подтверждение", stale_res.text)
            self.assertEqual(len(captured_handoffs), 1)

            # New confirmation after model switch succeeds and passes the full handoff!
            o2 = ws.request_run(thr["id"], "Шаг 2", sync=True)
            res2 = perms.confirm(o2.pending_id)
            self.assertIn("завершён", res2.text)
            self.assertEqual(len(captured_handoffs), 2)
            handoff = captured_handoffs[1]
            self.assertIn("model_a → model_b", handoff)
            self.assertIn("Сделать управление проектами", handoff)
            self.assertIn("Выбрать формат lock_key", handoff)
            self.assertIn(thr["id"], handoff)
            self.assertIn("apogeus/app.py", handoff)
            self.assertIn("unittest: OK (100%)", handoff)
            self.assertIn("Шаг 1", handoff)

    def test_transfer_checks_git_branch_and_dirty_and_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_git_repo(repo)
            (repo / "dirty.txt").write_text("uncommitted", encoding="utf-8")

            perms = Permissions(root / "data")
            ws = ProjectManager(root / "data" / "workspace", permissions=perms, home=root)
            ws.upsert_machine("laptop", label="Ноутбук", kind="remote", status="online")
            p = ws.create_project("Demo", path=str(repo))
            ws.bind_folder(p["id"], "laptop", "/home/dev/demo")
            thr = ws.create_thread(p["id"], "Работа над веткой")

            out = ws.request_transfer(thr["id"], "laptop")
            self.assertEqual(out.status, "pending")
            self.assertIn("незакоммиченных файлов: 1", out.text)
            self.assertIn("dirty.txt", out.text)
            # Thread stays on main before confirmation
            self.assertEqual(ws.get_thread(thr["id"])["machine_id"], "main")

            res = perms.confirm(out.pending_id)
            self.assertIn("перенесён на laptop", res.text)
            moved = ws.get_thread(thr["id"])
            self.assertEqual(moved["machine_id"], "laptop")
            self.assertEqual(moved["folder_path"], "/home/dev/demo")

    def test_resume_separates_most_recent_and_most_unfinished_and_slash_pm_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / "config").mkdir(parents=True)
            (home / "config" / "apogeus.toml").write_text(
                '[modules]\ndisabled = ["projects"]\n', encoding="utf-8"
            )
            pdir = root / "proj"
            pdir.mkdir()
            app = App(home, provider=EchoProvider(), send=lambda _x: None)
            try:
                out_new = app.assistant.handle(f"/pm new MyApp {pdir} --goal Выпустить 1.0")
                self.assertIn("Создан проект MyApp", out_new)
                pid = app.workspace.list_projects()[0]["id"]

                t1 = app.workspace.create_thread(pid, "Спорный вопрос")
                app.workspace.update_project_notes(pid, add_decision="SQLite или JSON?", thread_id=t1["id"])
                # Second thread updated later, but has no open decision
                t2 = app.workspace.create_thread(pid, "Мелкая правка")
                app.workspace.append_message(t2["id"], "owner", "поправил отступ", origin="phone")

                resume = app.workspace.resume_project(pid)
                self.assertEqual(resume["most_recent"]["id"], t2["id"])
                self.assertEqual(resume["most_unfinished"]["id"], t1["id"])

                # Model tools work
                self.assertIn("MyApp", app.registry.run_tool("pm_projects", ""))
                resume_txt = app.registry.run_tool("pm_resume", pid)
                self.assertIn("Самый свежий чат:", resume_txt)
                self.assertIn("Незавершённый чат:", resume_txt)
                self.assertIn(t1["id"], app.registry.run_tool("pm_thread", t1["id"]))

                # /pm run returns ConfirmText with confirmation buttons
                reply = app.assistant.handle_full(f"/pm run {t2['id']} проверить билд")
                self.assertTrue(reply.buttons)
                self.assertIn("Запустить", str(reply.buttons))
            finally:
                if app.memory._db:
                    app.memory._db.close()

    def test_machine_auto_probe_is_current_and_delete(self):
        import socket
        from apogeus.selfdev.workspace import WorkspaceError, probe_remote_machine

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            perms = Permissions(root / "data")
            ws = ProjectManager(root / "data" / "workspace", permissions=perms, home=root)

            # Current machine main is explicitly marked is_current=True and has a hostname
            snap = ws.snapshot()
            main_m = next(m for m in snap["machines"] if m["id"] == "main")
            self.assertTrue(main_m["is_current"])
            self.assertEqual(main_m["status"], "online")
            self.assertTrue(bool(main_m["hostname"]))

            # Current machine main cannot be deleted
            with self.assertRaises(WorkspaceError):
                ws.delete_machine("main")

            # Automatic probe of a real TCP port: open socket -> online, closed -> offline
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            try:
                m_live = ws.upsert_machine("box1", label="Тест-сервер", host=f"127.0.0.1:{port}")
                self.assertFalse(m_live["is_current"])
                self.assertEqual(m_live["status"], "online")
                self.assertIn(f"TCP :{port}", m_live["status_detail"])
                self.assertIsNotNone(m_live["latency_ms"])
            finally:
                srv.close()

            # After closing the port, check_machine marks it offline
            m_dead = ws.check_machine("box1")
            self.assertEqual(m_dead["status"], "offline")

            # Without an address -> unknown
            st_u, det_u, _ = probe_remote_machine("")
            self.assertEqual(st_u, "unknown")
            self.assertIn("адрес", det_u)

            # Deleting a machine with an active thread requires force=True, then archives the thread and clears the binding
            p = ws.create_project("SrvApp", path=str(root / "app"))
            ws.bind_folder(p["id"], "box1", "/srv/app")
            thr = ws.create_thread(p["id"], "Чат на box1", machine_id="box1")
            with self.assertRaises(WorkspaceError):
                ws.delete_machine("box1")
            removed = ws.delete_machine("box1", force=True)
            self.assertEqual(removed["deleted"], "box1")
            self.assertEqual(removed["archived_threads"], 1)
            self.assertNotIn("box1", {m["id"] for m in ws.list_machines()})
            self.assertEqual(ws.get_thread(thr["id"])["status"], "archived")
            self.assertNotIn("box1", ws.resolve_project(p["id"])["bindings"])

    def test_remote_can_announce_server_hostname_first_and_rename_without_moving_bindings(self):
        import socket
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config/apogeus.toml").write_text(
                '[workspace]\nserver_device_id="server-device"\n', encoding="utf-8")
            app = App(root, provider=EchoProvider())
            if app.memory._db:
                cleanup.callback(app.memory._db.close)
            ws = app.workspace
            host = socket.gethostname()
            first, _ = ws.announce_machine(device_id="laptop", hostname=host)
            self.assertFalse(first["is_server"])
            self.assertNotEqual(first["id"], "main")
            project = ws.create_project("В пути", machine_id=first["id"], path="/work/test-project")
            ws.upsert_machine(first["id"], label="Ноутбук", auto_probe=False)
            for device, mid in (("server-device", "main"), ("laptop", first["id"])):
                machine, _ = ws.announce_machine(device_id=device, hostname=host)
                self.assertEqual(machine["id"], mid)
                snap = ws.snapshot(viewer_device_id=device, viewer_hostname=host)
                self.assertEqual([m["id"] for m in snap["machines"] if m["is_current"]], [mid])
            self.assertEqual(len(snap["machines"]), 2)

            # Existing bindings survive restart even if local config changed.
            ws = ProjectManager(ws.dir, permissions=app.permissions, server_device_id="laptop")
            renamed, changed = ws.announce_machine(device_id="laptop", hostname="new-name")
            self.assertTrue(changed)
            self.assertEqual((renamed["id"], renamed["hostname"], renamed["label"]),
                             (first["id"], "new-name", "Ноутбук"))
            self.assertEqual(ws.resolve_project(project["id"])["bindings"][first["id"]]["path"], "/work/test-project")
            self.assertEqual(ws.announce_machine(device_id="server-device", hostname=host)[0]["id"], "main")
            self.assertIsNone(ws.snapshot(viewer_hostname=host)["current_machine_id"])
            self.assertIsNone(ws.snapshot(viewer_device_id="stranger", viewer_hostname=host)["current_machine_id"])
            self.assertEqual(ws.snapshot()["current_machine_id"], "main")

    def test_unclaimed_machines_keep_bindings_and_opaque_device_ids_remain_distinct(self):
        import socket
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = ProjectManager(root / "workspace", permissions=Permissions(root))
            ws.upsert_machine("legacy", label="Старый ПК", auto_probe=False)
            st = ws._load()
            st["machines"]["legacy"]["hostname"] = "legacy"
            ws._save(st)
            project = ws.create_project("Ранее подключённый", machine_id="legacy", path="/legacy/folder")
            prefix = "x" * 120
            first, _ = ws.announce_machine(device_id=prefix + "a", hostname=socket.gethostname())
            second, _ = ws.announce_machine(device_id=prefix + "b", hostname="legacy")
            self.assertNotIn(first["id"], ("main", "legacy"))
            self.assertNotIn(second["id"], ("main", "legacy", first["id"]))
            self.assertEqual(ws.resolve_project(project["id"])["default_machine"], "legacy")
            self.assertFalse(any(m.get("device_id") for m in ws.list_machines() if m["id"] in {"main", "legacy"}))
            with self.assertRaisesRegex(WorkspaceError, "device_id"):
                ws.announce_machine(hostname="legacy")
            self.assertEqual(len(ws.list_machines()), 4)

    def test_announce_machine_distinguishes_server_and_laptop_and_expires_presence(self):
        import socket
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            perms = Permissions(root / "data")
            ws = ProjectManager(root / "data" / "workspace", permissions=perms, home=root)

            # Laptop connects to the same Apogeus server
            lap, changed = ws.announce_machine(
                device_id="dev-laptop-1", hostname="MyLaptop", os_name="windows"
            )
            self.assertTrue(changed)
            self.assertEqual(lap["id"], "mylaptop")
            self.assertEqual(lap["status"], "online")
            self.assertFalse(lap["is_server"])
            self.assertTrue(lap["is_current"])

            # View from laptop: main = Server (is_current=False), mylaptop = This device (is_current=True)
            snap_lap = ws.snapshot(viewer_device_id="dev-laptop-1", viewer_hostname="MyLaptop")
            by_id_lap = {m["id"]: m for m in snap_lap["machines"]}
            self.assertTrue(by_id_lap["main"]["is_server"])
            self.assertFalse(by_id_lap["main"]["is_current"])
            self.assertFalse(by_id_lap["mylaptop"]["is_server"])
            self.assertTrue(by_id_lap["mylaptop"]["is_current"])

            # Local server view: a client hostname alone does not establish its identity.
            srv_host = socket.gethostname()
            snap_pc = ws.snapshot()
            by_id_pc = {m["id"]: m for m in snap_pc["machines"]}
            self.assertTrue(by_id_pc["main"]["is_server"])
            self.assertTrue(by_id_pc["main"]["is_current"])
            self.assertFalse(by_id_pc["mylaptop"]["is_current"])
            self.assertEqual(by_id_pc["mylaptop"]["status"], "online")

            # After heartbeat expires (> PRESENCE_TTL_S), laptop automatically transitions to offline
            st = ws._load()
            st["machines"]["mylaptop"]["last_seen_ts"] = time.time() - 300
            ws._save(st)
            snap_after = ws.snapshot(viewer_hostname=srv_host)
            lap_after = next(m for m in snap_after["machines"] if m["id"] == "mylaptop")
            self.assertEqual(lap_after["status"], "offline")


if __name__ == "__main__":
    unittest.main()

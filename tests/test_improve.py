"""Самоулучшение и лента разговора — без запуска агента."""
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from apogeus.app import App
from apogeus.assistant import collapse_code
from apogeus.config import Config
from apogeus.llm.coderunner import CodeRunResult
from apogeus.llm.providers import EchoProvider
from apogeus.selfdev.improve import Improver, Proposals, git, repair_diagnostic


def quiet_home(path):
    d = Path(path) / "data" / "modules" / "projects"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text('{"roots": []}', encoding="utf-8")
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(quiet_home(self._t.name))
        self.notes = []

    def tearDown(self):
        # Wait for background module tasks started by tick() to finish writing to home, otherwise Windows
        # rmtree fails with directory-not-empty / file-in-use (seen on test_reconcile_while_rebasing_is_not_error)
        import threading
        for t in threading.enumerate():
            if t is not threading.current_thread() and t.daemon and t.name != "health":
                t.join(5)
        self._t.cleanup()

    def app(self, reply="ok"):
        self.provider = EchoProvider(reply)
        a = App(self.home, provider=self.provider, send=self.notes.append)
        a.assistant.render = False
        return a


class BoundedRepairTests(unittest.TestCase):
    def test_host_test_subprocess_does_not_inherit_the_supervised_launch(self):
        case = self.imp.repo / "tests/test_environment.py"
        case.write_text("import os, unittest\nclass Environment(unittest.TestCase):\n"
                        "    def test_isolated(self):\n"
                        "        self.assertNotIn('APOGEUS_LAUNCH_ID', os.environ)\n"
                        "        self.assertNotIn('APOGEUS_DEPLOY_TRIAL', os.environ)\n"
                        "        self.assertNotIn('APOGEUS_RELEASE_SHA', os.environ)\n", encoding="utf-8")
        with patch.dict("os.environ", APOGEUS_LAUNCH_ID="example", APOGEUS_DEPLOY_TRIAL="example",
                        APOGEUS_RELEASE_SHA="example"), patch("apogeus.selfdev.improve.TEST_COMMAND",
                        ["python", "-m", "unittest", "discover", "-s", "tests", "-p", case.name]):
            code, output = self.imp._run_tests(self.imp.repo)
        self.assertEqual(code, 0, output)
        self.assertIn("Ran 1 test", output)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / ".gitignore").write_text("__pycache__/\n.prod/\n", encoding="utf-8")
        (repo / "feature.py").write_text("value = 7\n", encoding="utf-8")
        (repo / "tests" / "test_feature.py").write_text(
            "import unittest\nfrom feature import value\n"
            "class Feature(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(value, 7, 'sensitive-fixture-text')\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        git(repo, "add", ".")
        git(repo, "-c", "user.name=Test", "-c", "user.email=t@localhost", "commit", "-qm", "base")
        self.base = git(repo, "rev-parse", "HEAD")
        cfg = Config.load(root / "home")
        self.props = Proposals(cfg.data_dir)
        self.pid = self.props.add("Функция", "Исправить значение", "owner")["id"]
        self.props.update(self.pid, status="building", started=time.time(), runner="fixture")
        self.imp = Improver(cfg, self.props, Mock(), Mock(), code_router=Mock())
        self.imp.repo = repo
        self.imp.worktrees = root / "trees"
        self.wt = self.imp.worktrees / f"p{self.pid}"

    def exercise(self, *, repair_file="feature.py", contents="value = 7  # corrected\n"):
        calls = self.imp.code_router.run

        def run(wt, prompt, **kwargs):
            if calls.call_count == 1:
                (wt / "feature.py").write_text("value = 12345\n", encoding="utf-8")
            else:
                self.assertEqual(calls.call_count, 2)
                self.assertTrue(self.props.get(self.pid)["repair_attempted"])
                self.assertEqual(kwargs["via"], "fixture")
                path = wt / repair_file
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents, encoding="utf-8")
            return CodeRunResult(text="РЕЗЮМЕ: проверка", cost_usd=0.25, runner_id="fixture")

        calls.side_effect = run
        with patch.object(self.imp, "_run_tests", wraps=self.imp._run_tests) as tests:
            self.imp._build(self.pid)
        self.assertEqual(tests.call_count, 2)
        self.assertEqual(calls.call_count, 2)
        first, second = calls.call_args_list
        self.assertEqual(first.args[0], second.args[0])
        self.assertEqual(first.kwargs["allowed_tools"], second.kwargs["allowed_tools"])
        self.assertEqual(second.kwargs["budget_usd"], first.kwargs["budget_usd"] - 0.25)
        self.assertLess(second.kwargs["timeout_s"], first.kwargs["timeout_s"])
        self.assertIn("test_feature.Feature.test_value", second.args[1])
        self.assertNotIn("sensitive-fixture-text", second.args[1])
        result = self.props.get(self.pid)
        self.assertEqual(result["base_sha"], self.base)
        self.assertEqual(result["cost_usd"], 0.5)
        return result

    def test_success_and_one_final_notice(self):
        result = self.exercise()
        self.assertEqual((result["status"], result["tests"]), ("ready", "OK"))
        self.imp.notify.assert_called_once()
        self.assertEqual(git(self.imp.repo, "rev-parse", "HEAD"), self.base)

    def test_second_failure_stops_and_protected_change_is_detected(self):
        result = self.exercise(repair_file="tools/supervisor.py", contents="# fixture\n")
        self.assertEqual((result["status"], result["failure"]), ("failed", "policy"))
        self.imp.notify.assert_called_once()

    def test_second_test_failure_is_final(self):
        result = self.exercise(contents="value = -12345\n")
        self.assertEqual((result["status"], result["failure"]), ("failed", "verification"))
        self.imp.notify.assert_called_once()

    def test_no_repair_without_a_completed_test_failure_or_available_limits(self):
        failure = "FAIL: test_x (sample.Suite.test_x)\r\nRan 1 test in 0.1s\r\nFAILED (failures=1)\r\n"
        self.assertIn("sample.Suite.test_x", repair_diagnostic(failure))
        cases = [
            (None, "", {}, [], 60),
            (1, "interpreter failed to start", {}, [], 60),
            (1, failure, {"is_error": True}, [], 60),
            (1, failure, {"subtype": "error_max_budget_usd"}, [], 60),
            (1, failure, {"total_cost_usd": 3}, [], 60),
            (1, failure, {}, ["Edit denied"], 60),
            (1, failure, {}, [], -1),
            (1, failure, {}, [], None),  # recovery verification
        ]
        git(self.imp.repo, "worktree", "add", "--detach", str(self.wt), self.base)
        (self.wt / "feature.py").write_text("value = 80\n", encoding="utf-8")
        for code, output, data, denials, seconds in cases:
            with self.subTest(data=data, code=code, seconds=seconds), patch.object(
                self.imp, "_run_tests", return_value=(code, output)
            ):
                deadline = time.monotonic() + seconds if seconds is not None else None
                repair = self.imp._verify(self.pid, self.wt, self.base, "HEAD", data, "", denials,
                                          time.time(), repair_deadline=deadline)
                self.assertIsNone(repair)
                self.assertEqual(self.props.get(self.pid)["status"], "failed")
                self.assertFalse(self.props.get(self.pid).get("repair_attempted"))
                if code is None:
                    self.assertEqual(self.props.get(self.pid)["failure"], "timeout")
        (self.wt / "tools").mkdir()
        (self.wt / "tools" / "deploy.py").write_text("# protected\n", encoding="utf-8")
        with patch.object(self.imp, "_run_tests", return_value=(1, failure)):
            self.assertIsNone(self.imp._verify(self.pid, self.wt, self.base, "HEAD", {}, "", [], time.time(),
                                               repair_deadline=time.monotonic() + 60))
        self.assertEqual(self.props.get(self.pid)["failure"], "policy")
        self.imp.code_router.run.assert_not_called()


class ProposalTests(Base):
    def test_model_proposal_goes_to_backlog_once(self):
        a = self.app("Понял.\n@propose Бэклог идей: складывать предложения в файл, чтобы не терялись")
        out = a.assistant.handle("ты должен сам себя улучшать")
        self.assertNotIn("@propose", out)
        self.assertIn("№1", out)
        a.assistant.handle("ещё раз")  # Same title is not duplicated
        self.assertEqual(len(a.proposals.all()), 1)
        self.assertEqual(a.proposals.get(1)["source"], "assistant")

    def test_owner_commands(self):
        a = self.app()
        self.assertIn("Формат", a.assistant.handle("/propose без двоеточия"))
        self.assertIn("№1", a.assistant.handle("/propose Погода в профиль: запоминать город"))
        self.assertIn("новое", a.assistant.handle("/proposals"))
        self.assertIn("запоминать город", a.assistant.handle("/proposal 1"))
        self.assertIn("отклонено", a.assistant.handle("/drop 1"))
        self.assertIn("Нет предложения", a.assistant.handle("/improve 9"))

    def test_improve_needs_dev_repo(self):
        a = self.app()
        a.assistant.handle("/propose X: y")
        self.assertIn("dev.repo", a.assistant.handle("/improve 1"))

    def test_strict_mode_declines_host_developer_before_start(self):
        cfg = self.home / "config" / "apogeus.toml"
        cfg.parent.mkdir()
        cfg.write_text("[execution]\nrequire_isolated_tests = true\n", encoding="utf-8")
        a = self.app()
        a.improver.repo = self.home / "repo"
        (a.improver.repo / ".git").mkdir(parents=True)
        started = []
        a.improver._build_safe = started.append
        p = a.proposals.add("Тест", "проверить", "owner")
        self.assertIn("изолированный агент разработки недоступен", a.assistant.handle(f"/improve {p['id']}"))
        self.assertEqual(started, [])
        self.assertEqual(a.proposals.get(p["id"])["status"], "new")

    def test_ship_guards(self):
        a = self.app()
        a.assistant.handle("/propose X: y")
        self.assertIn("не готово", a.assistant.handle("/ship 1"))
        a.proposals.update(1, status="ready", base="v0.1.0", worktree="nowhere")
        (self.home / "deploy.json").write_text('{"current": "v0.2.0"}', encoding="utf-8")
        self.assertIn("Пересобери", a.assistant.handle("/ship 1"))

    def test_open_backlog_and_changelog_in_prompt(self):
        a = self.app()
        a.assistant.handle("/propose Голосовые: принимать голосовые сообщения")
        a.assistant.handle("привет")
        system = self.provider.calls[-1][0]
        self.assertIn("Голосовые", system)
        self.assertIn("@propose", system)
        self.assertIn("История твоих версий", system)

    def test_reconcile(self):
        a = self.app()
        a.assistant.handle("/propose A: a")
        a.assistant.handle("/propose B: b")
        a.proposals.update(1, status="shipping", tag="v9.0.1", ship_ts=10**10, worktree="x")
        a.proposals.update(2, status="shipping", tag="v9.0.2", ship_ts=10**10, worktree="x")
        (self.home / "deploy.json").write_text(json.dumps({"current": "v9.0.1", "pending": None,
                                                           "failed": "v9.0.2"}), encoding="utf-8")
        a.improver.reconcile()
        self.assertEqual(a.proposals.get(1)["status"], "deployed")
        self.assertEqual(a.proposals.get(2)["status"], "failed")
        events = [h["text"] for h in a.assistant.history() if h["role"] == "event"]
        self.assertTrue(any("v9.0.1" in e for e in events))

    def test_reconcile_while_rebasing_is_not_error(self):
        """Перенос патча в фоне: shipping без тега — ждать молча (было: KeyError 'tag' в errors.log)."""
        a = self.app()
        a.assistant.handle("/propose A: a")
        a.proposals.update(1, status="shipping", ship_ts=10**10, worktree="x")
        (self.home / "deploy.json").write_text(json.dumps({"current": "v9.0.0", "pending": None}),
                                               encoding="utf-8")
        a.improver._rebasing.add(1)
        errors = []
        a.improver.on_error = lambda where, text: errors.append(where)
        a.tick()
        self.assertEqual(a.proposals.get(1)["status"], "shipping")
        self.assertFalse((self.home / "data" / "logs" / "errors.log").exists()
                         and "reconcile" in (self.home / "data" / "logs" / "errors.log").read_text(encoding="utf-8"))
        self.assertEqual(errors, [])
        self.assertFalse(any("№1" in str(n) for n in self.notes))  # Module jobs in tick() send their own notifications

    def test_reconcile_rebase_cut_by_restart_returns_ready(self):
        a = self.app()
        a.assistant.handle("/propose A: a")
        a.proposals.update(1, status="shipping", ship_ts=10**10, worktree="x")
        (self.home / "deploy.json").write_text(json.dumps({"current": "v9.0.0"}), encoding="utf-8")
        a.improver.reconcile()  # New process does not know about the rebase thread — it was interrupted
        self.assertEqual(a.proposals.get(1)["status"], "ready")
        self.assertTrue(any("/ship 1" in n for n in map(str, self.notes)))

    def test_ship_rebased_tag_failure_returns_ready(self):
        a = self.app()
        a.assistant.handle("/propose A: a")
        a.proposals.update(1, status="shipping", base="v9.0.0", worktree="x")
        a.improver._rebasing.add(1)
        a.improver._rebase_to_prod = lambda p: None
        def boom(pid, moved):
            raise RuntimeError("git commit")
        a.improver._tag_and_deploy = boom
        a.improver._ship_rebased(1)
        self.assertEqual(a.proposals.get(1)["status"], "ready")
        self.assertNotIn(1, a.improver._rebasing)
        self.assertTrue(any("/ship 1" in n for n in map(str, self.notes)))


class FakeGateway:
    def __init__(self, updates):
        self.updates, self.calls = updates, []

    def has_secret(self, name):
        return True

    def request(self, caller, method, url, json_body=None, **kw):
        name = url.rsplit("/", 1)[-1]
        self.calls.append((name, json_body))
        result = self.updates if name == "getUpdates" else {}
        return 200, json.dumps({"ok": True, "result": result}).encode()


def cq(uid, chat, data="ai:diff:1:abc12345"):
    return {"update_id": 1, "callback_query": {"id": "q1", "from": {"id": uid}, "data": data,
                                              "message": {"message_id": 7, "chat": {"id": chat}}}}


class ButtonTests(Base):
    def ready(self, a):
        a.assistant.handle("/propose X: y")
        a.proposals.update(1, status="ready", base="v0.1.0", worktree="nowhere", build="abc12345")

    def test_notification_carries_buttons_bound_to_build(self):
        sent = []
        a = self.app()
        a.notifier.send = lambda text, buttons=None: sent.append((text, buttons))
        a.improver.notify("готово", buttons=[[("Diff", "ai:diff:1:abc12345")]])
        self.assertEqual(sent[0][1], [[("Diff", "ai:diff:1:abc12345")]])

    def test_stale_and_unknown_buttons(self):
        a = self.app()
        self.ready(a)
        reply, toast = a.assistant.handle_callback("ai:ship:1:deadbeef")  # Different build revision
        self.assertIn("устарела", reply.text)
        a.proposals.update(1, status="shipping")
        self.assertIn("устарела", a.assistant.handle_callback("ai:diff:1:abc12345")[0].text)
        self.assertEqual(a.assistant.handle_callback("мусор")[0].text, "")

    def test_ship_button_is_single_step(self):
        a = self.app()
        self.ready(a)
        called = []
        a.improver.ship = lambda pid, build=None: called.append((pid, build)) or "Выкатываю №1."
        reply, _ = a.assistant.handle_callback("ai:ship:1:abc12345")
        self.assertEqual(called, [(1, "abc12345")])  # Single click deploys immediately
        self.assertEqual(reply.text, "Выкатываю №1.")
        self.assertFalse(reply.buttons)  # No second confirmation prompt
        a.assistant.handle_callback("ai:shipok:1:abc12345")  # Legacy button data from older reports still works
        self.assertEqual(len(called), 2)

    def test_report_buttons_labels(self):
        a = self.app()
        sent = []
        a.improver.notify = lambda text, buttons=None, files=None: sent.append((text, buttons))
        labels = [[l for l, _ in row] for row in (a.improver.report_buttons(1, "abc12345"))]
        self.assertEqual(labels, [["Diff"], ["Выкатить в prod", "Отклонить"]])

    def test_ship_refuses_if_worktree_moved(self):
        a = self.app()
        self.ready(a)
        a.improver.worktree_head = lambda pid: "ffffffff"
        self.assertIn("изменился", a.improver.ship(1, "abc12345"))

    def test_drop_button(self):
        a = self.app()
        self.ready(a)
        self.assertIn("отклонено", a.assistant.handle_callback("ai:drop:1:abc12345")[0].text)
        self.assertIn("устарела", a.assistant.handle_callback("ai:drop:1:abc12345")[0].text)

    def test_telegram_accepts_callbacks_only_from_owner(self):
        from apogeus.channels.telegram import Telegram
        gw = FakeGateway([cq(111, 111), cq(999, 111), cq(111, 999), cq(999, 999)])
        tg = Telegram(gw, 111, self.home / "state")
        tg.poll()
        got = tg.take_callbacks()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["message_id"], 7)
        self.assertEqual(tg.foreign, 3)
        self.assertEqual(tg.take_callbacks(), [])

    def test_telegram_send_attaches_keyboard_to_last_part(self):
        from apogeus.channels.telegram import Telegram
        gw = FakeGateway([])
        tg = Telegram(gw, 111, self.home / "state")
        tg.send("a\n" * 3000, [[("Diff", "ai:diff:1:abc12345")]])
        sends = [p for n, p in gw.calls if n == "sendMessage"]
        self.assertGreater(len(sends), 1)
        self.assertNotIn("reply_markup", sends[0])
        self.assertEqual(sends[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "ai:diff:1:abc12345")


class HistoryTests(Base):
    def test_collapse_code(self):
        big = "```svg\n" + "<rect/>\n" * 100 + "```"
        self.assertIn("блок кода svg", collapse_code("вот:\n" + big))
        small = "```py\nprint(1)\n```"
        self.assertEqual(collapse_code(small), small)

    def test_history_in_prompt_collapsed_and_timed(self):
        a = self.app("Держи\n```svg\n" + "<rect/>\n" * 100 + "```")
        a.assistant.handle("нарисуй")
        a.assistant.handle("ещё")
        prompt = self.provider.calls[-1][1]
        self.assertNotIn("<rect/>\n<rect/>", prompt)
        self.assertRegex(prompt, r"\[\d\d:\d\d\] Владелец: нарисуй")

    def test_version_change_becomes_event(self):
        a = self.app()
        p = self.home / "data" / "state" / "version.json"
        p.write_text('{"version": "0.0.1"}', encoding="utf-8")
        a = self.app()
        a.assistant.handle("привет")
        self.assertIn("(событие) Обновление 0.0.1 →", self.provider.calls[-1][1])

    def test_notification_recorded_as_system(self):
        a = self.app()
        a.assistant.record_initiative("На C: осталось 20 ГБ")
        a.assistant.handle("что за диск?")
        self.assertIn("Система: На C:", self.provider.calls[-1][1])


if __name__ == "__main__":
    unittest.main()


class DevelopTests(Base):
    def test_graphical_client_source_does_not_start_a_core_build(self):
        a = self.app("")
        with patch.object(a.improver, "start_build", return_value="начато") as start:
            response = a.assistant._finish("@develop Выбор папки: Проверь источник списка в клиенте и API проектов.")
            self.assertIn("проект графического клиента", response.text)
            self.assertIsNone(a.proposals.get(1))
            start.assert_not_called()
            a.assistant._finish("@develop Список машин: Исправь ответ API. Владелец увидит: список в клиенте.")
            start.assert_called_once_with(1, auto=True)

    def test_develop_starts_build_and_respects_limit(self):
        a = self.app("Пока не умею — запустил разработку.\n@develop Запуск проектов: копировать и запускать с подтверждением")
        started = []
        a.improver.problem = lambda: None
        a.improver._build_safe = lambda pid: started.append(pid)
        out = a.assistant.handle("забери проект и запусти")
        self.assertNotIn("@develop", out)
        self.assertIn("Запустил разработку №1", out)
        p = a.proposals.get(1)
        self.assertEqual((p["status"], p["auto"], p["source"]), ("building", True, "assistant"))
        # Daily limit on autonomous builds
        a.improver.busy = None
        a.cfg.data["dev"] = {"auto_per_day": 1}
        a.provider.reply = "ок\n@develop Другое: ещё что-то"
        out = a.assistant.handle("а ещё вот это")
        self.assertIn("лимит", out)
        self.assertEqual(a.proposals.get(2)["status"], "new")
        self.assertIn("@develop сегодня осталось 0", self.provider.calls[-1][0])

    def test_build_and_ship_queue_while_busy(self):
        a = self.app()
        started = []
        a.improver.problem = lambda: None
        a.improver._build_safe = lambda pid: started.append(pid)
        p1 = a.proposals.add("Один", "x", "owner")
        p2 = a.proposals.add("Два", "y", "owner")
        a.improver.busy = 9
        out = a.improver.start_build(p1["id"])
        self.assertIn("в очереди", out)
        self.assertEqual(started, [])
        a.proposals.update(p2["id"], status="ready", build="abc")
        out = a.improver.ship(p2["id"], None)
        self.assertIn("сам сразу после", out)
        self.assertTrue(a.proposals.get(p2["id"])["ship_queued"])
        shipped = []
        a.improver.ship = lambda pid, build=None: shipped.append(pid) or "Выкатываю"
        a.improver.busy = None
        a.improver.pump()  # Queued deploy runs first
        self.assertEqual(shipped, [p2["id"]])
        self.assertEqual(started, [])
        a.improver.pump()  # Then the queued build
        self.assertEqual(started, [p1["id"]])
        self.assertIsNone(a.proposals.get(p1["id"])["queued"])

    def test_no_rerun_when_already_done(self):
        a = self.app()
        started = []
        a.improver.problem = lambda: None
        a.improver._build_safe = lambda pid: started.append(pid)
        p1 = a.proposals.add("Один", "x", "owner")
        a.proposals.update(p1["id"], status="deployed", tag="v0.8.24")
        out = a.improver.start_build(p1["id"])
        self.assertEqual(out, "№1 уже выкачен в v0.8.24, повторно не запускаю.")
        p2 = a.proposals.add("Два", "y", "owner")
        a.proposals.update(p2["id"], status="ready", build="abc")
        self.assertIn("/ship 2", a.improver.start_build(p2["id"]))
        p3 = a.proposals.add("Три", "z", "owner")
        a.proposals.update(p3["id"], status="shipping", tag="v0.8.25")
        self.assertIn("выкатывается", a.improver.start_build(p3["id"]))
        # Duplicate with the same title references the deployed proposal ID
        p4 = a.proposals.add("Один", "x", "owner")
        self.assertIn("это №1", a.improver.start_build(p4["id"]))
        self.assertEqual(started, [])
        self.assertEqual(a.proposals.get(4)["status"], "new")

    def test_queued_then_deployed_is_closed_not_failed(self):
        a = self.app()
        started, notes = [], []
        a.improver.problem = lambda: None
        a.improver._build_safe = lambda pid: started.append(pid)
        a.improver.notify = lambda t, buttons=None, files=None: notes.append(t)
        p1 = a.proposals.add("Один", "x", "owner")
        a.improver.busy = 9
        a.improver.start_build(p1["id"])
        a.improver.busy = None
        a.proposals.update(p1["id"], status="deployed", tag="v0.8.24")
        a.improver.pump()
        self.assertEqual(started, [])
        p = a.proposals.get(1)
        self.assertEqual(p["status"], "deployed")
        self.assertIsNone(p["queued"])
        self.assertEqual(notes, ["№1 уже выкачен в v0.8.24, повторно не запускаю."])
        # Build failure does not overwrite a deployed status
        a.improver._build = lambda pid: (_ for _ in ()).throw(RuntimeError("x"))
        a.improver._build_safe = type(a.improver)._build_safe.__get__(a.improver)
        a.improver._build_safe(1)
        self.assertEqual(a.proposals.get(1)["status"], "deployed")

    def test_owner_skills_injected_for_build_only(self):
        a = self.app()
        sk = self.home / "skills" / "taste"
        sk.mkdir(parents=True)
        (sk / "SKILL.md").write_text("---\nname: taste\ndescription: x\n---\nтёмная тема", encoding="utf-8")
        (self.home / "skills" / "empty").mkdir()
        wt = self.home / "wt"
        (wt / ".claude" / "skills" / "apogeus-visual").mkdir(parents=True)
        self.assertEqual(a.improver._inject_skills(wt), ["taste"])
        self.assertTrue((wt / ".claude" / "skills" / "taste" / "SKILL.md").exists())
        from apogeus.selfdev.improve import AGENT_TOOLS
        self.assertIn("Skill", AGENT_TOOLS)
        self.assertIn("PowerShell(python tools/preview.py:*)", AGENT_TOOLS)

    def test_ship_without_number_takes_the_only_ready(self):
        a = self.app()
        p = a.proposals.add("Один", "x", "owner")
        self.assertIn("Нечего", a.assistant.improve_command("ship", ""))
        a.proposals.update(p["id"], status="ready")
        got = []
        a.improver.ship = lambda pid, build=None: got.append(pid) or "ok"
        a.assistant.improve_command("ship", "")
        self.assertEqual(got, [p["id"]])

    def test_develop_without_dev_repo_explains(self):
        a = self.app("ок\n@develop Икс: игрек")
        out = a.assistant.handle("сделай икс")
        self.assertIn("dev.repo", out)
        self.assertEqual(a.proposals.get(1)["status"], "new")

    def test_prompt_frames_gaps_not_bans(self):
        a = self.app()
        a.assistant.handle("привет")
        system = self.provider.calls[-1][0]
        self.assertIn("@develop", system)
        self.assertIn("пробелы, а не запреты", system)
        self.assertNotIn("Запустить разработку или выкатку сам ты не можешь", system)

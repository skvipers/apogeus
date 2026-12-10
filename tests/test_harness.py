"""Обвязка модели: трасса инструментов, детектор повторных вызовов, типы сбоев разработчиков."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import Completion, Provider
from apogeus.modsystem import Tool
from apogeus.runtime.harness import (FAILURE_TYPES, classify_dev_failure, classify_failure, failure_summary,
                                     trace_tool)


class Scripted(Provider):
    name = "scripted"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, system, prompt, images=None):
        self.calls.append((system, prompt))
        return Completion(self.replies.pop(0) if self.replies else "конец", self.name)


class FailureTypesTest(unittest.TestCase):
    def test_classify_by_error_text(self):
        self.assertEqual(classify_failure("AgentError: не уложился в 15 мин"), "timeout")
        self.assertEqual(classify_failure("prompt is too long: 210000 tokens"), "context")
        self.assertEqual(classify_failure("HTTP 429 rate limit exceeded"), "budget")
        self.assertEqual(classify_failure("Codex: не найден codex.exe"), "runner")
        self.assertEqual(classify_failure("The MCP server 'x' failed to initialize"), "runner")
        self.assertEqual(classify_failure("claude_code: пустой ответ"), "no_result")
        self.assertEqual(classify_failure(""), "unknown")
        self.assertTrue(set(FAILURE_TYPES) >= {"timeout", "context", "budget", "runner", "no_result", "unknown"})

    def test_classify_dev_failure_order(self):
        kw = dict(policy=False, runner_early=False, runner_text="", tests_ok=True, has_commits=True, at_limit=False)
        self.assertEqual(classify_dev_failure(**dict(kw, policy=True, tests_ok=False)), "policy")
        self.assertEqual(classify_dev_failure(**dict(kw, runner_early=True, runner_text="не уложился в 20 мин")), "timeout")
        self.assertEqual(classify_dev_failure(**dict(kw, tests_ok=False, has_commits=False)), "verification")
        self.assertEqual(classify_dev_failure(**dict(kw, has_commits=False)), "no_result")
        self.assertEqual(classify_dev_failure(**dict(kw, at_limit=True)), "budget")
        self.assertEqual(classify_dev_failure(**kw), "unknown")

    def test_trace_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / "logs"
            trace_tool(logs, source="dialog", role="dialog", round_no=1, tool="ls", args="work", out="a" * 10,
                       seconds=0.01, repeat=1)
            trace_tool(logs, source="dialog", role="dialog", round_no=2, tool="ls", args="work", out="ошибка: boom",
                       seconds=0.02, repeat=2)
            rows = [json.loads(ln) for ln in (logs / "tool_trace.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([(r["round"], r["repeat"], r["error"]) for r in rows], [(1, 1, False), (2, 2, True)])
            self.assertEqual(rows[0]["chars"], 10)
            trace_tool(Path(tmp) / "file.txt" / "nested", source="x", role="y", round_no=1, tool="t", args="",
                       out="", seconds=0, repeat=0)  # Unwritable path must not raise
            path = logs / "failures.jsonl"
            path.write_text(json.dumps({"ts": 0, "where": "agent", "type": "runner"}) + "\n" + "not json\n",
                            encoding="utf-8")
            self.assertEqual(failure_summary(path), {})
            now = time.time()
            path.write_text(json.dumps({"ts": now, "where": "agent", "type": "runner"}) + "\n"
                            + json.dumps({"ts": now, "where": "improve", "type": "verification"}) + "\n",
                            encoding="utf-8")
            self.assertEqual(failure_summary(path), {"agent": {"runner": 1}, "improve": {"verification": 1}})


class LoopDetectorTest(unittest.TestCase):
    def test_owner_chooses_confirmed_binding_and_rechecks_at_click(self):
        provider = Scripted(["@use pm_lookup Report | station"] * 2)
        with tempfile.TemporaryDirectory() as home:
            app = App(home, provider=provider)
            ws = app.workspace
            a = ws.announce_machine(device_id="alpha", hostname="station")[0]["id"]
            b = ws.announce_machine(device_id="beta", hostname="station")[0]["id"]
            ws.upsert_machine("unpaired", label="station")
            proj = ws.create_project("Report", path="/one", machine_id=a)
            ws.bind_folder(proj["id"], b, "/two")
            ws.bind_folder(proj["id"], "unpaired", "/unconfirmed")
            first = app.assistant.handle_full("Найди папку отчёта")
            self.assertEqual(len(first.buttons), 2)
            self.assertNotIn("/unconfirmed", first.text)
            self.assertFalse(app.permissions.pending)
            ws.announce_machine(device_id="beta", hostname="renamed")
            clicked = first.buttons[1][0][1]
            located, _ = app.assistant.handle_callback(clicked)
            self.assertIn("/two", located.text)
            self.assertIn("устарела", app.assistant.handle_callback(clicked)[0].text)
            ws.bind_folder(proj["id"], a, "/new")
            self.assertIn("устарел", app.assistant.handle_callback(first.buttons[0][0][1])[0].text)
            ws.create_project("Report", path="/three", machine_id=a)
            self.assertEqual(len(app.assistant.handle_full("/pm locate Report").buttons), 3)

    def test_catalog_mode_and_signature_discovery(self):
        with tempfile.TemporaryDirectory() as home:
            app = App(home, provider=Scripted([]))
            query = "pm_lookup"
            small = app.assistant.tools_prompt(query)
            full = app.assistant.tools_prompt()
            self.assertLess(len(small), len(full))
            self.assertIn("- pm_lookup", small)
            self.assertEqual(set(app.registry.run_tool("tool_search", "*").split(", ")), set(app.registry.tools))
            self.assertIn("- pm_lookup", app.registry.run_tool("tool_search", query).splitlines()[0])
            app.cfg.data.setdefault("harness", {})["tool_catalog"] = "full"
            self.assertEqual(app.assistant.tools_prompt(query), full)

    def test_escalation_obeys_quota_and_ignores_truncated_matches(self):
        for case in ("quota", "truncated", "stable"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as home:
                config = Path(home) / "config/apogeus.toml"
                config.parent.mkdir()
                config.write_text('[providers.small]\nkind="echo"\n[providers.senior]\nkind="echo"\n'
                                  '[providers.senior.limits]\nmax_requests_per_day=1\n'
                                  '[roles]\ndialog=["small"]\n[harness]\nescalation_connection="senior"\n')
                app = App(home)
                small = Scripted(["@use sample", "@use sample", "small"])
                senior = Scripted(["senior"])
                app.models.connections["small"].provider = small
                app.models.connections["senior"].provider = senior
                if case == "quota":
                    app.assistant.complete_model("", "spend quota", source="fixture", via="senior")
                app.registry.tools["sample"] = Tool("sample", "", lambda _: "X" * (7000 if case == "truncated" else 42), "test")
                expected = "senior" if case == "stable" else "small"
                self.assertEqual(app.assistant.handle("вопрос"), expected)
                calls = (app.cfg.data_dir / "logs/model.jsonl").read_text(encoding="utf-8").splitlines()
                switched = [json.loads(c) for c in calls if json.loads(c)["source"] == "dialog.escalation"]
                self.assertEqual([r["connection_id"] for r in switched], ["senior"] if case == "stable" else [])

    def test_registered_note_read_in_owner_dialog(self):
        body = "Контрольная запись. " * 12
        provider = Scripted(["@use note_read 1", "@use note_read 1", "готово"])
        with tempfile.TemporaryDirectory() as home:
            app = App(home, provider=provider)
            app.registry.run_command("note", f"проверка | {body}")
            self.assertEqual(app.assistant.handle("Перечитай первую заметку"), "готово")
            final = provider.calls[-1][1]
            self.assertEqual(final.count(body.strip()), 1)
            self.assertIn("см. раунд 1, вызов 1", final)

    def test_only_consecutive_complete_reads_of_the_same_key_share_a_body(self):
        long_a = "A" * 800
        long_b = "B" * 800
        with tempfile.TemporaryDirectory() as home:
            app = App(home, provider=Scripted([]))
            seen = {}
            results = iter([long_a, long_a, long_a, long_b, long_a, long_a])
            app.registry.tools["read_test"] = Tool("read_test", "", lambda _: next(results), "test", read_only=True)
            run = app.assistant._run_tools
            # First full x is the second call of the round. y has matching content.
            first = run([("read_test", "y"), ("read_test", "x"), ("read_test", "x")], seen, round_no=1)
            self.assertEqual(first.count(long_a), 2)
            self.assertIn("см. раунд 1, вызов 2", first)
            changed = run([("read_test", "x"), ("read_test", "x")], seen, round_no=2)
            self.assertIn(long_b, changed)
            self.assertIn(long_a, changed)
            self.assertNotIn("см. раунд", changed)
            last = run([("read_test", "x")], seen, round_no=3)
            self.assertIn("см. раунд 2, вызов 2", last)
            self.assertNotIn(long_a, last)
            trace = (app.cfg.data_dir / "logs/tool_trace.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual([json.loads(r)["chars"] for r in trace], [800] * 6)

    def test_partial_failed_short_and_unmarked_results_stay_inline(self):
        with tempfile.TemporaryDirectory() as home:
            app = App(home, provider=Scripted([]))
            for name, value, marked in [
                ("partial", "P" * 6001, True), ("diagnostic", "ошибка: " + "X" * 500, True),
                ("short", "S" * 255, True), ("unmarked", "U" * 600, False),
            ]:
                with self.subTest(name=name):
                    app.registry.tools[name] = Tool(name, "", lambda _, v=value: v, "test", read_only=marked)
                    seen = {}
                    app.assistant._run_tools([(name, "")], seen, round_no=1)
                    second = app.assistant._run_tools([(name, "")], seen, round_no=2)
                    self.assertIn(value[:6000], second)
                    self.assertNotIn("см. раунд", second)

    def test_exception_invalidates_last_read_and_new_turn_has_its_own_history(self):
        value = "R" * 600
        responses = iter([value, RuntimeError("unavailable"), value, value])

        def read(_):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        with tempfile.TemporaryDirectory() as home:
            provider = Scripted(["@use read_test x"] * 3 + ["OK", "@use read_test x", "OK"])
            app = App(home, provider=provider)
            app.registry.tools["read_test"] = Tool("read_test", "", read, "test", read_only=True)
            for _ in range(2):
                app.assistant._complete_with_tools("system", "question")
            self.assertEqual(provider.calls[3][1].count(value), 2)
            self.assertIn("RuntimeError: unavailable", provider.calls[3][1])
            self.assertNotIn("см. раунд", provider.calls[3][1])
            self.assertEqual(provider.calls[-1][1].count(value), 1)

    def test_repeated_call_is_flagged_and_traced(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / "data" / "modules" / "projects").mkdir(parents=True)
            (home / "data" / "modules" / "projects" / "config.json").write_text('{"roots": []}', encoding="utf-8")
            provider = Scripted(["@use ls work", "@use ls work\n@use ls other", "@use ls work", "готово"])
            a = App(home, provider=provider, send=lambda t: None)
            a.assistant.render = False
            a.registry.tools["ls"] = Tool("ls", "список", lambda args: f"содержимое {args}", "core")
            out = a.assistant.handle("что там?")
            self.assertEqual(out, "готово")
            self.assertEqual(len(provider.calls), 4)
            second, third = provider.calls[2][1], provider.calls[3][1]
            self.assertNotIn("уже был в этом ответе", provider.calls[1][1])
            self.assertIn("уже был в этом ответе (2-й раз)", second)
            self.assertIn("уже был в этом ответе (3-й раз)", third)
            rows = [json.loads(ln) for ln in
                    (home / "data" / "logs" / "tool_trace.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([(r["round"], r["tool"], r["repeat"]) for r in rows],
                             [(1, "ls", 1), (2, "ls", 2), (2, "ls", 1), (3, "ls", 3)])
            self.assertEqual(rows[0]["source"], "dialog")
            self.assertTrue(all(r["error"] is False for r in rows))

    def test_failures_tool_reports_types(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / "data" / "modules" / "projects").mkdir(parents=True)
            (home / "data" / "modules" / "projects" / "config.json").write_text('{"roots": []}', encoding="utf-8")
            a = App(home, provider=Scripted(["ok"]), send=lambda t: None)
            (home / "data" / "logs").mkdir(parents=True, exist_ok=True)
            (home / "data" / "logs" / "failures.jsonl").write_text(
                json.dumps({"ts": time.time(), "where": "improve", "type": "verification"}) + "\n"
                + json.dumps({"ts": time.time(), "where": "improve", "type": "verification"}) + "\n"
                + json.dumps({"ts": time.time(), "where": "agent", "type": "timeout"}) + "\n", encoding="utf-8")
            out = a.registry.run_tool("failures", "")
            self.assertIn("доработки /improve: всего 2; тесты не прошли — 2", out)
            self.assertIn("агенты /agent: всего 1; не уложился в срок — 1", out)


if __name__ == "__main__":
    unittest.main()

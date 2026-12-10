"""Тесты реестра подключений (ModelRegistry), роутера ролей, двухуровневых лимитов и CodeRouter."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apogeus.app import App
from apogeus.llm.coderunner import CodeRouter, CodeRunResult, CodeRunner
from apogeus.config import Config
from apogeus.gateway import Gateway
from apogeus.llm.models import ModelRegistry, QuotaExceeded
from apogeus.llm.providers import Completion, Provider, ProviderError
from tests.test_modules import quiet_home


class FakeProvider(Provider):
    def __init__(self, name: str, reply: str = "ok", *, cost: float = 0.0,
                 cost_source: str = "estimated", fail: Exception | None = None, model: str = ""):
        self.name = name
        self.reply = reply
        self.cost = cost
        self.cost_source = cost_source
        self.fail = fail
        self.model = model
        self.calls: list[tuple[str, str, list]] = []

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        self.calls.append((system, prompt, list(images or ())))
        if self.fail is not None:
            raise self.fail
        return Completion(
            text=self.reply, provider=self.name, cost_usd=self.cost,
            cost_source=self.cost_source, model=self.model or self.name,
        )


class FakeCodeRunner(CodeRunner):
    def __init__(self, runner_id: str, result: CodeRunResult):
        super().__init__(runner_id, result.model or runner_id)
        self.result = result
        self.calls = 0

    def run(self, worktree, prompt, *, home, allowed_tools, timeout_s, budget_usd) -> CodeRunResult:
        self.calls += 1
        return self.result


def make_home(tmp: str, toml_text: str) -> Path:
    home = Path(quiet_home(tmp))
    cfg = home / "config" / "apogeus.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(toml_text, encoding="utf-8")
    return home


class ModelRegistryTests(unittest.TestCase):
    def test_roles_route_dialog_and_routine_and_report_models(self):
        toml = """
[providers.primary]
kind = "echo"
reply = "from-primary"
capabilities = ["dialog", "vision", "code_agent"]

[providers.local_fast]
kind = "echo"
reply = "from-routine"
capabilities = ["dialog", "local"]

[roles]
dialog = ["primary", "local_fast"]
routine = ["local_fast"]
code = ["primary"]
"""
        with tempfile.TemporaryDirectory() as t:
            app = App(make_home(t, toml), send=lambda x: None)
            self.assertEqual(app.assistant.handle("привет"), "from-primary")
            self.assertEqual(app._module_ask("demo", "sys", "hi"), "from-routine")
            report = app.assistant.handle("/models")
            self.assertIn("primary", report)
            self.assertIn("local_fast", report)
            self.assertIn("routine: local_fast", report)
            snap = app.models.snapshot()
            self.assertEqual(snap["roles"]["routine"], ["local_fast"])
            self.assertEqual(snap["connections"]["primary"]["usage_today"]["requests"], 1)
            self.assertEqual(snap["connections"]["local_fast"]["usage_today"]["requests"], 1)

    def test_rate_limit_triggers_cooldown_and_fallback(self):
        toml = """
[providers.a]
kind = "echo"
cooldown_s = 600
capabilities = ["dialog", "vision"]

[providers.b]
kind = "echo"
capabilities = ["dialog"]

[roles]
dialog = ["a", "b"]
"""
        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, toml)
            cfg = Config.load(home)
            now = [1_700_000_000.0]
            reg = ModelRegistry.from_config(cfg, Gateway({}, {}, None), clock=lambda: now[0])
            pa = FakeProvider("a", fail=ProviderError("HTTP 429 rate limit exceeded"))
            pb = FakeProvider("b", reply="backup-ok")
            reg.connections["a"].provider = pa
            reg.connections["b"].provider = pb

            c1, conn1 = reg.complete("dialog", "s", "p1")
            self.assertEqual((c1.text, conn1.id), ("backup-ok", "b"))
            self.assertTrue(reg.connections["a"].in_cooldown(now[0]))
            self.assertEqual(len(pa.calls), 1)

            # While cooldown is active, do not even attempt 'a'
            c2, conn2 = reg.complete("dialog", "s", "p2")
            self.assertEqual((c2.text, conn2.id), ("backup-ok", "b"))
            self.assertEqual(len(pa.calls), 1)
            self.assertEqual(len(pb.calls), 2)

            # Once cooldown expires, 'a' is back in rotation
            pa.fail = None
            pa.reply = "primary-back"
            now[0] += 601.0
            c3, conn3 = reg.complete("dialog", "s", "p3")
            self.assertEqual((c3.text, conn3.id), ("primary-back", "a"))

    def test_two_level_quotas_connection_and_instance_fallback_or_pause(self):
        toml = """
[providers.cloud1]
kind = "echo"
capabilities = ["dialog", "vision"]
[providers.cloud1.limits]
max_requests_per_day = 1

[providers.cloud2]
kind = "echo"
capabilities = ["dialog"]
[providers.cloud2.limits]
max_usd_per_day = 0.50

[providers.local]
kind = "echo"
capabilities = ["dialog", "local"]

[roles]
dialog = ["cloud1", "cloud2"]
routine = ["local"]

[limits]
max_requests_per_day = 2
on_limit = "fallback"
fallback = "local"
"""
        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, toml)
            cfg = Config.load(home)
            reg = ModelRegistry.from_config(cfg, Gateway({}, {}, None))
            reg.connections["cloud1"].provider = FakeProvider("cloud1", reply="r1", cost=0.1)
            reg.connections["cloud2"].provider = FakeProvider("cloud2", reply="r2", cost=0.6)
            reg.connections["local"].provider = FakeProvider("local", reply="r-local", cost=0.0, cost_source="local")

            # 1st request: cloud1 (exhausts cloud1 connection limit = 1)
            c1, conn1 = reg.complete("dialog", "s", "q1")
            self.assertEqual((c1.text, conn1.id), ("r1", "cloud1"))

            # 2nd request: cloud1 at limit -> routes to cloud2 (also exhausts instance limit = 2)
            c2, conn2 = reg.complete("dialog", "s", "q2")
            self.assertEqual((c2.text, conn2.id), ("r2", "cloud2"))

            # 3rd request: instance limit (2) exhausted -> on_limit='fallback' -> local
            c3, conn3 = reg.complete("dialog", "s", "q3")
            self.assertEqual((c3.text, conn3.id), ("r-local", "local"))

            # With on_limit='pause', raises QuotaExceeded
            reg.instance_limits.on_limit = "pause"
            with self.assertRaises(QuotaExceeded):
                reg.complete("dialog", "s", "q4")

    def test_allowed_roles_and_persistent_daily_quota_from_model_log(self):
        toml = """
[providers.main]
kind = "echo"
[providers.main.limits]
max_requests_per_day = 2

[roles]
dialog = ["main"]
code = ["main"]

[limits]
allowed_roles = ["dialog"]
on_limit = "pause"
"""
        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, toml)
            log = home / "data" / "logs" / "model.jsonl"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(
                "\n".join(json.dumps({"ts": time.time(), "connection_id": "main", "cost_usd": 0.1}) for _ in range(2)) + "\n",
                encoding="utf-8",
            )
            cfg = Config.load(home)
            reg = ModelRegistry.from_config(cfg, Gateway({}, {}, None))
            # 'code' role is forbidden for this instance
            with self.assertRaises(QuotaExceeded):
                reg.select_candidates("code")
            # After restart, connection daily limit (2) is restored from model.jsonl
            with self.assertRaises(QuotaExceeded):
                reg.complete("dialog", "s", "hi")


class CodeRouterTests(unittest.TestCase):
    def test_antigravity_thread_effort_is_scoped_to_one_run(self):
        from apogeus.llm.coderunner import ACPCodeRunner
        from apogeus.permissions import Permissions
        from apogeus.selfdev.workspace import ProjectManager

        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            runner = ACPCodeRunner("neon", lambda: ["stub"], model="gemini-4-neon",
                                   session_options={"thought_level": "high"}, runner_kind="antigravity")
            router = CodeRouter(None, None, runners={"neon": runner})
            perms = Permissions(root)
            ws = ProjectManager(root / "state", permissions=perms, home=root, code_router=router)
            project = ws.create_project("Local", path=str(root))
            thread = ws.create_thread(project["id"], model_id="neon")
            self.assertTrue(thread["effort_available"])
            with patch("apogeus.llm.coderunner.ask_acp", return_value={"text": "ok"}) as acp:
                for effort in ("low", ""):
                    ws.thread_control(thread["id"], {"effort": effort})
                    perms.confirm(ws.request_run(thread["id"], "fixture", sync=True).pending_id)
            self.assertEqual([call.kwargs["session_options"] for call in acp.call_args_list],
                             [{"thought_level": "low"}, {"thought_level": "high"}])

    def test_code_router_switches_on_rate_limit_and_honors_via(self):
        toml = """
[providers.claude_main]
kind = "claude_code"
model = "sonnet"

[providers.codex_main]
kind = "codex"
model = "gpt-5.4"

[roles]
dialog = ["claude_main"]
code = ["claude_main", "codex_main"]
"""
        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, toml)
            cfg = Config.load(home)
            reg = ModelRegistry.from_config(cfg, Gateway({}, {}, None))
            r_claude = FakeCodeRunner("claude_main", CodeRunResult(text="You hit your usage limit", is_error=True, runner_id="claude_main"))
            r_codex = FakeCodeRunner("codex_main", CodeRunResult(text="РЕЗЮМЕ: всё починил", is_error=False, runner_id="codex_main"))
            router = CodeRouter(reg, cfg, runners={"claude_main": r_claude, "codex_main": r_codex})

            # Automatic fallback from claude_main to codex_main + cooldown on claude_main
            res = router.run(Path(t), "fix", home=home, allowed_tools=(), timeout_s=60, budget_usd=1.0)
            self.assertFalse(res.is_error)
            self.assertEqual(res.runner_id, "codex_main")
            self.assertTrue(reg.connections["claude_main"].in_cooldown(time.time()))

            # Manual selection via --via codex_main
            res2 = router.run(Path(t), "fix2", home=home, allowed_tools=(), timeout_s=60, budget_usd=1.0, via="codex_main")
            self.assertEqual(res2.runner_id, "codex_main")
            self.assertEqual(r_codex.calls, 2)

            # Unknown --via returns a clear error
            with self.assertRaises(ValueError):
                router.select(via="unknown")

    def test_improve_command_parses_via_flag(self):
        toml = """
[providers.claude_main]
kind = "claude_code"
model = "sonnet"

[providers.codex_main]
kind = "codex"
model = "gpt-5.4"

[roles]
dialog = ["claude_main"]
code = ["claude_main", "codex_main"]
"""
        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, toml)
            app = App(home, provider=FakeProvider("echo", "ok"), send=lambda x: None)
            p = app.proposals.add("Задача", "Описание", "owner")
            seen = []
            app.improver.start_build = lambda pid, auto=False, via=None: (seen.append((pid, via)) or f"ok:{via}")
            out = app.assistant.handle(f"/improve {p['id']} --via codex_main")
            self.assertEqual(out, "ok:codex_main")
            self.assertEqual(seen, [(p["id"], "codex_main")])


class EasyModelSetupAndAgentsTests(unittest.TestCase):
    def test_antigravity_cached_and_live_catalog_expose_saved_option_name(self):
        from apogeus.llm.model_catalog import discover_providers

        old = {"id": "thinking_level", "values": ["low", "high"], "default": "high"}
        new = {**old, "values": ["low", "medium", "high"], "default": "medium"}
        with tempfile.TemporaryDirectory() as t:
            cfg = Config.load(Path(t))
            gateway = Gateway({}, {}, None)
            cache = {"models": [{"id": "cached", "options": [old]}]}
            live = {"ok": True, "models": [{"id": "live", "options": [new]}]}
            with (patch("apogeus.llm.model_catalog.managed_info", side_effect=lambda d, k: cache if k == "antigravity" else None),
                  patch("apogeus.llm.model_catalog.find_antigravity", return_value=("stub", [])),
                  patch("apogeus.llm.model_catalog.find_kimi", return_value=None),
                  patch("apogeus.llm.model_catalog.probe_acp_models", return_value=live)):
                for probe, expected_id, opt in ((False, "cached", old), (True, "live", new)):
                    catalog = discover_providers(cfg, gateway, probe_acp=probe, probe_ollama=False)
                    ag = next(p for p in catalog if p["kind"] == "antigravity")
                    self.assertEqual(ag["models"], [{"id": expected_id, "options": [{**opt, "id": "thought_level"}]}])
            self.assertEqual(old["id"], "thinking_level")

    def test_upsert_remove_roles_hot_reload_and_slash_models_commands(self):
        toml = """
[providers.first]
kind = "echo"
reply = "reply-first"
capabilities = ["dialog", "code_agent"]

[roles]
dialog = ["first"]
routine = ["first"]
code = ["first"]
agents = ["first"]
"""
        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, toml)
            app = App(home, send=lambda x: None)
            self.assertEqual(app.assistant.handle("привет"), "reply-first")

            # Add a second connection via /models add and assign to dialog without restart
            add_out = app.assistant.handle("/models add second echo reply=reply-second")
            self.assertIn("second", add_out)
            self.assertIn("second", app.models.connections)

            role_out = app.assistant.handle("/models role dialog second first")
            self.assertIn("second → first", role_out)
            # Hot-reload: next dialog goes to 'second' without restarting!
            self.assertEqual(app.assistant.handle("проверка"), "reply-second")

            # Test connection via /models test
            test_out = app.assistant.handle("/models test second")
            self.assertIn("OK", test_out)
            self.assertIn("reply-second", test_out)

            # Persistence in config/apogeus.toml verified with a fresh Config.load
            reloaded_cfg = Config.load(home)
            self.assertIn("second", reloaded_cfg.get("providers"))
            self.assertEqual(reloaded_cfg.get("roles.dialog"), ["second", "first"])

            # Deleting the old connection migrates roles to the remaining one
            rm_out = app.assistant.handle("/models remove first")
            self.assertNotIn("• first:", rm_out)
            self.assertEqual(app.models.roles["routine"], ["second"])

            # The last remaining connection cannot be deleted
            err_out = app.assistant.handle("/models remove second")
            self.assertIn("Не удалось удалить", err_out)

    def test_discover_catalog_and_stdlib_toml_fallback(self):
        from apogeus.llm.model_catalog import (
            _render_models_sections_stdlib,
            _strip_toml_sections_stdlib,
            discover_providers,
        )

        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, "[instance]\nname = \"prod\"\n")
            cfg = Config.load(home)
            gw = Gateway({"OPENAI_API_KEY": "sk-test-123456"}, {}, None)
            catalog = discover_providers(cfg, gw, probe_ollama=False)
            kinds = {c["kind"]: c for c in catalog}
            self.assertTrue({"claude_code", "codex", "gemini", "opencode", "ollama", "openai"} <= set(kinds))
            self.assertEqual(kinds["openai"]["status"], "ready")

            # Verify stdlib TOML update preserves unrelated sections
            raw = '[instance]\nname = "prod"\n\n[providers.old]\nkind = "echo"\n\n[roles]\ndialog = ["old"]\n\n[contacts]\nassistant_name = "Omi"\n'
            stripped = _strip_toml_sections_stdlib(raw, ("providers", "roles"))
            self.assertIn('[instance]', stripped)
            self.assertIn('[contacts]', stripped)
            self.assertNotIn('[providers.old]', stripped)
            rendered = _render_models_sections_stdlib(
                {"codex_main": {"kind": "codex", "model": "gpt-5.4"}},
                {"dialog": ["codex_main"], "agents": ["codex_main"]},
            )
            self.assertIn("[providers.codex_main]", rendered)
            self.assertIn('agents = ["codex_main"]', rendered)

    def test_agents_use_roles_agents_and_per_agent_provider_override_with_fallback(self):
        toml = """
[providers.claude_main]
kind = "claude_code"
model = "sonnet"

[providers.codex_main]
kind = "codex"
model = "gpt-5.4"

[providers.gemini_main]
kind = "gemini"
model = "gemini-2.5-pro"

[providers.opencode_main]
kind = "opencode"
model = "anthropic/claude-sonnet-4"

[roles]
dialog = ["claude_main"]
code = ["claude_main", "codex_main", "gemini_main", "opencode_main"]
agents = ["codex_main", "claude_main"]
"""
        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, toml)
            app = App(home, provider=FakeProvider("echo", "ok"), send=lambda x: None)

            # CodeRouter recognizes all 4 CLI runners (including gemini and opencode)
            runners = app.improver.code_router.available_runners()
            self.assertTrue({"claude_main", "codex_main", "gemini_main", "opencode_main"} <= set(runners))

            # By default, agent 'designer' inherits the 'agents' role (codex_main)
            described = {a["name"]: a for a in app.agents.describe_all()}
            self.assertEqual(described["designer"]["effective_connection"], "codex_main")
            self.assertEqual(described["designer"]["effective_kind"], "codex")

            # Rate limit in codex_main triggers fallback to claude_main inside _run_agent
            calls = []

            def fake_codex(a, task, *, conn=None):
                calls.append(("codex", conn.id))
                from apogeus.selfdev.agents import AgentError
                raise AgentError("You hit your usage limit")

            def fake_claude(a, task, *, conn=None):
                calls.append(("claude", conn.id))
                return ("Готово через Claude", [], 0.12)

            app.agents._run_codex = fake_codex
            app.agents._run_claude = fake_claude
            text, files, cost = app.agents._run_agent(app.agents.get("designer"), "сделай схему")
            self.assertEqual(text, "Готово через Claude")
            self.assertEqual(calls, [("codex", "codex_main"), ("claude", "claude_main")])
            self.assertTrue(app.models.connections["codex_main"].in_cooldown(time.time()))

            # Per-agent override via /agent set researcher provider gemini_main
            set_out = app.assistant.handle("/agent set researcher provider gemini_main")
            self.assertIn("provider = gemini_main", set_out)
            described2 = {a["name"]: a for a in app.agents.describe_all()}
            self.assertEqual(described2["researcher"]["provider"], "gemini_main")
            self.assertEqual(described2["researcher"]["effective_kind"], "gemini")

            # Reset back to auto
            app.assistant.handle("/agent set researcher provider auto")
            described3 = {a["name"]: a for a in app.agents.describe_all()}
            self.assertEqual(described3["researcher"]["provider"], "")

            # Startup MCP/Unauthorized errors also fail over the agent to the next runner in the role
            calls2 = []

            def fake_codex_mcp_err(a, task, *, conn=None):
                calls2.append(("codex", conn.id))
                from apogeus.selfdev.agents import AgentError
                raise AgentError("The MCP server 'docalaizer' failed to initialize: Unauthorized")

            def fake_claude_ok(a, task, *, conn=None):
                calls2.append(("claude", conn.id))
                return ("Ок через запасной", [], 0.05)

            app.models.connections["codex_main"].cooldown_until = 0.0
            app.agents._run_codex = fake_codex_mcp_err
            app.agents._run_claude = fake_claude_ok
            text2, _, _ = app.agents._run_agent(app.agents.get("designer"), "проверь")
            self.assertEqual(text2, "Ок через запасной")
            self.assertEqual(calls2, [("codex", "codex_main"), ("claude", "claude_main")])
            # MCP errors do not apply a rate-limit cooldown
            self.assertFalse(app.models.connections["codex_main"].in_cooldown(time.time()))
            self.assertEqual(described3["researcher"]["effective_connection"], "codex_main")


if __name__ == "__main__":
    unittest.main()

"""Тесты ACP-клиента (Antigravity, Kimi Code, произвольный ACP) и динамического каталога моделей Codex."""
from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from apogeus.llm.acp_client import ACPError, ask_acp, parse_acp_session_capabilities, probe_acp_models
from apogeus.app import App
from apogeus.llm.coderunner import CodeRunResult, CodeRunner, CodeRouter
from apogeus.config import Config
from apogeus.gateway import Gateway
from apogeus.llm.model_catalog import discover_codex_models, discover_providers
from apogeus.llm.models import ModelRegistry
from apogeus.llm.providers import ACPProvider, KimiProvider
from tests.test_models import FakeProvider, make_home

FAKE_ACP_SERVER = textwrap.dedent(
    """
    import json, sys

    selected_model = "gemini-4-neon"
    selected_opts = {}
    perm_outcomes = []

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method == "initialize":
            out = {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "fake-acp", "version": "1.0"},
                    "agentCapabilities": {"promptCapabilities": {"image": True}},
                },
            }
            print(json.dumps(out), flush=True)
        elif method == "session/new":
            out = {
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "sessionId": "sess-1",
                    "configOptions": [
                        {
                            "id": "model",
                            "category": "model",
                            "name": "Model",
                            "currentValue": "gemini-4-neon",
                            "options": [
                                {"value": "gemini-4-neon", "name": "Gemini 4 Neon"},
                                {"value": "gemini-4-carbon", "name": "Gemini 4 Carbon"},
                            ],
                        },
                        {
                            "id": "thought_level",
                            "category": "thought_level",
                            "name": "Thought",
                            "currentValue": "high",
                            "options": [
                                {"value": "low", "name": "Low"},
                                {"value": "high", "name": "High"},
                            ],
                        },
                    ],
                },
            }
            print(json.dumps(out), flush=True)
        elif method == "session/set_config_option":
            cid = params.get("configId")
            val = params.get("value")
            if cid == "model":
                selected_model = val
            else:
                selected_opts[cid] = val
            print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"ok": True}}), flush=True)
        elif method == "session/prompt":
            # Имитируем запрос разрешения со стороны агента
            print(json.dumps({
                "jsonrpc": "2.0",
                "id": 999,
                "method": "session/request_permission",
                "params": {
                    "options": [
                        {"optionId": "allow-1", "kind": "allow_once"},
                        {"optionId": "deny-1", "kind": "reject_once"},
                    ]
                },
            }), flush=True)
            perm_reply = json.loads(sys.stdin.readline())
            outcome = ((perm_reply.get("result") or {}).get("outcome") or {}).get("optionId")
            for chunk in (f"model={selected_model};", f"opt={selected_opts.get('thought_level', '')};", f"perm={outcome}"):
                print(json.dumps({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sess-1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": chunk},
                        },
                    },
                }), flush=True)
            print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
    """
).strip()


class ACPAndConnectorsTests(unittest.TestCase):
    def test_probe_and_ask_acp_streaming_and_permissions(self):
        with tempfile.TemporaryDirectory() as t:
            srv = Path(t) / "fake_acp.py"
            srv.write_text(FAKE_ACP_SERVER, encoding="utf-8")
            cmd = [sys.executable, str(srv)]

            probed = probe_acp_models(cmd, Path(t))
            self.assertTrue(probed["ok"], probed["error"])
            self.assertEqual([m["id"] for m in probed["models"]], ["gemini-4-neon", "gemini-4-carbon"])
            self.assertEqual(probed["options"][0]["id"], "thought_level")

            # Dialog mode: tools are denied (deny-1), streaming works
            deltas: list[str] = []
            res_dialog = ask_acp(
                cmd, Path(t), "привет",
                model="gemini-4-carbon",
                session_options={"thought_level": "low"},
                allow_tools=False,
                on_delta=deltas.append,
            )
            self.assertEqual(res_dialog["text"], "model=gemini-4-carbon;opt=low;perm=deny-1")
            self.assertEqual(len(deltas), 3)

            # Agent mode: tools inside the sandbox are allowed (allow-1)
            res_agent = ask_acp(
                cmd, Path(t), "сделай",
                model="gemini-4-neon",
                allow_tools=True,
            )
            self.assertIn("perm=allow-1", res_agent["text"])

    def test_parse_legacy_acp_models_payload(self):
        models, opts = parse_acp_session_capabilities({
            "sessionId": "s1",
            "models": {
                "currentModelId": "kimi-code/k3.1-pro",
                "availableModels": [
                    {"modelId": "kimi-code/k3.1-pro", "name": "K3.1 Pro"},
                    {"modelId": "kimi-code/k3", "name": "K3"},
                ],
            },
        })
        self.assertEqual([m["id"] for m in models], ["kimi-code/k3.1-pro", "kimi-code/k3"])
        self.assertTrue(models[0]["default"])
        self.assertEqual(opts, [])

    def test_select_thinking_level_after_model_change(self):
        def config(model, key, level):
            return {"configOptions": [
                {"id": "model", "currentValue": model, "options": ["old", "gemini-4-neon"]},
                {"id": key, "currentValue": level, "options": ["low", "high"]},
            ]}

        for accepted in (True, False):
            with self.subTest(accepted=accepted), patch("apogeus.llm.acp_client._ACPClient") as client:
                rpc = client.return_value.__enter__.return_value.request
                rpc.side_effect = [
                    {}, {"sessionId": "s", **config("old", "thought_level", "high")},
                    config("gemini-4-neon", "thinking_level", "high"),
                    config("gemini-4-neon", "thinking_level", "low" if accepted else "high"),
                    {"stopReason": "end_turn", "text": "OK"},
                ]
                args = dict(model="gemini-4-neon", session_options={"thought_level": "low"})
                if accepted:
                    self.assertEqual(ask_acp([], Path("."), "ping", **args)["text"], "OK")
                else:
                    with self.assertRaisesRegex(ACPError, "thinking_level=low"):
                        ask_acp([], Path("."), "ping", **args)
                self.assertEqual(rpc.call_args_list[3].args[1]["configId"], "thinking_level")
                self.assertEqual(rpc.call_count, 5 if accepted else 4)

    def test_wrong_model_or_rejected_level_stops_before_prompt(self):
        option = {"id": "model", "currentValue": "carbon", "options": ["carbon", "neon"]}
        for session, updates in [
            ({}, [ACPError("set_model unavailable")]),
            ({"configOptions": [option]}, [{"configOptions": [option]}]),
            ({"configOptions": [option]}, [{}, ACPError("level rejected")]),
        ]:
            with self.subTest(updates=updates), patch("apogeus.llm.acp_client._ACPClient") as client:
                rpc = client.return_value.__enter__.return_value.request
                rpc.side_effect = [{}, {"sessionId": "s", **session}, *updates]
                with self.assertRaises(ACPError):
                    ask_acp([], Path("."), "ping", model="neon", session_options={"thought_level": "low"})
                self.assertNotIn("session/prompt", [call.args[0] for call in rpc.call_args_list])

    def test_codex_models_cache_discovery(self):
        with tempfile.TemporaryDirectory() as t:
            codex_dir = Path(t)
            (codex_dir / "models_cache.json").write_text(
                json.dumps({
                    "models": [
                        {
                            "slug": "gpt-6-luna",
                            "display_name": "GPT-6-Luna",
                            "visibility": "list",
                            "priority": 5,
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                            "default_reasoning_level": "high",
                            "context_window": 272000,
                        },
                        {
                            "slug": "gpt-reserve",
                            "display_name": "Hidden",
                            "visibility": "hide",
                            "priority": 1,
                        },
                        {
                            "slug": "gpt-6.2-sol",
                            "display_name": "GPT-6.2-Sol",
                            "visibility": "list",
                            "priority": 2,
                            "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "ultra"}],
                            "default_reasoning_level": "medium",
                        },
                    ]
                }),
                encoding="utf-8",
            )
            models = discover_codex_models(codex_dir)
            self.assertEqual([m["id"] for m in models], ["gpt-6.2-sol", "gpt-6-luna"])
            self.assertEqual(models[0]["options"][0]["values"], ["medium", "ultra"])
            self.assertEqual(models[1]["context_window"], 272000)

    def test_acp_provider_coderunner_and_agents_integration(self):
        with tempfile.TemporaryDirectory() as t:
            srv = Path(t) / "fake_acp.py"
            srv.write_text(FAKE_ACP_SERVER, encoding="utf-8")
            toml = f"""
[providers.ag_test]
kind = "acp"
command = [{json.dumps(sys.executable)}, {json.dumps(str(srv))}]
model = "gemini-4-carbon"
[providers.ag_test.session_options]
thought_level = "low"

[roles]
dialog = ["ag_test"]
code = ["ag_test"]
agents = ["ag_test"]
"""
            home = make_home(t, toml)
            app = App(home, send=lambda x: None)
            self.assertIsInstance(app.provider, ACPProvider)

            # Dialog via ACP
            reply = app.assistant.handle("тест")
            self.assertIn("model=gemini-4-carbon", reply)
            self.assertIn("perm=deny-1", reply)

            # CodeRouter via ACPCodeRunner
            res = app.improver.code_router.run(
                Path(t), "fix", home=home, allowed_tools=(), timeout_s=30, budget_usd=1.0
            )
            self.assertFalse(res.is_error, res.text)
            self.assertIn("perm=allow-1", res.text)

            # Agents via the 'agents' role (ACP)
            text, files, cost = app.agents._run_agent(app.agents.get("designer"), "сделай")
            self.assertIn("perm=allow-1", text)
            self.assertEqual(cost, 0.0)

    def test_acp_mcp_init_error_chunk_raises_and_triggers_coderouter_fallback(self):
        broken_acp = textwrap.dedent(
            """
            import json, sys
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                msg = json.loads(line)
                mid, method = msg.get("id"), msg.get("method")
                if method == "initialize":
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
                elif method == "session/new":
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "s1"}}), flush=True)
                elif method == "session/set_model":
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}}), flush=True)
                elif method == "session/prompt":
                    print(json.dumps({
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "s1",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {
                                    "type": "text",
                                    "text": "The MCP server 'docalaizer' failed to initialize: calling \\"initialize\\": Unauthorized. Fix the MCP server, or remove it from your configuration and start a new session, to continue.",
                                },
                            },
                        },
                    }), flush=True)
                    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
            """
        ).strip()

        class _OkRunner(CodeRunner):
            kind = "codex"

            def run(self, worktree, prompt, *, home, allowed_tools, timeout_s, budget_usd):
                return CodeRunResult(text="fallback ok", runner_id=self.id, model=self.model)

        with tempfile.TemporaryDirectory() as t:
            srv = Path(t) / "broken_acp.py"
            srv.write_text(broken_acp, encoding="utf-8")
            cmd = [sys.executable, str(srv)]

            with self.assertRaises(ACPError) as ctx:
                ask_acp(cmd, Path(t), "разбери проект", allow_tools=True)
            self.assertIn("failed to initialize", str(ctx.exception))

            from apogeus.llm.coderunner import ACPCodeRunner
            router = CodeRouter(
                None,
                Config.load(Path(t)),
                runners={
                    "gemini_neon": ACPCodeRunner("gemini_neon", lambda: cmd, model="gemini-4-neon", runner_kind="antigravity"),
                    "gpt_6-2_astra": _OkRunner("gpt_6-2_astra", model="gpt-6.2-astra"),
                },
            )
            res = router.run(Path(t), "fix", home=Path(t), allowed_tools=(), timeout_s=30, budget_usd=1.0)
            self.assertFalse(res.is_error, res.text)
            self.assertEqual(res.runner_id, "gpt_6-2_astra")
            self.assertEqual(res.text, "fallback ok")

    def test_kimi_api_fallback_via_gateway(self):
        class FakeGateway:
            def __init__(self):
                self.calls = []

            def has_secret(self, name):
                return name == "KIMI_API_KEY"

            def request(self, caller, method, url, **kw):
                self.calls.append((caller, method, url, kw))
                body = json.dumps({
                    "model": "kimi-k2.5",
                    "choices": [{"message": {"content": "Привет от Kimi"}}],
                }).encode("utf-8")
                return 200, body

        gw = FakeGateway()
        prov = KimiProvider(gw, model="kimi-k2.5", url="https://api.moonshot.ai/v1")
        comp = prov.complete("система", "привет")
        self.assertEqual(comp.text, "Привет от Kimi")
        self.assertEqual(comp.provider, "kimi")
        self.assertEqual(gw.calls[0][0], "provider.kimi")
        self.assertIn("api.moonshot.ai/v1/chat/completions", gw.calls[0][2])

        # Verify catalog with KIMI_API_KEY
        with tempfile.TemporaryDirectory() as t:
            cfg = Config.load(make_home(t, ""))
            cat = {c["kind"]: c for c in discover_providers(cfg, gw, probe_ollama=False)}
            self.assertIn("antigravity", cat)
            self.assertIn("kimi", cat)
            self.assertIn("acp", cat)
            self.assertEqual(cat["kimi"]["status"], "ready")
            self.assertTrue(cat["antigravity"]["installable"])
            self.assertTrue(cat["kimi"]["installable"])

    def test_managed_provider_installer_zip_sha256_and_discovery(self):
        import hashlib
        import io
        import zipfile
        from apogeus.llm.provider_installer import (
            InstallError,
            install_provider,
            managed_info,
            platform_key,
            uninstall_provider,
        )
        from apogeus.llm.providers import find_antigravity

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("agy_acp_server.exe", b"fake-binary-bytes")
        zip_bytes = buf.getvalue()
        sha = hashlib.sha256(zip_bytes).hexdigest()

        class FakeInstallGateway:
            def has_secret(self, _name):
                return False

            def request(self, caller, method, url, **kw):
                assert caller == "provider.installer"
                return 200, zip_bytes

        reg_data = {
            "version": "1.0.0",
            "agents": [
                {
                    "id": "antigravity-acp",
                    "name": "Google Antigravity",
                    "version": "1.5.2",
                    "distribution": {
                        "binary": {
                            platform_key(): {
                                "archive": "https://dl.google.com/agy-acp-server.zip",
                                "cmd": "./agy_acp_server.exe",
                                "sha256": sha,
                            }
                        }
                    },
                }
            ],
        }

        with tempfile.TemporaryDirectory() as t:
            home = make_home(t, "")
            cfg = Config.load(home)
            res = install_provider(cfg.data_dir, "antigravity", gateway=FakeInstallGateway(), registry_data=reg_data)
            self.assertTrue(res["ok"])
            self.assertEqual(res["version"], "1.5.2")
            info = managed_info(cfg.data_dir, "antigravity")
            self.assertIsNotNone(info)
            found = find_antigravity(data_dir=cfg.data_dir)
            self.assertIsNotNone(found)
            self.assertTrue(found[0].endswith("agy_acp_server.exe"))

            # Invalid checksum is rejected
            bad_reg = json.loads(json.dumps(reg_data))
            bad_reg["agents"][0]["distribution"]["binary"][platform_key()]["sha256"] = "0" * 64
            with self.assertRaises(InstallError):
                install_provider(cfg.data_dir, "antigravity", gateway=FakeInstallGateway(), registry_data=bad_reg)

            # Uninstall removes the managed directory
            u = uninstall_provider(cfg.data_dir, "antigravity")
            self.assertTrue(u["removed"])
            self.assertIsNone(managed_info(cfg.data_dir, "antigravity"))


if __name__ == "__main__":
    unittest.main()

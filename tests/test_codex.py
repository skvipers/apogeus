"""Клиент codex app-server (`apogeus.codex_client`): на любой запрос сервера отказ,
внешние инструменты выключаются и сверяются до вопроса. Сервер — поддельный (tests/fake_codex_server.py)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apogeus.llm import codex_client as m

FAKE = Path(__file__).with_name("fake_codex_server.py")


class Fake:
    """Подмена: вместо codex.exe — python fake_codex_server.py; журнал входящих сервера — в файле."""

    def __init__(self, root: Path, mode="ok"):
        self.log = root / "fake.log"
        self.env = {**os.environ, "FAKE_CODEX": mode, "FAKE_CODEX_LOG": str(self.log), "PYTHONIOENCODING": "utf-8"}

    def sent(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines()]

    def methods(self) -> list[str]:
        return [x.get("method") for x in self.sent() if x.get("method")]

    def replies_to(self, rid) -> dict:
        return next(x for x in self.sent() if x.get("id") == rid and "method" not in x)


class ClientTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.root = Path(self._t.name)
        self.ws = self.root / "ws"
        self.ws.mkdir()

    def tearDown(self):
        self._t.cleanup()

    def ask(self, fake, thread=None, mcp=("node_repl",)):
        real = m._real_lockdown
        return m.ask_codex(
            Path(sys.executable), self.ws, "привет", thread, list(mcp), 30, fake.env,
            lockdown=lambda names: [str(FAKE), *real(names)],
        )

    def test_answer_and_every_server_request_declined(self):
        f = Fake(self.root)
        r = self.ask(f)
        self.assertEqual(r["text"], "Ответ: тевирп")
        self.assertEqual(r["thread"], "th-new")
        self.assertEqual(r["model"], "fixture-model")
        self.assertIsNone(r["usage"])
        self.assertEqual(r["declined"], ["item/commandExecution/requestApproval", "item/permissions/requestApproval"])
        self.assertEqual(f.replies_to(900), {"id": 900, "result": {"decision": "decline"}})
        self.assertIn("error", f.replies_to(901))  # Unknown request returns an error rather than empty {} (which could imply approval)
        start = next(x for x in f.sent() if x.get("method") == "thread/start")["params"]
        self.assertEqual((start["sandbox"], start["approvalPolicy"], start["approvalsReviewer"]),
                         ("read-only", "untrusted", "user"))

    def test_ephemeral_thread_reports_only_its_usage(self):
        f = Fake(self.root)
        result = m.ask_codex(Path(sys.executable), self.ws, "привет", None, [], 30, f.env,
                             system="role", lockdown=lambda names: [str(FAKE), *m._real_lockdown(names)])
        self.assertEqual(result["model"], "fixture-model")
        self.assertEqual(result["usage"], {"inputTokens": 8})

    def test_external_tools_disabled_at_launch(self):
        f = Fake(self.root)
        self.ask(f, mcp=("node_repl", "cua_repl"))
        argv = f.sent()[0]["argv"]
        for flag in ("features.apps=false", "features.plugins=false",
                     "mcp_servers.node_repl.enabled=false", "mcp_servers.cua_repl.enabled=false"):
            self.assertIn(flag, argv)

    def test_visible_tools_cancel_before_any_turn(self):
        f = Fake(self.root, "tools")
        with self.assertRaises(m.CodexError) as e:
            self.ask(f)
        self.assertIn("MCP node_repl", str(e.exception))
        self.assertNotIn("turn/start", f.methods())
        self.assertNotIn("thread/start", f.methods())

    def test_resume_same_thread(self):
        f = Fake(self.root)
        r = self.ask(f, thread="th-old")
        self.assertEqual(r["thread"], "th-old")
        self.assertNotIn("thread/start", f.methods())

    def test_resume_failure_starts_new_thread(self):
        f = Fake(self.root, "noresume")
        self.assertEqual(self.ask(f, thread="th-gone")["thread"], "th-new")

    def test_failed_turn_raises_with_stderr_tail(self):
        f = Fake(self.root, "fail")
        with self.assertRaises(m.CodexError) as e:
            self.ask(f)
        self.assertIn("quota", str(e.exception))
        self.assertIn("fake codex: started", str(e.exception))


m._real_lockdown = m.lockdown_args


class ConfigTests(unittest.TestCase):
    def test_mcp_names_only_names(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text('[mcp_servers.node_repl]\ncommand = "x"\n[mcp_servers.node_repl.env]\nTOKEN = "s3cr3t"\n'
                         '[mcp_servers.cua_repl]\ncommand = "y"\n[windows]\nsandbox = "elevated"\n', encoding="utf-8")
            self.assertEqual(m.mcp_names(p), ["cua_repl", "node_repl"])
            self.assertEqual(m.mcp_names(Path(d) / "нет.toml"), [])
            p.write_text("[[[", encoding="utf-8")
            with self.assertRaises(m.CodexError):  # Do not launch when we cannot determine what to disable
                m.mcp_names(p)

    def test_find_codex_takes_config_exe_only_if_exists(self):
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / "codex.exe"
            self.assertIsNone(m.find_codex({"codex_exe": str(exe)}))
            exe.write_bytes(b"")
            self.assertEqual(m.find_codex({"codex_exe": str(exe)}), exe)


if __name__ == "__main__":
    unittest.main()

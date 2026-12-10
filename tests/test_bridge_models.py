"""Tests for Bridge Owner API T3-like model/provider/role/agent management endpoints."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application

    _HAS_AIOHTTP = True
except ModuleNotFoundError:
    _HAS_AIOHTTP = False

from tests.test_modules import quiet_home

TOKEN = "m" * 32


@unittest.skipUnless(_HAS_AIOHTTP, "aiohttp is not installed")
class BridgeModelsApiTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = Path(quiet_home(self.tmp.name))
        cfg = home / "config" / "apogeus.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(
            """
[providers.alpha]
kind = "echo"
reply = "alpha-reply"
capabilities = ["dialog", "code_agent"]

[roles]
dialog = ["alpha"]
routine = ["alpha"]
code = ["alpha"]
agents = ["alpha"]
""",
            encoding="utf-8",
        )
        self.core = ChannelApp(home, send=lambda *a, **k: None)
        self.running = True
        self.pump = asyncio.create_task(self._loop())
        self.client = TestClient(TestServer(application(self.core, TOKEN)))
        await self.client.start_server()

    async def asyncTearDown(self):
        self.running = False
        self.pump.cancel()
        await asyncio.gather(self.pump, return_exceptions=True)
        await self.client.close()
        self.tmp.cleanup()

    async def _loop(self):
        while self.running:
            self.core.pump()
            await asyncio.sleep(0.01)

    def _headers(self, key=None):
        h = {"Authorization": f"Bearer {TOKEN}"}
        if key:
            h["Idempotency-Key"] = key
        return h

    async def test_models_crud_roles_test_and_agent_override(self):
        # 1. GET /api/v1/models returns catalog, connections, roles, and agents
        res = await self.client.get("/api/v1/models", headers=self._headers())
        self.assertEqual(res.status, 200)
        body = await res.json()
        self.assertIn("alpha", body["connections"])
        self.assertEqual(body["roles"]["dialog"], ["alpha"])
        self.assertTrue(any(c["kind"] == "codex" for c in body["catalog"]))
        self.assertTrue(any(c["kind"] == "gemini" for c in body["catalog"]))
        self.assertTrue(any(a["name"] == "designer" for a in body["agents"]))

        # 2. POST /api/v1/models/connections adds a connection with hot-reload
        res = await self.client.post(
            "/api/v1/models/connections",
            headers=self._headers("conn-add-1"),
            json={
                "id": "beta",
                "kind": "echo",
                "reply": "beta-reply",
                "capabilities": ["dialog", "code_agent"],
            },
        )
        self.assertEqual(res.status, 201)
        body = await res.json()
        self.assertIn("beta", body["connections"])

        # 3. POST /api/v1/models/connections/beta/test tests the connection
        res = await self.client.post(
            "/api/v1/models/connections/beta/test",
            headers=self._headers("conn-test-1"),
            json={},
        )
        self.assertEqual(res.status, 200)
        t = await res.json()
        self.assertTrue(t["ok"])
        self.assertEqual(t["reply"], "beta-reply")

        # 4. PUT /api/v1/models/roles switches dialog to beta without restart
        res = await self.client.put(
            "/api/v1/models/roles",
            headers=self._headers("roles-1"),
            json={"roles": {"dialog": ["beta", "alpha"], "agents": ["beta"]}},
        )
        self.assertEqual(res.status, 200)
        r = await res.json()
        self.assertEqual(r["roles"]["dialog"], ["beta", "alpha"])
        self.assertEqual(r["roles"]["agents"], ["beta"])
        self.assertEqual(self.core.assistant.handle("тест"), "beta-reply")

        # 5. PATCH /api/v1/models/agents/designer overrides provider to alpha
        res = await self.client.patch(
            "/api/v1/models/agents/designer",
            headers=self._headers("agent-1"),
            json={"provider": "alpha", "model": "sonnet"},
        )
        self.assertEqual(res.status, 200)
        a_view = await res.json()
        designer = next(a for a in a_view["agents"] if a["name"] == "designer")
        self.assertEqual(designer["provider"], "alpha")
        self.assertEqual(designer["effective_connection"], "alpha")

        # 6. DELETE /api/v1/models/connections/alpha removes the connection
        res = await self.client.delete(
            "/api/v1/models/connections/alpha",
            headers=self._headers("conn-del-1"),
        )
        self.assertEqual(res.status, 200)
        d = await res.json()
        self.assertNotIn("alpha", d["connections"])
        self.assertEqual(d["roles"]["dialog"], ["beta"])

        # 7. Verify models.updated event was emitted to the WS event stream
        with self.core.store.tx() as db:
            evts = [
                json.loads(v)["type"]
                for (v,) in db.execute("SELECT v FROM events").fetchall()
            ]
        self.assertIn("models.updated", evts)

        # 8. POST /api/v1/models/discover rescans the environment
        res = await self.client.post(
            "/api/v1/models/discover",
            headers=self._headers("discover-1"),
            json={},
        )
        self.assertEqual(res.status, 200)
        disc = await res.json()
        self.assertTrue(len(disc["catalog"]) >= 6)

        # 9. POST /api/v1/models/catalog/unknown/install returns 422
        res = await self.client.post(
            "/api/v1/models/catalog/unknown/install",
            headers=self._headers("inst-bad-1"),
            json={},
        )
        self.assertEqual(res.status, 422)

        # 10. POST /api/v1/models/catalog/antigravity/uninstall completes cleanly
        res = await self.client.post(
            "/api/v1/models/catalog/antigravity/uninstall",
            headers=self._headers("uninst-1"),
            json={},
        )
        self.assertEqual(res.status, 200)
        ubody = await res.json()
        self.assertTrue(ubody["uninstall"]["ok"])


if __name__ == "__main__":
    unittest.main()

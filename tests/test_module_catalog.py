"""Exercise catalog changes against a running Owner Channel and a real ZIP."""
import asyncio
import hashlib
import io
import json
import secrets
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from apogeus.modsystem import catalog
try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
except ImportError:
    TestClient = None

SOURCE = "https://catalog.example/modules.json"
MANIFEST = """id = "probe"
name = "Catalog test"
status = "active"
hypothesis = "Lifecycle"
created = 2026-01-01
tier = "installed"
"""
CODE = """def setup(api):
    values = api.store("count.json", {})
    @api.command("probe", "Count")
    def probe(arg):
        count = values.load().get("count", 0) + 1
        values.save({"count": count})
        return f"v1 {count}"
    api.every(900, "tick")(lambda: None)
    slot = api.background()
    api.expose("probe.slot", lambda: slot)
    api.expose("probe.confirm", lambda: api.submit("decision", 2, "Decision", lambda: "old").pending_id)
"""


def archive(body=CODE, extra=None):
    buf = io.BytesIO()
    with ZipFile(buf, "w") as out:
        out.writestr("probe/module.toml", MANIFEST)
        out.writestr("probe/module.py", body)
        if extra:
            out.writestr(extra, "test")
    return buf.getvalue()


class CatalogValidation(unittest.TestCase):
    def test_digest_and_archive_boundary(self):
        for data, digest in [(archive(extra="probe/../outside"), None), (archive(), "0"*64)]:
            with self.subTest(digest=digest), tempfile.TemporaryDirectory() as tmp:
                row = dict(id="probe", url="https://catalog.example/probe.zip", source=SOURCE,
                           sha256=digest or hashlib.sha256(data).hexdigest())
                with patch.object(catalog, "fetch", return_value=data), self.assertRaises(ValueError):
                    catalog.package(Path(tmp), row)
                self.assertFalse(list(Path(tmp).rglob("active.json")))

    def test_sources_are_explicit_https_origins(self):
        for source in ["http://catalog.example/", "https://user@catalog.example/index", "file:///tmp/index"]:
            with self.assertRaises(ValueError):
                catalog.checked_sources([source])


@unittest.skipIf(TestClient is None, "optional Owner Channel dependencies")
class CatalogLifecycle(unittest.IsolatedAsyncioTestCase):
    async def test_install_toggle_update_rollback_without_restarting(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            core = ChannelApp(home, provider_kind="echo")
            try:
                await self.scenario(home, core)
            finally:
                if core.memory._db:
                    core.memory._db.close()

    async def scenario(self, home, core):
        token = secrets.token_hex(32)
        headers = {"Authorization": "Bearer " + token}
        payload = archive()
        def fetch(url, hosts, limit, headers=None):
            if url == SOURCE:
                return json.dumps({"schema": 1, "modules": [dict(id="probe", version="1",
                    sha256=hashlib.sha256(payload).hexdigest(), url="probe.zip")]}).encode()
            self.assertEqual(url, "https://catalog.example/probe.zip")
            return payload

        with patch.object(catalog, "fetch", side_effect=fetch):
            async with TestClient(TestServer(application(core, token))) as http:
                async def write(path, body, method="POST", key=None, status=200):
                    task = asyncio.create_task(http.request(method, "/api/v1/modules/"+path, json=body,
                        headers={**headers, "Idempotency-Key": key or secrets.token_hex(8)}))
                    async with asyncio.timeout(6):
                        while not task.done():
                            core.pump_calls()
                            await asyncio.sleep(.005)
                    resp = task.result()
                    reply = await resp.json()
                    self.assertEqual(resp.status, status, reply)
                    return reply
                async def install(status=200, key=None):
                    return await write("catalog/install", {"source": SOURCE, "id":"probe",
                        "sha256":hashlib.sha256(payload).hexdigest()}, key=key, status=status)

                self.assertEqual((await http.get("/api/v1/modules/catalog")).status, 401)
                await write("catalog/sources", {"sources":[SOURCE], "previous":[catalog.OFFICIAL]}, "PUT")
                await write("catalog/sources", {"sources":[], "previous":[catalog.OFFICIAL]}, "PUT", status=409)
                self.assertEqual(catalog.sources(home), [SOURCE])
                response = await http.get("/api/v1/modules/catalog", headers=headers)
                self.assertEqual((await response.json())["entries"][0]["id"], "probe")
                async with http.ws_connect("/api/v1/events?after=0", headers=headers) as ws:
                    async def menu_event():
                        async with asyncio.timeout(4):
                            while True:
                                event = await ws.receive_json()
                                if event["type"] == "modules.updated":
                                    return event
                    await install(key="one")
                    event = await menu_event()
                    self.assertIn("probe", [r["name"] for r in event["data"]["commands"]])
                    await install(key="one")
                    self.assertEqual(core.registry.run_command("probe",""), "v1 1")
                    old_api = core.registry._apis["probe"]
                    other_jobs = [job for job in core.registry.jobs if job.module_id != "probe"]
                    pid = core.registry.call_service("probe.confirm")
                    self.assertIn(pid, core.permissions.pending)
                    slot = core.registry.call_service("probe.slot")
                    done = threading.Event()
                    slot.start("working", lambda: done.wait(8))
                    result = await write("probe/enabled", {"enabled": False})
                    with patch.object(core.registry, "notify") as notify:
                        old_api.notify("late result")
                        notify.assert_not_called()
                    self.assertTrue(slot.stop_event.is_set())
                    self.assertFalse(slot.start("stale", lambda: None))
                    self.assertTrue(next(m for m in result["modules"] if m["id"]=="probe")["stopping"])
                    await write("probe/enabled", {"enabled":True}, status=409)
                    done.set()
                    async with asyncio.timeout(2):
                        while slot.running:
                            await asyncio.sleep(.005)
                    event = await menu_event()
                    self.assertNotIn("probe", [r["name"] for r in event["data"]["commands"]])
                    self.assertNotIn(pid, core.permissions.pending)
                    self.assertIsNone(core.registry.run_command("probe",""))
                    payload = archive(CODE.replace("v1 {count}", "v2 {count}"))
                    await install()
                    self.assertNotIn("probe",core.registry.manifests)
                    await write("probe/enabled", {"enabled":True})
                    self.assertEqual(core.registry.run_command("probe",""), "v2 2")
                    self.assertEqual(sum(j.module_id=="probe" for j in core.registry.jobs),1)
                    self.assertEqual([id(j) for j in other_jobs],
                                     [id(j) for j in core.registry.jobs if j.module_id != "probe"])
                    payload = archive(CODE + "    raise ValueError('bad setup')\n")
                    await install(status=409)
                    self.assertEqual(core.registry.run_command("probe",""), "v2 3")
                    await write("catalog/sources", {"sources":[], "previous":[SOURCE]}, "PUT")
                    await install(status=409)
                    self.assertIn("probe", core.registry.commands)
                    self.assertFalse(ws.closed)
                restarted = ChannelApp(home, provider_kind="echo")
                try:
                    self.assertEqual(restarted.registry.run_command("probe",""), "v2 4")
                finally:
                    if restarted.memory._db:
                        restarted.memory._db.close()

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

try:
    from aiohttp import WSMsgType
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.music_api import MusicSources
    from bridge.server import application
except ImportError:
    TestClient = None
from bridge.store import Fault


class Devices:
    def __init__(self):
        self.revoked = set()

    async def verify(self, req, **kwargs):
        identity = req.headers.get("X-Test-Device")
        if not identity or identity in self.revoked:
            raise Fault(401, "unauthorized")
        return {"device_id": identity, "account_id": "owner", "role": "owner"}


@unittest.skipUnless(TestClient, "aiohttp not installed")
class MusicRelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.catalog = {}
        machines = [{"id": name, "name": "PC", "device_id": "device-" + name} for name in ("one", "two")]
        def service(name, *args):
            if name == "music.sources":
                self.catalog[args[0]] = args[1]
        core = SimpleNamespace(store=None, workspace=SimpleNamespace(list_machines=lambda: machines),
                               registry=SimpleNamespace(services={"music.sources": True}, call_service=service))
        self.devices = Devices()
        self.client = TestClient(TestServer(application(core, locugard=self.devices)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def connect(self, machine, title, size, output=False):
        ws = await self.client.ws_connect("/api/v1/music/source?output=" + str(int(output)), headers={"X-Test-Device": "device-" + machine})
        await ws.send_json([{"key": "library/song.wav", "size": size, "title": title}])
        self.assertEqual(await ws.receive_json(), {"ready": True, "count": 1})
        return ws

    async def test_controls_require_opt_in_and_receipt_from_target(self):
        headers = {"X-Test-Device": "device-two", "Idempotency-Key": "example"}
        payload = {"machine_id": "one", "card": "00000000-0000-4000-8000-000000000001", "action": "pause"}
        source = await self.connect("one", "Music", 12)
        response = await self.client.post("/api/v1/music/control", json=payload, headers=headers)
        self.assertEqual(response.status, 409)
        await source.close()
        target = await self.connect("one", "Music", 12, output=True)
        listing = await self.client.get("/api/v1/music/devices", headers=headers)
        self.assertEqual((await listing.json())["devices"], [{"machine_id": "one", "name": "PC"}])
        async with asyncio.TaskGroup() as group:
            sending = group.create_task(self.client.post("/api/v1/music/control", json=payload, headers=headers))
            command = await target.receive_json(timeout=3)
            self.assertEqual(command["action"], "pause")
            await target.send_json({"receipt": command["receipt"], "ok": True})
        self.assertEqual(await sending.result().json(), {"ok": True})
        await target.close()

    async def test_device_bound_catalog_and_multichunk_audio(self):
        payload = bytes(range(256)) * 1500
        first = await self.connect("one", "Track", len(payload))
        second = await self.connect("two", "Track", len(payload))
        first_id = self.catalog["one"][0]["id"]
        self.assertNotEqual(first_id, self.catalog["two"][0]["id"])
        route = "/api/v1/music/tracks/" + first_id
        self.assertEqual((await self.client.get(route)).status, 401)

        async def send():
            total = 0
            while total < len(payload):
                request = await first.receive_json(timeout=3)
                self.assertEqual(request["key"], "library/song.wav")
                self.assertEqual(request["offset"], total)
                chunk = payload[total:total+request["length"]]
                await first.send_bytes(chunk)
                total += len(chunk)
        async with asyncio.TaskGroup() as group:
            group.create_task(send())
            response = await self.client.get(route, headers={"X-Test-Device": "device-two"})
            self.assertEqual(await response.read(), payload)
        async with asyncio.TaskGroup() as group:
            get_range = group.create_task(self.client.get(route, headers={"X-Test-Device": "device-two", "Range": "bytes=4-9"}))
            query = await first.receive_json(timeout=3)
            self.assertEqual((query["offset"], query["length"]), (4, 6))
            await first.send_bytes(payload[4:10])
        self.assertEqual(get_range.result().status, 206)
        self.assertEqual(await get_range.result().read(), payload[4:10])
        await first.close()
        self.assertEqual((await self.client.get(route, headers={"X-Test-Device": "device-two"})).status, 404)
        renamed = await self.connect("one", "Renamed track", len(payload))
        self.assertEqual(first_id, self.catalog["one"][0]["id"])
        await renamed.close()
        await second.close()

    async def test_revoked_music_socket_closes_and_clears_catalog_automatically(self):
        with patch.object(MusicSources, "RECHECK_INTERVAL", 0.05):
            ws = await self.connect("one", "Track", 12, output=True)
            self.assertEqual(len(self.catalog["one"]), 1)
            self.devices.revoked.add("device-one")
            async with asyncio.timeout(3):
                while (await ws.receive()).type != WSMsgType.CLOSE:
                    self.assertFalse(ws.closed)
            self.assertEqual(ws.close_code, 1008)
            self.assertEqual(self.catalog["one"], [])
            listing = await self.client.get("/api/v1/music/devices", headers={"X-Test-Device": "device-two"})
            self.assertEqual((await listing.json())["devices"], [])

    async def test_revoked_music_socket_evicted_on_devices_control_and_content(self):
        headers = {"X-Test-Device": "device-two", "Idempotency-Key": "revoke-check"}
        payload = {"machine_id": "one", "card": "00000000-0000-4000-8000-000000000001", "action": "pause"}
        with patch.object(MusicSources, "RECHECK_INTERVAL", 60.0):
            # 1) Eviction on devices listing
            ws = await self.connect("one", "Track", 12, output=True)
            self.devices.revoked.add("device-one")
            listing = await self.client.get("/api/v1/music/devices", headers={"X-Test-Device": "device-two"})
            self.assertEqual(listing.status, 200)
            self.assertEqual((await listing.json())["devices"], [])
            self.assertEqual((await ws.receive(timeout=3)).type, WSMsgType.CLOSE)
            self.assertEqual(ws.close_code, 1008)
            self.assertEqual(self.catalog["one"], [])

            # 2) Eviction on control
            self.devices.revoked.clear()
            ws = await self.connect("one", "Track", 12, output=True)
            self.devices.revoked.add("device-one")
            response = await self.client.post("/api/v1/music/control", json=payload, headers=headers)
            self.assertEqual(response.status, 409)
            self.assertEqual((await ws.receive(timeout=3)).type, WSMsgType.CLOSE)
            self.assertEqual(ws.close_code, 1008)
            self.assertEqual(self.catalog["one"], [])

            # 3) Eviction on track content
            self.devices.revoked.clear()
            ws = await self.connect("one", "Track", 12, output=True)
            tid = self.catalog["one"][0]["id"]
            self.devices.revoked.add("device-one")
            response = await self.client.get("/api/v1/music/tracks/" + tid, headers={"X-Test-Device": "device-two"})
            self.assertEqual(response.status, 404)
            self.assertEqual((await ws.receive(timeout=3)).type, WSMsgType.CLOSE)
            self.assertEqual(ws.close_code, 1008)
            self.assertEqual(self.catalog["one"], [])


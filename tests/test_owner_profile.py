import asyncio
import tempfile
import unittest

try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
except ImportError:
    TestClient = None


@unittest.skipUnless(TestClient, "optional owner API dependencies unavailable")
class ProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_profile_is_editable_memory_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as home:
            app = ChannelApp(home, provider_kind="echo")
            app.memory.add("profile", "Люблю долгие прогулки.")
            token = "test-owner-token" * 3
            auth = {"Authorization": f"Bearer {token}"}
            path = "/api/v1/owner/profile"
            async with TestClient(TestServer(application(app, token))) as http:
                self.assertEqual((await http.get(path)).status, 401)
                initial = await (await http.get(path, headers=auth)).json()
                self.assertEqual(initial, dict(name="", birthday="", about=""))

                async def patch(key, expected, fields):
                    request = asyncio.create_task(http.patch(path, json=dict(expected=expected, fields=fields),
                                                             headers={**auth, "Idempotency-Key": key}))
                    async with asyncio.timeout(4):
                        while not request.done():
                            app.pump()
                            await asyncio.sleep(.01)
                    return await request

                fields = dict(name="Лена", birthday="29.02", about="Учусь играть на гитаре")
                self.assertEqual(await (await patch("save", initial, fields)).json(), fields)
                self.assertEqual((await patch("save", initial, fields)).status, 200)
                self.assertEqual((await patch("conflict", initial, {"name": "Ира"})).status, 409)
                self.assertEqual((await patch("invalid", fields, {"birthday": "31.04"})).status, 422)
                self.assertEqual((await patch("change", fields, {"about": "Учу аккорды"})).status, 200)
            restored = ChannelApp(home, provider_kind="echo")
            self.assertEqual(restored.memory.owner_profile(), dict(fields, about="Учу аккорды"))
            context = restored.memory.context("привет")
            for value in ("Люблю долгие прогулки.", "Учу аккорды", "Лена", "29.02"):
                self.assertIn(value, context)
            self.assertNotIn(fields["about"], context)
            restored.memory.forget("день рождения")
            self.assertEqual(restored.memory.owner_profile()["birthday"], "")

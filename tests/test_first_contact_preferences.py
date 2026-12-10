import asyncio
import datetime as dt
import tempfile
import unittest

from apogeus.assistant import Reply
from apogeus.channels.delivery import decode_report, encode_report
from apogeus.modsystem.api import ModuleAPI
try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
except ImportError:
    TestClient = None


@unittest.skipUnless(TestClient, "optional owner API dependencies unavailable")
class ContactPreferencesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.core = ChannelApp(self.home, provider_kind="echo")
        self.addCleanup(lambda: self.core.memory._db and self.core.memory._db.close())
        token = "owner-test" * 4
        self.auth = {"Authorization": f"Bearer {token}"}
        self.http = await self.enterAsyncContext(TestClient(TestServer(application(self.core, token))))

    async def read(self, section):
        response = await self.http.get("/api/v1/" + section, headers=self.auth)
        self.assertEqual(response.status, 200)
        return await response.json()

    async def patch(self, section, before, key, status=200, **changes):
        fields = {k: v for k, v in before.items() if k != "configured"}
        request = asyncio.create_task(self.http.patch("/api/v1/owner/first-contact/" + section,
            headers={**self.auth, "Idempotency-Key": key}, json={"expected": fields, "fields": {**fields, **changes}}))
        while not request.done():
            await asyncio.sleep(.005)
            self.core.pump_calls()
        response = await request
        self.assertEqual(response.status, status)
        return await response.json()

    async def test_identity_visible_immediately_conflict_and_restart(self):
        core = self.core
        core.memory.update_owner_profile({"name": "Имя", "about": "Сохранить"}, {"name": "", "about": ""})
        before = await self.read("owner/first-contact/identity")
        self.assertEqual(before["owner_name"], "Имя")
        await self.patch("identity", before, "invalid", 422, assistant_name=" ", address="вы")
        self.assertEqual(await self.read("owner/first-contact/identity"), before)
        changed = await self.patch("identity", before, "rename", assistant_name="Луна", owner_name="Капитан", address="вы")
        self.assertEqual(changed["assistant_name"], "Луна")
        self.assertEqual((await self.read("session"))["assistant_name"], "Луна")
        self.assertIn("Капитан", core.personality.system_prompt())
        self.assertIn("«вы»", core.personality.system_prompt())
        self.assertEqual(core.memory.owner_profile()["about"], "Сохранить")
        await self.patch("identity", before, "stale", 409, assistant_name="Другое")
        restored = ChannelApp(self.home, provider_kind="echo")
        self.assertEqual(restored.personality.assistant_name, "Луна")
        self.assertEqual(restored.contacts.assistant_name, "Луна")

    async def test_zone_and_quiet_hours_hold_and_release_real_reflection(self):
        core = self.core
        before = await self.read("owner/first-contact/routine")
        params = dict(initiative_mode="active", quiet_hours="22:00-07:00")
        await self.patch("routine", before, "bad-zone", 422, **params, timezone="../outside")
        self.assertEqual(await self.read("owner/first-contact/routine"), before)
        after = await self.patch("routine", before, "zone", **params, timezone="UTC+05:30")
        core.notifier.now = lambda: dt.datetime(2026, 12, 4, 17, tzinfo=dt.timezone.utc)
        core.registry.clock = core.notifier.now
        api = ModuleAPI(core.registry.manifests["initiative"], core.registry)
        self.assertFalse(api.suggestions_allowed())
        self.assertEqual(api.routine_now().hour, 22)
        def replies():
            with core.store.tx() as db:
                return core.store.page(db, 999)["messages"]
        report = Reply("", source=core.registry.module_source("initiative"))
        report.reflect_raw = "Можно прогуляться."
        core._deliver_report(None, report)
        self.assertEqual(replies(), [])
        core.notifier.send = core.notify_owner
        core.notifier.notify("Запрошенное уведомление", urgent=True)
        self.assertEqual(replies()[-1]["text"], "Запрошенное уведомление")
        restored = ChannelApp(self.home, provider_kind="echo")
        self.addCleanup(lambda: restored.memory._db and restored.memory._db.close())
        restored.notifier.now = lambda: dt.datetime(2026, 12, 5, 1, 30, tzinfo=dt.timezone.utc)
        restored.notifier.release_reflections(lambda payload: restored._deliver_report(None, decode_report(payload)))
        self.assertEqual(replies()[-1]["text"], "Можно прогуляться.")
        await self.patch("routine", after, "quiet", initiative_mode="quiet")
        core.registry.clock = lambda: dt.datetime(2026, 12, 5, 6, tzinfo=dt.timezone.utc)
        self.assertFalse(api.suggestions_allowed())
        self.assertFalse(api.reflect("Тихий час"))
        core._deliver_report(None, decode_report(encode_report(report)))
        self.assertEqual(len(replies()), 2)

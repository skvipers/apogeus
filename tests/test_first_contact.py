import asyncio
import json
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from apogeus.llm.providers import Completion, ProviderError

try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
except ImportError:
    TestClient = None


@unittest.skipUnless(TestClient, "optional owner API dependencies unavailable")
class FirstContactTests(unittest.IsolatedAsyncioTestCase):
    path = "/api/v1/owner/first-contact"

    async def asyncSetUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.core = ChannelApp(self.home, provider_kind="echo")
        self.addCleanup(lambda: self.core.memory._db and self.core.memory._db.close())
        token = "test-owner-token" * 3
        self.auth = {"Authorization": f"Bearer {token}"}
        self.http = await self.enterAsyncContext(TestClient(TestServer(application(self.core, token))))

    async def step(self, step, status="completed", *, key=None, expected=200):
        resp = await self.http.post(self.path + "/step", json={"step": step, "status": status},
                                    headers={**self.auth, "Idempotency-Key": key or (step + status)})
        data = await resp.json()
        self.assertEqual(resp.status, expected, data)
        return data

    async def read(self):
        return await (await self.http.get(self.path, headers=self.auth)).json()

    async def test_language_is_per_request_and_keeps_instance_facts(self):
        english = await (await self.http.get(self.path, headers={**self.auth, "Accept-Language": "en-US"})).json()
        russian = await self.read()
        self.assertEqual(english["steps"], russian["steps"])
        self.assertEqual(self.checks(english), self.checks(russian))
        self.assertEqual(english["documents"][0]["title"], "Operator guide")
        self.assertIn("Assistant name: " + self.core.personality.assistant_name, english["documents"][1]["text"])
        self.assertEqual(russian["documents"][0]["title"], "Руководство Оператора")

    @staticmethod
    def checks(state):
        return {r["id"]: r["status"] for r in state["readiness"]}

    async def test_skip_resume_unique_act_and_history_across_clients_and_restart(self):
        initial = await self.read()
        self.assertEqual(initial["state"], "pending")
        self.assertEqual(initial["current_step"], "welcome")
        self.assertCountEqual([doc["id"] for doc in initial["documents"]], ["guide", "passport", "principles"])
        self.assertIsNone(initial["act"])
        self.assertEqual(self.checks(initial), dict(core="ready", memory="ready", profile="pending",
                                                    routine="pending", model="pending"))
        await self.step("routine", expected=409)
        skipped = await self.step("welcome", "skipped")
        self.assertEqual(skipped["current_step"], "first_task")
        self.assertEqual(self.checks(skipped)["profile"], "skipped")
        self.assertEqual(self.checks(skipped)["routine"], "skipped")
        finishes = await asyncio.gather(self.step("first_task", "skipped", key="device-a"),
                                        self.step("first_task", "skipped", key="device-b"))
        self.assertEqual(finishes[0]["act"], finishes[1]["act"])
        self.assertEqual(finishes[0]["state"], "completed")
        self.assertEqual((await self.step("welcome", "skipped"))["state"], "completed")
        await self.step("welcome", key="device-a", expected=409)
        await self.step("welcome", key="replay")
        await self.step("identity", "skipped", key="review-profile")
        await self.step("first_task", key="revisit")
        final = await self.read()
        self.assertEqual(final["act"], finishes[0]["act"])
        self.assertEqual([doc for doc in final["documents"] if doc["id"] == "act"], [final["act"]])
        with self.core.store.tx() as db:
            rows = [json.loads(v) for v, in db.execute("SELECT v FROM messages")]
            acts = [r for r in rows if r["cards"][0]["id"] == "first-contact:v1:act"]
            self.assertEqual(len(acts), 1)
            self.assertEqual(acts[0]["cards"][0]["type"], "operator_notice")
            self.assertTrue(all(r["text"] and r["source"] == {"kind": "system"} for r in rows))
            self.assertEqual(len(rows), len({r["cards"][0]["id"] for r in rows}))
        restored = ChannelApp(self.home, provider_kind="echo")
        from bridge.first_contact import view
        self.assertEqual(view(restored)["act"], final["act"])

    async def test_proof_tracks_real_probe_result_and_current_dialog_configuration(self):
        core = self.core
        cid = core.models.role_ids("dialog")[0]
        conn = core.models.connections[cid]
        route = f"/api/v1/models/connections/{cid}/test"
        async def probe():
            result = await (await self.http.post(route, json={}, headers={**self.auth, "Idempotency-Key": "probe"})).json()
            if result.get("status") == "pending":
                aid = result["action_id"]
                async with asyncio.timeout(5):
                    decision = asyncio.ensure_future(self.http.post(
                        f"/api/v1/actions/{aid}/decision", json={"choice": "once"},
                        headers={**self.auth, "Idempotency-Key": f"confirm-{aid}"}))
                    while not decision.done():
                        core.pump()
                        await asyncio.sleep(0.01)
                    response = await decision
                self.assertEqual(response.status, 200)
                return (await response.json())["probe_result"]
            return result
        self.assertTrue((await probe())["ok"])  # Echo can respond, but is not a dialog readiness proof.
        self.assertEqual(self.checks(await self.read())["model"], "pending")
        conn.kind, conn.model = "codex", "test-model"
        conn.provider = Mock()
        conn.provider.complete.return_value = Completion("OK", "codex")
        self.assertEqual(self.checks(await self.read())["model"], "pending")
        self.assertTrue((await probe())["ok"])
        await self.step("model")
        self.assertEqual(self.checks(await self.read())["model"], "ready")
        conn.options["base_url"] = "https://private-host.invalid/example"
        state = await self.read()
        self.assertNotIn("private-host", json.dumps(state))
        self.assertNotIn("model", state["steps"])
        self.assertEqual(self.checks(state)["model"], "pending")
        conn.provider.complete.side_effect = ProviderError("Unauthorized. Secret-token-never-copy")
        self.assertFalse((await probe())["ok"])
        state = await self.read()
        self.assertEqual(self.checks(state)["model"], "error")
        self.assertNotIn("Secret-token", json.dumps(state))
        await self.step("model", key="failed-probe", expected=409)

    async def test_completed_preferences_and_readiness_cards_require_real_state(self):
        await self.step("welcome")
        await self.step("identity", key="unsaved", expected=409)
        self.core.personality.save_preferences({"owner_address": "", "initiative_mode": "quiet"})
        await self.step("identity")
        await self.step("routine")
        await self.step("principles")
        state = await self.step("readiness")
        self.assertEqual(self.checks(state)["profile"], "ready")
        self.assertEqual(self.checks(state)["routine"], "ready")
        self.assertFalse(state["capabilities"]["music"])
        with patch.dict(self.core.registry.commands, music=self.core.registry.commands["note"]):
            self.assertTrue((await self.read())["capabilities"]["music"])
        with self.core.store.tx() as db:
            report = json.loads(db.execute("SELECT v FROM messages ORDER BY seq DESC LIMIT 1").fetchone()[0])
            self.assertEqual(report["cards"][0]["type"], "readiness_report")
            self.assertEqual(report["cards"][0]["readiness"], state["readiness"])
            self.assertIn("Модель", report["text"])
        self.assertFalse(self.core.permissions.choices_path.exists())

    async def test_only_owner_can_read_documents_or_change_progress(self):
        self.assertEqual((await self.http.get(self.path)).status, 401)
        guest = Mock()
        guest.verify = AsyncMock(return_value={"account_id": "acc_" + "1" * 16, "role": "guest"})
        async with TestClient(TestServer(application(self.core, locugard=guest))) as http:
            self.assertEqual((await http.get(self.path)).status, 403)
            self.assertEqual((await http.post(self.path + "/step", json={})).status, 403)

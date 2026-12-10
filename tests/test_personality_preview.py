import asyncio
import hashlib
import json
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock

from apogeus.llm.models import Connection, InstanceLimits, ModelRegistry
from apogeus.llm.providers import Completion, EchoProvider, ProviderError

try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
except ImportError:
    TestClient = None


@unittest.skipUnless(TestClient, "optional owner API dependencies unavailable")
class PersonalityPreviewTests(unittest.IsolatedAsyncioTestCase):
    path = "/api/v1/owner/personality"
    style = {"address": "вы", "humor": 0, "verbosity": 2}

    async def asyncSetUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.app = ChannelApp(home, provider_kind="echo")
        self.addCleanup(lambda: self.app.memory._db and self.app.memory._db.close())
        token = "test-owner-token" * 3
        self.auth = {"Authorization": f"Bearer {token}"}
        self.http = await self.enterAsyncContext(TestClient(TestServer(application(self.app, token))))

    async def sample(self, key, messages, style=None):
        return await self.http.post(self.path + "/preview", headers={**self.auth, "Idempotency-Key": key},
                                    json={"style": self.style if style is None else style, "messages": messages})

    async def test_apply_shares_chat_style_and_preserves_other_overrides(self):
        a = self.app.assistant
        a.handle("/style quiet_hours 22:00-06:00")
        a.handle("/style humor 3")
        a.handle("/style directness 2")
        initial = await (await self.http.get(self.path, headers=self.auth)).json()
        self.assertEqual(initial["humor"], 3)
        self.assertEqual(initial["directness"], 2)
        patch = lambda style, key: self.http.patch(self.path, json=style,
                                                   headers={**self.auth, "Idempotency-Key": key})
        for i, bad in enumerate([{"address": "я"}, {"humor": True}, {"verbosity": "1"}, {"quiet_hours": ""}]):
            self.assertEqual((await patch({**self.style, **bad}, f"bad{i}")).status, 422)
        self.assertEqual(await (await self.http.get(self.path, headers=self.auth)).json(), initial)
        self.assertEqual(await (await patch(self.style, "apply")).json(), self.style)
        self.assertEqual(self.app.personality.style()["directness"], 2)
        self.assertEqual(self.app.personality.style()["quiet_hours"], "22:00-06:00")
        self.assertIn("Обращайся к владельцу на «вы»", self.app.personality.system_prompt())
        a.handle("/style humor 1")
        self.assertEqual(await (await patch(self.style, "apply")).json(), self.style)
        self.assertEqual(self.app.personality.style()["humor"], 1)

    async def test_draft_conversation_uses_model_once_without_chat_or_directive_effects(self):
        a = self.app.assistant
        before_style = self.app.personality.style()
        old_history = a.history()
        self.app.memory.add("profile", "private-test-fact")
        entered, release = threading.Event(), threading.Event()
        def complete(system, prompt, **kwargs):
            entered.set()
            release.wait(5)
            return Completion("@remember world: не сохранять", "sample")
        provider = Mock()
        provider.name = "sample"
        provider.model = "sample-model"
        provider.complete.side_effect = complete
        a.provider = provider
        messages = [{"role": "user", "text": "Первая"}, {"role": "assistant", "text": "Ответ"},
                    {"role": "user", "text": "Продолжай"}]
        draft = {**self.style, "directness": 0}
        request = asyncio.create_task(self.sample("chat", messages, draft))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            second = await asyncio.wait_for(self.sample("chat", messages, draft), 2)
            self.assertEqual(second.status, 409)
            conflict = await self.sample("chat", messages[:1])
            self.assertEqual(conflict.status, 409)
            self.assertEqual((await conflict.json())["error"]["code"], "key_conflict")
        finally:
            release.set()
        result = await (await request).json()
        self.assertEqual(result, {"text": "@remember world: не сохранять"})
        self.assertEqual(await (await self.sample("chat", messages, draft)).json(), result)
        provider.complete.assert_called_once()
        system, prompt = provider.complete.call_args.args
        self.assertIn("Обращайся к владельцу на «вы»", system)
        self.assertIn("Не шути вовсе", system)
        self.assertIn("Формулируй замечания мягко", system)
        self.assertNotIn("private-test-fact", system + prompt)
        self.assertEqual(json.loads(prompt), messages)
        self.assertEqual(before_style, self.app.personality.style())
        self.assertEqual(a.history(), old_history)
        self.assertEqual(self.app.memory.entries("world"), [])
        self.assertIn("personality.preview", a.model_log.read_text(encoding="utf-8"))
        with self.app.store.tx() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)

    async def test_echo_not_used_as_primary_or_after_provider_error(self):
        messages = [{"role": "user", "text": "Привет"}]
        self.assertEqual((await (await self.sample("implicit", messages)).json())["error"]["code"],
                         "personality_model_required")
        echo = EchoProvider()
        real = Mock()
        real.complete.side_effect = ProviderError("unavailable")
        self.app.assistant.models = ModelRegistry(
            {"real": Connection("real", "codex", provider=real),
             "echo": Connection("echo", "echo", provider=echo)},
            {"dialog": ["real", "echo"]}, InstanceLimits())
        failed = await self.sample("fallback", messages)
        self.assertEqual((await failed.json())["error"]["code"], "personality_model_unavailable")
        self.assertFalse(echo.calls)
        real.complete.assert_called_once()

    async def test_restart_retries_only_an_abandoned_preview_and_replays_its_result(self):
        messages = [{"role": "user", "text": "Повторить"}]
        payload = {"style": self.style, "messages": messages}
        signature = hashlib.sha256(json.dumps(["POST", "owner/personality/preview", payload],
                                              sort_keys=True).encode()).hexdigest()
        with self.app.store.tx() as db:
            db.execute("INSERT INTO requests VALUES (?,?,0,?)",
                       ("interrupted", signature, json.dumps({"operation": "personality.preview", "run": "old"})))
            db.execute("INSERT INTO requests VALUES (?,?,0,'{}')", ("unrelated", "other"))
        model = self.app.assistant.complete_model = Mock(return_value=Completion("Готово", "test"))
        self.assertEqual(await (await self.sample("interrupted", messages)).json(), {"text": "Готово"})
        self.assertEqual(await (await self.sample("interrupted", messages)).json(), {"text": "Готово"})
        model.assert_called_once()
        with self.app.store.tx() as db:
            self.assertEqual(db.execute("SELECT status,v FROM requests WHERE k='unrelated'").fetchone(), (0, "{}"))

    async def test_validates_history_and_requires_owner(self):
        for i, history in enumerate([[], [{"role": "assistant", "text": "ответ"}],
                                     [{"role": "user", "text": "x" * 2001}],
                                     [{"role": "user", "text": "x"}] * 3]):
            self.assertEqual((await self.sample(f"invalid{i}", history)).status, 422)
        self.assertEqual((await self.http.get(self.path)).status, 401)
        guest = Mock()
        guest.verify = AsyncMock(return_value={"account_id": "acc_" + "1" * 16, "role": "guest"})
        async with TestClient(TestServer(application(self.app, locugard=guest))) as http:
            for method, route in [("GET", self.path), ("PATCH", self.path), ("POST", self.path + "/preview")]:
                self.assertEqual((await http.request(method, route)).status, 403)

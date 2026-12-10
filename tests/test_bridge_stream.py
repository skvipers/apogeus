import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path

try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
    _HAS_AIOHTTP = True
except ImportError:
    _HAS_AIOHTTP = False

from apogeus.llm.providers import Completion, ProviderError


class WaitingProvider:
    name = "test-stream"

    def __init__(self, fail):
        self.finish = threading.Event()
        self.fail = fail

    def complete_stream(self, system, prompt, *, on_delta, images=None):
        on_delta("Hello")
        if not self.finish.wait(8):
            raise RuntimeError("test timed out")
        on_delta("@thought private")
        if self.fail:
            raise ProviderError("interrupted")
        return Completion("Final answer", self.name)


@unittest.skipUnless(_HAS_AIOHTTP, "aiohttp not installed")
class StreamingTest(unittest.IsolatedAsyncioTestCase):
    async def test_live_voice_only_reads_complete_sentences_of_the_requested_turn(self):
        from unittest.mock import Mock
        from apogeus.llm.providers import EchoProvider

        home = self.enterContext(tempfile.TemporaryDirectory())
        app = ChannelApp(home, provider=EchoProvider("ok"))
        app.transcriber = Mock()
        app.speaker = Mock(engine="test")
        app.speaker.speak.return_value = b"wav"
        with app.store.tx() as db:
            parent = app.store.message(db, "owner", "Привет", "app")
            other = app.store.message(db, "owner", "Другое", "app")
            app.store.message(db, "assistant", "Чужая реплика", "app", parent=other["id"])
            partial = app.store.message(db, "assistant", "Привет! Как де", "app",
                                        parent=parent["id"], status="streaming")
        token = "v" * 32
        async with TestClient(TestServer(application(app, token)),
                              headers={"Authorization": "Bearer " + token}) as http:
            route = "/api/v1/voice/reply/" + parent["id"]
            first = await (await http.post(route)).json()
            self.assertEqual((first["text"], first["audio"]), ("Привет!", "d2F2"))
            cursor = {"offset": str(first["offset"]), "prefix": first["prefix"]}
            self.assertEqual(await (await http.post(route, params=cursor)).json(), {"state": "waiting"})
            with app.store.tx() as db:
                partial.update(text="Привет! Как дела?", status="complete")
                app.store.update(db, partial)
            second = await (await http.post(route, params=cursor)).json()
            self.assertEqual(second["text"], " Как дела?")
            for prefix in (second["prefix"], "revised"):
                response = await http.post(route, params={"offset": str(second["offset"]), "prefix": prefix})
                self.assertEqual(await response.json(), {"state": "done"})
            self.assertEqual(app.speaker.speak.call_count, 2)
            release = threading.Event()
            def fragments(text, emit):
                emit("Zmlyc3Q=")
                if not release.wait(5):
                    raise TimeoutError("client waited for the whole sentence")
                emit("bGFzdA==")
            app.speaker.stream_wav.side_effect = fragments
            async with http.post(route, headers={"Accept": "application/x-ndjson"}) as stream:
                try:
                    first_packet = await asyncio.wait_for(stream.content.readline(), 2)
                    self.assertEqual(json.loads(first_packet)["audio"], "Zmlyc3Q=")
                finally:
                    release.set()
                self.assertEqual(json.loads(await stream.content.readline())["audio"], "bGFzdA==")
                self.assertEqual(json.loads(await stream.content.readline())["offset"], first["offset"])
            for text in ("/yes 1", "\\yes 1"):
                response = await http.post("/api/v1/messages", json={"input_mode": "voice", "text": text},
                                           headers={"Idempotency-Key": text[0] + "test"})
                self.assertEqual((response.status, (await response.json())["error"]["code"]), (422, "voice_command"))

    async def test_standalone_reaction_completes_the_owner_message(self):
        from apogeus.llm.providers import EchoProvider

        with tempfile.TemporaryDirectory() as home:
            app = ChannelApp(home, provider=EchoProvider("@react 🎉"))
            try:
                with app.store.tx() as db:
                    owner = app.store.message(db, "owner", "Всё заработало!", "app")
                    db.execute("INSERT INTO jobs(id,state) VALUES (?,'queued')", (owner["id"],))
                app.process_one()
                with app.store.tx() as db:
                    rows = app.store.page(db, 100)["messages"]
                self.assertEqual(len(rows), 1)
                self.assertEqual((rows[0]["id"], rows[0]["assistant_reaction"], rows[0]["status"]),
                                 (owner["id"], "🎉", "complete"))
                self.assertIsNone(rows[0]["reaction"])
            finally:
                if app.memory._db:
                    app.memory._db.close()

    async def exchange(self, home, provider):
        app = ChannelApp(home, provider=provider)
        token = "t" * 32
        async with TestClient(
            TestServer(application(app, token)),
            headers={"Authorization": "Bearer " + token},
        ) as http:
            base = "/api/v1/"

            async def snapshot():
                return await (await http.get(base + "snapshot")).json()

            cursor = (await snapshot())["cursor"]
            response = await http.post(
                base + "messages",
                json={"text": "test"},
                headers={"Idempotency-Key": "q"},
            )
            owner = await response.json()
            job = asyncio.create_task(asyncio.to_thread(app.process_one))
            try:
                async with http.ws_connect(base + "events?after=" + cursor) as ws:
                    events = [await ws.receive_json(timeout=4) for _ in range(3)]
                    self.assertEqual(
                        [e["type"] for e in events],
                        ["message.created", "message.created", "message.delta"],
                    )
                    mid = events[1]["data"]["id"]
                    self.assertEqual(events[1]["data"]["source"], {"kind": "agent"})
                    self.assertEqual(events[2]["data"], {"id": mid, "delta": "Hello"})
                partial = await snapshot()
                self.assertEqual(partial["messages"][-1]["status"], "streaming")
                self.assertEqual(partial["messages"][-1]["text"], "Hello")
                async with http.ws_connect(
                    base + "events?after=" + partial["cursor"]
                ) as ws:
                    provider.finish.set()
                    event = await ws.receive_json(timeout=4)
                    self.assertEqual(event["type"], "message.updated")
                    result = event["data"]
                    self.assertEqual(
                        (result["id"], result["reply_to"]), (mid, owner["id"])
                    )
                    self.assertEqual(
                        result["status"], "failed" if provider.fail else "complete"
                    )
                    self.assertNotIn("private", result["text"])
                    self.assertEqual(result["source"], {"kind": "system" if provider.fail else "agent"})
                    if not provider.fail:
                        self.assertEqual(result["text"], "Final answer")
                self.assertEqual(len((await snapshot())["messages"]), 2)
            finally:
                provider.finish.set()
                await job
                if app.memory._db:
                    app.memory._db.close()

    async def test_resume_and_final(self):
        with tempfile.TemporaryDirectory() as home:
            await self.exchange(home, WaitingProvider(False))

    async def test_error_after_delta(self):
        with tempfile.TemporaryDirectory() as home:
            await self.exchange(home, WaitingProvider(True))

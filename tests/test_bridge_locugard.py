import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock

try:
    from aiohttp import WSMsgType
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
    from bridge.store import Fault
    _HAS_AIOHTTP = True
except ImportError:
    _HAS_AIOHTTP = False


@unittest.skipUnless(_HAS_AIOHTTP, "aiohttp not installed")
class SessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_app_guest_grant_isolation_replay_and_removal(self):
        identity = AsyncMock()
        with tempfile.TemporaryDirectory() as home:
            core = ChannelApp(home, provider_kind="echo")
            core.permissions.channel = lambda: True
            accounts = ["acc_" + digit * 16 for digit in "12"]
            async with TestClient(TestServer(application(core, locugard=identity))) as client:
                async def request(account, method, path, role="guest", **kwargs):
                    identity.verify.return_value = dict(role=role, account_id=account, device_id="device", session_id="session")
                    task = asyncio.create_task(client.request(method, "/api/v1/" + path, **kwargs))
                    async with asyncio.timeout(5):
                        while not task.done():
                            core.pump_calls()
                            await asyncio.sleep(.005)
                    return await task

                for account in accounts:
                    self.assertEqual((await request(account, "GET", "session")).status, 403)
                    pending = core.guests.command(f"app-add {account} Гость")
                    core.permissions.confirm(pending.confirm_pid)
                    self.assertEqual((await (await request(account, "GET", "session")).json())["role"], "guest")
                    for path in ("events?after=0", "settings", "snapshot", "guests"):
                        self.assertEqual((await request(account, "GET", path)).status, 403)
                    self.assertEqual((await request(account, "POST", "messages")).status, 403)
                    self.assertEqual((await request(account, "PUT", "modules/cinema/tmdb-key")).status, 403)
                    for method, route in (("GET", "modules/catalog"), ("PUT", "modules/catalog/sources"),
                                          ("POST", "modules/catalog/install"), ("POST", "modules/cinema/enabled")):
                        self.assertEqual((await request(account, method, route)).status, 403)
                    args = dict(json={"text": account}, headers={"Idempotency-Key": "one"})
                    with core.store.tx() as db:
                        db.execute("INSERT INTO guest_turns VALUES (?,1,'interrupted','hello',NULL)", (account,))
                    first = await request(account, "POST", "guest/messages", **args)
                    self.assertEqual(first.status, 200)
                    replay = await request(account, "POST", "guest/messages", **args)
                    self.assertEqual(await first.json(), await replay.json())
                    rows = await (await request(account, "GET", "guest/messages")).json()
                    self.assertEqual([r["text"] for r in rows["turns"]], [account])
                    self.assertEqual(rows["turns"][0]["seq"], 2)
                    interrupted = await request(account, "POST", "guest/messages", json={"text": "hello"},
                                                headers={"Idempotency-Key": "interrupted"})
                    self.assertEqual((interrupted.status, (await interrupted.json())["error"]["code"]),
                                     (409, "turn_interrupted"))
                listed = (await (await request("acc_" + "0" * 16, "GET", "guests", role="owner")).json())["guests"]
                self.assertEqual([g["account_id"] for g in listed], accounts)
                self.assertEqual([g["used_today"] for g in listed], [1, 1])
                limited = core.guests.command("limit " + accounts[1] + " 1")
                core.permissions.confirm(limited.confirm_pid)
                refused = await request(accounts[1], "POST", "guest/messages", json={"text": "ещё"},
                                        headers={"Idempotency-Key": "two"})
                self.assertEqual((refused.status, (await refused.json())["error"]["code"]), (429, "guest_daily_limit"))
                with core.store.tx() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
                pending = core.guests.command("remove " + accounts[0])
                core.permissions.confirm(pending.confirm_pid)
                self.assertEqual((await request(accounts[0], "GET", "guest/messages")).status, 403)
                self.assertEqual((await request(accounts[1], "GET", "guest/messages")).status, 200)

    async def test_identity_and_socket_revocation(self):
        identity = AsyncMock()
        identity.verify.return_value = dict(account_id="acc_1", device_id="dev_2", session_id="s_3")
        with tempfile.TemporaryDirectory() as home:
            app = application(ChannelApp(home, provider_kind="echo"), locugard=identity)
            async with TestClient(TestServer(app)) as client:
                response = await client.get("/api/v1/session")
                self.assertEqual(response.status, 200)
                session = await response.json()
                self.assertEqual((session["account_id"], session["device_id"]), ("acc_1", "dev_2"))
                ws = await client.ws_connect("/api/v1/events?after=0")
                identity.verify.side_effect = Fault(401, "unauthorized")
                async with asyncio.timeout(6):
                    while (await ws.receive()).type != WSMsgType.CLOSE:
                        self.assertFalse(ws.closed)
                self.assertEqual(ws.close_code, 1008)

    async def test_app_guest_messages_respect_pause(self):
        identity = AsyncMock()
        account = "acc_" + "a" * 16
        with tempfile.TemporaryDirectory() as home:
            core = ChannelApp(home, provider_kind="echo")
            core.permissions.channel = lambda: True
            pending = core.guests.command(f"app-add {account} Гость")
            core.permissions.confirm(pending.confirm_pid)
            async with TestClient(TestServer(application(core, locugard=identity))) as client:
                async def request(method, path, **kwargs):
                    identity.verify.return_value = dict(role="guest", account_id=account, device_id="device", session_id="session")
                    task = asyncio.create_task(client.request(method, "/api/v1/" + path, **kwargs))
                    async with asyncio.timeout(5):
                        while not task.done():
                            core.pump_calls()
                            await asyncio.sleep(.005)
                    return await task

                first = await request("POST", "guest/messages", json={"text": "до паузы"},
                                      headers={"Idempotency-Key": "k1"})
                self.assertEqual(first.status, 200)
                first_body = await first.json()
                calls_before = len(core.provider.calls)

                core.assistant.handle_full("/stop")
                self.assertTrue(core.assistant.pause.paused)

                # Read-only session/history and replay of already completed turn stay available
                self.assertEqual((await request("GET", "session")).status, 200)
                self.assertEqual((await request("GET", "guest/messages")).status, 200)
                replay = await request("POST", "guest/messages", json={"text": "до паузы"},
                                       headers={"Idempotency-Key": "k1"})
                self.assertEqual(replay.status, 200)
                self.assertEqual(await replay.json(), first_body)
                self.assertEqual(len(core.provider.calls), calls_before)

                # New guest message during pause is rejected without calling model or consuming quota
                blocked = await request("POST", "guest/messages", json={"text": "в паузе"},
                                        headers={"Idempotency-Key": "k2"})
                self.assertEqual(blocked.status, 503)
                self.assertEqual((await blocked.json())["error"]["code"], "assistant_paused")
                self.assertEqual(len(core.provider.calls), calls_before)
                self.assertEqual(core.guests.app_guests()[0]["used_today"], 1)
                with core.store.tx() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM guest_turns WHERE account=?", (account,)).fetchone()[0], 1)
                pause_log = (core.cfg.data_dir / "logs" / "pause.log").read_text(encoding="utf-8")
                self.assertIn(f"сообщение гостя {account}", pause_log)

                # After /start, the same Idempotency-Key works normally
                core.assistant.handle_full("/start")
                resumed = await request("POST", "guest/messages", json={"text": "в паузе"},
                                        headers={"Idempotency-Key": "k2"})
                self.assertEqual(resumed.status, 200)
                self.assertGreater(len(core.provider.calls), calls_before)
                self.assertEqual(core.guests.app_guests()[0]["used_today"], 2)

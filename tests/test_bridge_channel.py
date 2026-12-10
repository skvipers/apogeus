import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

try:
    from aiohttp import FormData
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
    _HAS_AIOHTTP = True
except ImportError:
    _HAS_AIOHTTP = False

from apogeus.assistant import Reply
from apogeus.permissions import Action, Level, Risk


@unittest.skipUnless(_HAS_AIOHTTP, "aiohttp not installed")
class ChannelTest(unittest.IsolatedAsyncioTestCase):
    def test_system_notes_survive_new_and_streamed_replies(self):
        import json

        with tempfile.TemporaryDirectory() as home:
            core = ChannelApp(home, provider_kind="echo")
            notes = ["Remembered: test", "Module result\nwith details"]
            reply = Reply("Done.\n\n(" + ")\n(".join(notes) + ")", system_notes=notes)
            with core.store.tx() as db:
                core.capture(db, reply, "app")
                partial = core.store.message(db, "assistant", "...", "app", status="streaming")
                core.capture(db, reply, "app", partial_id=partial["id"])
                rows = [json.loads(v) for v, in db.execute("SELECT v FROM messages")]
            self.assertEqual([row["system_notes"] for row in rows], [notes, notes])
            self.assertTrue(all(row["text"] == reply.text for row in rows))

    async def test_weather_uses_the_configured_city_for_english_chat_and_cards(self):
        import datetime as dt
        import json
        import time
        from apogeus.modsystem.api import module_ui_language
        from modules.installed.leisure.module import DAILY, HOURLY

        with tempfile.TemporaryDirectory() as home:
            core = ChannelApp(home, provider_kind="echo")
            core.assistant.render = False
            data = core.cfg.data_dir / "modules" / "leisure"
            day = dt.date.today().isoformat()
            city = "New York"
            (data / "config.json").write_text(json.dumps({"city": city}), encoding="utf-8")
            hourly = dict(time=[day + "T12:00"], temperature_2m=[7], precipitation=[0],
                          precipitation_probability=[0], wind_speed_10m=[3])
            daily = dict(time=[day], temperature_2m_min=[2], temperature_2m_max=[7],
                         precipitation_sum=[0], precipitation_probability_max=[0])
            (data / "forecast.json").write_text(json.dumps(dict(location=[city, "", ""],
                fields=[HOURLY, DAILY], ts=time.time(), hourly=hourly, daily=daily)), encoding="utf-8")
            for question in ("Good morning, Omi. What's the weather like today?", "Какая сегодня погода?"):
                system, _ = core.assistant.build_prompt(question)
                self.assertIn(city, system)
                self.assertIn("2°…7°", system)
            self.assertNotIn(city, core.registry.context_for("Please explain how a train works."))
            core.assistant._append_history("owner", "What's the weather like today?")
            core.assistant._append_history("assistant", "In Tbilisi it was drizzling.")
            for other in ("What's the weather in Paris?", "Translate 'weather' into French.",
                          "Will it rain in London tomorrow?", "Погода в Париже?"):
                self.assertIsNone(core.registry.call_service("leisure.default_forecast", other, "Omi"))
            token = "x" * 32
            async with TestClient(TestServer(application(core, token))) as client:
                cases = [("en-US", "/weather", "Weather for New York"), ("ru", "/weather", "Погода, New York"),
                         ("en", "Good morning, Omi. What's the weather like today?", "New York today"),
                         ("ru", "Какая сегодня погода?", "New York, сегодня")]
                for idx, (lang, text, expected) in enumerate(cases):
                    accepted = await client.post("/api/v1/messages", json={"text": text},
                        headers={"Authorization": "Bearer " + token, "Accept-Language": lang, "Idempotency-Key": str(idx)})
                    self.assertEqual(accepted.status, 201)
                    core.process_one()
                    with core.store.tx() as db:
                        reply = core.store.page(db, 100)["messages"][-1]
                        svg_id = reply["attachments"][0]["id"]
                        svg = db.execute("SELECT body FROM files WHERE id=?", (svg_id,)).fetchone()[0].decode()
                    self.assertIn(expected, reply["text"])
                    self.assertNotIn("Tbilisi", reply["text"])
                    self.assertIn("Weather · New York" if lang.startswith("en") else "Погода · New York", svg)
                    card, = reply["cards"]
                    self.assertEqual(card["city"], city)
                    self.assertIn("ride", card["headline_en"])
                    self.assertEqual(card["days"][0]["label_en"], "today")
            self.assertEqual(module_ui_language.get(), "ru")

    async def test_owner_pdf_question_refers_to_each_archived_copy_in_order(self):
        with tempfile.TemporaryDirectory() as home:
            core = ChannelApp(home, provider_kind="echo")
            with core.store.tx() as db:
                parent = core.store.message(db, "assistant", "Вопрос из истории", "core")
                files = [core.store.file(db, "version.pdf", "application/pdf", b"%PDF-1.6 one"),
                         core.store.file(db, "version.pdf", "application/pdf", b"%PDF-1.6 two"),
                         core.store.file(db, "plot.png", "image/png", b"picture")]
                owner = core.store.message(db, "owner", "Сравни версии", "app", files=files, parent=parent["id"])
                db.execute("INSERT INTO jobs(id,state) VALUES (?,'queued')", (owner["id"],))
            with patch.object(core.assistant, "handle_full", return_value=Reply("Готово")) as assistant:
                core.process_one()
            content = assistant.call_args.args[0]
            self.assertEqual(content.attachment_question, "Сравни версии")
            self.assertIn("Вопрос из истории", content.reply_context)
            self.assertEqual([name for name, _ in content.incoming_pdfs], ["version.pdf"] * 2)
            self.assertEqual([p.read_bytes() for _, p in content.incoming_pdfs], [b"%PDF-1.6 one", b"%PDF-1.6 two"])
            self.assertEqual(assistant.call_args.kwargs["images"], [("image/png", b"picture")])
            if core.memory._db:
                core.memory._db.close()

    async def test_invalid_pdf_skips_model_and_finishes_job_with_visible_failure(self):
        with tempfile.TemporaryDirectory() as home:
            core = ChannelApp(home, provider_kind="echo")
            with core.store.tx() as db:
                item = core.store.file(db, "broken.pdf", "application/pdf", b"not a PDF")
                owner = core.store.message(db, "owner", "/stop", "app", files=[item])
                db.execute("INSERT INTO jobs(id,state) VALUES (?,'queued')", (owner["id"],))
            with patch.object(core.assistant, "handle_full") as assistant:
                core.process_one()
            assistant.assert_not_called()
            with core.store.tx() as db:
                _, answer = core.store.page(db, 100)["messages"]
                self.assertEqual(answer["reply_to"], owner["id"])
                self.assertIn("PDF", answer["text"])
                self.assertEqual(answer["status"], "failed")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            if core.memory._db:
                core.memory._db.close()

    async def test_unprompted_delivery_distinguishes_system_module_and_agent(self):
        from apogeus.modsystem.api import ModuleAPI

        with tempfile.TemporaryDirectory() as home:
            core = ChannelApp(home, provider_kind="echo")
            core.notifier.send = core.notify_owner
            module = ModuleAPI(core.registry.manifests["initiative"], core.registry)
            module.notify("Плановое уведомление", urgent=True)
            core.notify_owner("Сервис готов.")
            model_reply = core.assistant.finish_initiative("Предлагаю обсудить итоги.")
            with core.store.tx() as db:
                core.capture(db, model_reply, "core")
                rows = core.store.page(db, 100)["messages"]
            self.assertEqual([m["source"] for m in rows], [
                core.registry.module_source("initiative"), {"kind": "system"}, {"kind": "initiative"}
            ])
            self.assertEqual({m["origin"] for m in rows}, {"core"})
            history = [h for h in core.assistant.history() if h["role"] == "assistant"]
            self.assertEqual([h["source"] for h in history], [m["source"] for m in rows])
            if core.memory._db:
                core.memory._db.close()

    async def test_owner_channel(self):
        with tempfile.TemporaryDirectory() as home:
            token = "test-only" * 5
            core = ChannelApp(home, provider_kind="echo")
            headers = {"Authorization": "Bearer " + token}
            async with TestClient(TestServer(application(core, token))) as http:
                base = "/api/v1/"

                async def read(path):
                    response = await http.get(base + path, headers=headers)
                    self.assertEqual(response.status, 200)
                    return await response.json()

                async def write(path, data, key, method="POST", expected=200):
                    task = asyncio.create_task(
                        http.request(
                            method,
                            base + path,
                            json=data,
                            headers={**headers, "Idempotency-Key": key},
                        )
                    )
                    async with asyncio.timeout(4):
                        while not task.done():
                            core.pump()
                            await asyncio.sleep(0.01)
                    response = task.result()
                    self.assertEqual(response.status, expected, await response.text())
                    return await response.json()

                self.assertEqual((await http.get(base + "snapshot")).status, 401)
                from apogeus.gateway import Gateway, load_secrets
                from apogeus.config import Config

                route = "settings/messengers"
                bot_token = "12345:" + "fixture" * 4
                self.assertFalse((await read(route))["enabled"])
                self.assertEqual((await http.get(base + route)).status, 401)
                with patch.object(Gateway, "request", return_value=(200, b'{"result":{"username":"fixture_bot"}}')):
                    link = await write(route + "/telegram/begin", {"token": bot_token}, "begin")
                payload = {"token": bot_token, "code": link["code"]}
                import json
                update = {"update_id": 12, "message": {"chat": {"type": "group", "id": 13},
                          "from": {"id": 13}, "text": "/start " + link["code"]}}
                with patch.object(Gateway, "request", return_value=(200, json.dumps({"result":[update]}).encode())):
                    await write(route + "/telegram/connect", payload, "wrong-chat", expected=409)
                self.assertNotIn("TELEGRAM_TOKEN", load_secrets(core.cfg.secrets_dir))
                update["message"]["chat"]["type"] = "private"
                with patch.object(Gateway, "request", return_value=(200, json.dumps({"result":[update]}).encode())):
                    saved = await write(route + "/telegram/connect", payload, "paired")
                self.assertTrue(saved["pending_restart"])
                self.assertEqual(Config.load(home).get("telegram.owner_chat_id"), 13)
                self.assertEqual(load_secrets(core.cfg.secrets_dir)["TELEGRAM_TOKEN"], bot_token)
                self.assertFalse((await write(route + "/telegram/disable", {"confirmed": True}, "off"))["enabled"])

                bot = {"id": "42", "username": "fixture", "bot": True}
                dm = {"type": 1, "id": "11", "recipients": [{"id": "39"}]}
                with patch("bridge.messenger_settings.discord_request", return_value=bot):
                    code = (await write(route + "/discord/begin", {"token": "x"*30}, "d1"))["code"]
                proof = {"id": "12", "channel_id": "11", "content": code, "author": {"id": "39"}}
                payload = {"token": "x"*30, "code": code, "link": "https://discord.com/channels/@me/11/12"}
                with patch("bridge.messenger_settings.discord_request", side_effect=[bot, {"type": 0}]):
                    await write(route + "/discord/connect", payload, "guild", expected=422)
                with patch("bridge.messenger_settings.discord_request", side_effect=[bot, dm, proof]):
                    result = await write(route + "/discord/connect", payload, "d2")
                self.assertTrue(result["discord_enabled"])
                cfg = Config.load(home)
                self.assertEqual(cfg.get("discord.owner_id"), "39")
                from apogeus.channels.discord import Discord
                from types import SimpleNamespace
                context = SimpleNamespace(config=cfg, gateway=core.gateway)
                transport = Discord(context)
                batch = [dict(proof, id="15", content="ответ", author=bot, type=0),
                         dict(proof, id="14", content="чужое", author={"id":"99"}, type=0),
                         dict(proof, id="13", content="вопрос", type=0)]
                with patch("apogeus.channels.discord.request", return_value=batch):
                    incoming = transport.poll()
                    self.assertEqual(incoming, ["вопрос"])
                    self.assertEqual(incoming[0].message_id, "13")
                with patch.object(transport.gateway, "request", return_value=(204, b"")) as put:
                    transport.react(incoming[0].message_id, "👍", standalone=True)
                    self.assertEqual(put.call_args.args[1:], ("PUT",
                        "https://discord.com/api/v10/channels/11/messages/13/reactions/%F0%9F%91%8D/@me"))
                self.assertEqual(Discord(context).after, 15)
                with patch("apogeus.channels.discord.request") as send:
                    transport.send("я" * 2001)
                    self.assertEqual(send.call_count, 2)



                self.assertEqual((await read("notes"))["notes"], [])
                payload = {"title": "План", "text": "Первая строка\nВторая строка", "tags": "проект"}
                note = await write("notes", payload, "note-create", expected=201)
                self.assertEqual(await read(f"notes/{note['id']}"), note)
                link_payload = {"title": "Справочник", "url": "https://example.com/docs"}
                link = await write("artifacts/links", link_payload, "artifact-link", expected=201)
                self.assertEqual(await write("artifacts/links", link_payload, "artifact-link", expected=201), link)
                self.assertEqual((await read("artifacts?kind=link&q=docs"))["artifacts"], [link])
                self.assertEqual(await read("artifacts/" + link["id"]), link)
                await write("artifacts/links", dict(link_payload, url="javascript:alert(1)"),
                            "artifact-bad-link", expected=422)
                await write(f"notes/{note['id']}", dict(payload, revision=note["revision"],
                            artifact_ids=["missing"]), "artifact-missing", method="PATCH", expected=404)
                updated = await write(f"notes/{note['id']}", dict(payload, text="Новый текст",
                                      revision=note["revision"], artifact_ids=[link["id"]]),
                                      "note-edit", method="PATCH")
                self.assertEqual(updated["revision"], note["revision"] + 1)
                self.assertEqual((await read(f"notes/{note['id']}"))["artifact_ids"], [link["id"]])
                await write(f"notes/{note['id']}", dict(payload, revision=note["revision"]),
                            "note-conflict", method="PATCH", expected=409)
                session = await read("session")
                snap = await read("snapshot")
                form = FormData()
                form.add_field(
                    "file", b"hello", filename="note.txt", content_type="text/plain"
                )
                upload = await http.post(
                    base + "attachments",
                    data=form,
                    headers={**headers, "Idempotency-Key": "f"},
                )
                f = await upload.json()
                request = {"text": "hello", "attachment_ids": [f["id"]]}
                async with http.ws_connect(
                    base + "events?after=" + snap["cursor"], headers=headers
                ) as ws:
                    first = await write("messages", request, "m", expected=201)
                    core.pump()
                    live = await ws.receive_json(timeout=2)
                    self.assertTrue(live["live"])
                    self.assertEqual(live["data"]["id"], first["id"])
                    self.assertIn(
                        "echo:", (await ws.receive_json(timeout=2))["data"]["text"]
                    )
                async with http.ws_connect(base + "events?after=" + snap["cursor"], headers=headers) as ws:
                    replay = await ws.receive_json(timeout=2)
                    self.assertFalse(replay["live"])
                    self.assertEqual(replay["data"]["id"], first["id"])
                self.assertEqual(
                    await write("messages", request, "m", expected=201), first
                )
                await write("messages", {"text": "different"}, "m", expected=409)
                tg = Mock()
                core.messenger_id = "telegram"
                from apogeus.channels.messenger import ReplyText
                quoted = ReplyText("from Telegram")
                quoted.reply_preview = "Выбранный фрагмент"
                core.on_owner(tg, quoted)
                self.assertTrue(tg.send.called)
                rows = (await read("snapshot"))["messages"]
                self.assertEqual(
                    [m["origin"] for m in rows], ["app", "app", "telegram", "telegram"]
                )
                self.assertEqual([m["source"]["kind"] for m in rows if m["role"] == "assistant"],
                                 ["agent", "agent"])
                self.assertEqual(rows[2]["reply_preview"], "Выбранный фрагмент")
                self.assertNotIn("reply_preview", rows[3])
                self.assertIn("from Telegram", str(core.assistant.history()))
                core.guests.handle = Mock(
                    return_value=Mock(to_guest="private reply", to_owner=None)
                )
                core.on_guest(tg, {"chat_id": 27, "text": "private question"})
                tg.send_to.assert_called_with(27, "private reply")
                self.assertEqual((await read("snapshot"))["messages"], rows)
                core._deliver_report(None, Reply("initiative"))
                self.assertEqual(
                    (await read("snapshot"))["messages"][-1]["origin"], "core"
                )
                seen = []
                outcome = core.permissions.submit(
                    Action(
                        "integration.test",
                        Level.ASK,
                        "test",
                        lambda: seen.append(True) or "done",
                        risk=Risk.HIGH,
                    )
                )
                aid = str(outcome.pending_id)
                with core.store.tx() as db:
                    core.capture(
                        db,
                        Reply("test", buttons=core.assistant.confirm_buttons(int(aid))),
                        "core",
                    )
                await write(
                    "actions/" + aid + "/decision",
                    {"choice": "always"},
                    "bad",
                    expected=422,
                )
                await write("actions/" + aid + "/decision", {"choice": "once"}, "once")
                await write("actions/" + aid + "/decision", {"choice": "once"}, "once")
                core.on_callback(
                    tg, {"data": "perm:yes:" + aid, "id": "test", "message_id": 1}
                )
                self.assertEqual(seen, [True])
                project = (await write("workspace/projects", {"name": "Рабочий проект"}, "project", expected=201))["project"]
                updated = await write(f"notes/{note['id']}", {
                    "revision": updated["revision"], "project_ids": [project["id"]]
                }, "link-project", method="PATCH")
                project_notes = f"notes?project_id={project['id']}"
                self.assertEqual((await read(project_notes))["notes"], [updated])
                self.assertEqual((await read("notes"))["notes"], [updated])
                resume = f"workspace/projects/{project['id']}/resume"
                self.assertEqual((await read(resume))["linked_notes"], [updated])
                delete_path = f"notes/{note['id']}/delete"
                await write(delete_path, {"revision": note["revision"]}, "stale-delete", expected=409)
                pending = await write(delete_path, {"revision": updated["revision"]}, "delete", expected=202)
                self.assertEqual((await read("snapshot"))["messages"][-1]["source"],
                                 core.registry.module_source("notes"))
                self.assertEqual(await write(delete_path, {"revision": updated["revision"]}, "delete", expected=202), pending)
                self.assertEqual(await read(f"notes/{note['id']}"), updated)
                decision = await write(f"actions/{pending['action_id']}/decision", {"choice": "once"}, "confirm-delete")
                self.assertEqual(decision["state"], "approved")
                self.assertEqual((await read("snapshot"))["messages"][-1]["source"], {"kind": "system"})
                self.assertEqual((await read("notes"))["notes"], [])
                self.assertEqual((await read(resume))["linked_notes"], [])
                self.assertEqual(await read("artifacts/" + link["id"]), link)
                settings = await read("settings")
                new = await write(
                    "settings",
                    {
                        "revision": settings["revision"],
                        "assistant_name": "Luna",
                        "style": "brief",
                    },
                    "settings",
                    "PATCH",
                )
                self.assertEqual(new["apply_state"], "pending_restart")
                self.assertEqual(core.personality.style()["verbosity"], 0)
                answer = await write("messages", {"text": "Продолжим", "reply_to": first["id"]},
                                     "explicit-reply", expected=201)
                self.assertEqual(answer["reply_preview"], first["text"])
                original_count = len((await read("snapshot"))["messages"])
            restored = ChannelApp(home, provider_kind="echo")
            self.assertEqual(restored.store.ids["instance_id"], session["instance_id"])
            with restored.store.tx() as db:
                self.assertEqual(
                    restored.settings(db)["effective_assistant_name"], "Luna"
                )
                self.assertEqual(
                    len(restored.store.page(db, 999)["messages"]), original_count
                )
                self.assertTrue(
                    db.execute("SELECT 1 FROM requests WHERE k='m'").fetchone()
                )
            for app in (restored, core):
                if app.memory._db:
                    app.memory._db.close()

    async def test_proposals_api(self):
        with tempfile.TemporaryDirectory() as home:
            token = "test-only" * 5
            core = ChannelApp(home, provider_kind="echo")
            headers = {"Authorization": "Bearer " + token}
            try:
                async with TestClient(TestServer(application(core, token))) as http:
                    base = "/api/v1/"

                    async def write(path, data, key, method="POST", expected=200):
                        task = asyncio.create_task(
                            http.request(
                                method,
                                base + path,
                                json=data,
                                headers={**headers, "Idempotency-Key": key},
                            )
                        )
                        async with asyncio.timeout(4):
                            while not task.done():
                                core.pump()
                                await asyncio.sleep(0.01)
                        response = task.result()
                        self.assertEqual(response.status, expected, await response.text())
                        return await response.json()

                    res = await http.get(base + "proposals", headers=headers)
                    self.assertEqual(res.status, 200)
                    body = await res.json()
                    self.assertEqual(body["proposals"], [])
                    self.assertIn("meta", body)

                    created = await write(
                        "proposals",
                        {"title": "Новая фича", "text": "Сделать удобно"},
                        "p-create",
                        expected=201,
                    )
                    pid = created["item"]["id"]
                    self.assertEqual(created["item"]["status"], "new")
                    self.assertEqual(len(created["proposals"]), 1)

                    edited = await write(
                        f"proposals/{pid}",
                        {"title": "Обновлённая фича", "text": "Подробное описание"},
                        "p-edit",
                        method="PATCH",
                    )
                    self.assertEqual(edited["item"]["title"], "Обновлённая фича")
                    self.assertEqual(edited["item"]["text"], "Подробное описание")

                    dropped = await write(
                        f"proposals/{pid}/action",
                        {"action": "drop"},
                        "p-drop",
                    )
                    self.assertEqual(dropped["item"]["status"], "rejected")

                    reopened = await write(
                        f"proposals/{pid}/action",
                        {"action": "reopen"},
                        "p-reopen",
                    )
                    self.assertEqual(reopened["item"]["status"], "new")

                    core.improver.diff = lambda n: b"diff --git a/x.py b/x.py\n+ok\n" if n == pid else None
                    diff_res = await http.get(base + f"proposals/{pid}/diff", headers=headers)
                    self.assertEqual(diff_res.status, 200)
                    diff_body = await diff_res.json()
                    self.assertIn("+ok", diff_body["diff"])
                    self.assertFalse(diff_body["truncated"])
            finally:
                if core.memory._db:
                    core.memory._db.close()

    def test_schedule_wakes_main_loop_immediately(self):
        import threading
        import time

        with tempfile.TemporaryDirectory() as home:
            core = ChannelApp(home, provider_kind="echo")
            core.cfg.data.setdefault("telegram", {})["enabled"] = False
            core.cfg.data.setdefault("loop", {})["tick_s"] = 10
            core._health_thread = lambda: None
            started = threading.Event()
            orig_wait = core._loop_wake.wait

            def spy_wait(timeout=None):
                started.set()
                return orig_wait(timeout)

            core._loop_wake.wait = spy_wait
            t = threading.Thread(target=core.run, kwargs={"max_loops": 1}, daemon=True)
            t.start()
            try:
                self.assertTrue(started.wait(timeout=3))
                t0 = time.monotonic()
                fut = core.schedule(lambda: "fast")
                self.assertEqual(fut.result(timeout=1.5), "fast")
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.5)
                core.restarter.requested = True
                core.wake_loop()
                t.join(timeout=2)
                self.assertFalse(t.is_alive())
            finally:
                core.restarter.requested = True
                core.wake_loop()
                t.join(timeout=2)
                if core.memory._db:
                    core.memory._db.close()

    async def test_message_inline_buttons_endpoint(self):
        with tempfile.TemporaryDirectory() as home:
            token = "test-only" * 5
            core = ChannelApp(home, provider_kind="echo")
            headers = {"Authorization": "Bearer " + token}
            try:
                async with TestClient(TestServer(application(core, token))) as http:
                    base = "/api/v1/"

                    async def write(path, data, key, method="POST", expected=200):
                        task = asyncio.create_task(
                            http.request(
                                method,
                                base + path,
                                json=data,
                                headers={**headers, "Idempotency-Key": key},
                            )
                        )
                        async with asyncio.timeout(4):
                            while not task.done():
                                core.pump()
                                await asyncio.sleep(0.01)
                        response = task.result()
                        self.assertEqual(response.status, expected, await response.text())
                        return await response.json()

                    # Simulate an assistant reply with an @offer button (/status)
                    btns = core.assistant._cmd_buttons([("/status", "Проверить статус")])
                    with core.store.tx() as db:
                        core.capture(db, Reply("Могу проверить статус.", buttons=btns), "app")
                        msg = core.store.page(db, 10)["messages"][-1]
                    self.assertEqual(len(msg["buttons"]), 1)
                    btn = msg["buttons"][0][0]
                    self.assertEqual(btn["label"], "Проверить статус")
                    self.assertTrue(btn["data"].startswith("cmd:"))

                    res = await write(f"messages/{msg['id']}/button", {"data": btn["data"]}, "btn-1")
                    self.assertTrue(res["ok"])
                    self.assertTrue(res["cleared"])
                    self.assertEqual(res["message"]["buttons"], [])
                    self.assertEqual(res["message"]["clicked_button"], "Проверить статус")

                    # Second click with a new key returns 409 button_not_available
                    await write(f"messages/{msg['id']}/button", {"data": btn["data"]}, "btn-2", expected=409)

                    # Output of /status appeared in the timeline
                    snap = await (await http.get(base + "snapshot", headers=headers)).json()
                    self.assertTrue(any("APOGEUS" in m.get("text", "") for m in snap["messages"]))
            finally:
                if core.memory._db:
                    core.memory._db.close()

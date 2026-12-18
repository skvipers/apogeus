"""Owner API with LocuGard or local development authentication."""

import re
import asyncio
import base64
from datetime import date, datetime
import hashlib
import hmac
import json
from pathlib import PureWindowsPath
from urllib.parse import quote

from aiohttp import web
from apogeus.assistant import Reply
from apogeus.public_data import DataResult
from apogeus.modsystem import catalog
from apogeus.media.tts import VoiceFail, clean_for_speech
from apogeus.channels.guests import APP_ACCOUNT, MAX_GUEST_TEXT
from apogeus.selfdev.workspace import WorkspaceError

from .music_api import MusicSources, readable_music_folder
from . import card_actions, first_contact
from . import first_contact_preferences
from .personality_api import STYLE_FIELDS, checked_style, preview as personality_preview
from .releases import register_release_routes
from .store import Fault, get, require

LIMIT = 1024 * 1024
VOICE_LIMIT = 10 * 1024 * 1024
TYPES = ["image/jpeg", "image/png", "text/plain", "application/pdf"]
VOICE_EXTS = {".wav", ".ogg", ".oga", ".mp3", ".m4a", ".webm"}
MAX_SEQ = 2**63 - 1


def file_artifact(meta):
    return dict(meta, kind="image" if meta["mime_type"].startswith("image/") else "file")


def number(value):
    require(
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and len(value) <= 19
    )
    n = int(value)
    require(n <= MAX_SEQ)
    return n


def _request_language(req):
    preferred = req.headers.get("Accept-Language", "").split(",")[0].split(";")[0].strip().lower()
    return "en" if preferred.split("-")[0] == "en" else "ru"


def application(core, token=None, *, locugard=None, releases_dir=None, release_origin=None):
    if locugard is not None and token is not None:
        raise ValueError("Select one authentication mode")
    if locugard is None and (not token or len(token) < 32 or not token.isascii()):
        raise ValueError("Owner API token must contain at least 32 ASCII characters")
    store = core.store
    if releases_dir is None and hasattr(core, "cfg") and hasattr(core.cfg, "data_dir"):
        releases_dir = core.cfg.data_dir / "releases"

    @web.middleware
    async def guard(req, handler):
        if req.method in ("GET", "HEAD") and (
            req.path == "/releases" or req.path.startswith("/releases/")
        ):
            return await handler(req)
        try:
            if locugard is not None:
                req["identity"] = await locugard.verify(req, touch=req.path != "/api/v1/appearance")
                if req["identity"].get("role") == "guest":
                    return await guest_request(req)
            else:
                require(
                    hmac.compare_digest(req.headers.get("Authorization", "").encode(),
                                        ("Bearer " + token).encode()),
                    401, "unauthorized",
                )
                req["identity"] = {"account_id": "local-owner", "device_id": "integration"}
            return await handler(req)
        except Fault as e:
            return web.json_response(
                {"error": {"code": e.code, "message": e.code}}, status=e.status
            )
        except (UnicodeError, ValueError):
            return web.json_response(
                {"error": {"code": "invalid_value", "message": "invalid_value"}},
                status=422,
            )

    sockets = set()
    speech_lock = asyncio.Lock()
    warm_task = None
    music_sources = MusicSources(core)
    from .messenger_settings import MessengerSettings
    messenger_settings = MessengerSettings(core)

    async def guest_request(req):
        account = req["identity"]["account_id"]
        require(APP_ACCOUNT.fullmatch(account), 403, "guest_access_denied")
        route = (req.method, req.path)
        require(route in {("GET", "/api/v1/session"), ("GET", "/api/v1/guest/messages"),
                          ("POST", "/api/v1/guest/messages")}, 403, "owner_required")
        after = number(req.query.get("after", "0"))
        if req.method == "POST":
            key = req.headers.get("Idempotency-Key", "")
            require(0 < len(key) <= 128)
            body = await req.json()
            require(isinstance(body, dict) and set(body) == {"text"})
            text = body["text"]
            require(isinstance(text, str) and text.strip() and len(text) <= MAX_GUEST_TEXT)

        def dispatch():
            require(core.guests.is_guest(account), 403, "guest_access_denied")
            if req.path == "/api/v1/session":
                return dict(role="guest", account_id=account, device_id=req["identity"]["device_id"],
                            instance_id=store.ids["instance_id"])
            pause = getattr(getattr(core, "assistant", None), "pause", None)
            paused = False
            with store.tx() as db:
                if req.method == "GET":
                    rows = db.execute("SELECT seq,client_key,text,reply FROM guest_turns "
                                      "WHERE account=? AND seq>? AND reply IS NOT NULL ORDER BY seq LIMIT 50",
                                      (account, after))
                    return {"turns": [dict(seq=s, client_key=k, text=t, reply=r) for s, k, t, r in rows]}
                row = db.execute("SELECT seq,text,reply FROM guest_turns WHERE account=? AND client_key=?",
                                 (account, key)).fetchone()
                if row:
                    require(row[1] == text, 409, "key_conflict")
                    require(row[2] is not None, 409, "turn_interrupted")
                    return dict(seq=row[0], client_key=key, text=text, reply=row[2])
                if pause is not None and pause.paused:
                    paused = True
                else:
                    require(not core.guests.quota_exhausted(account), 429, "guest_daily_limit")
                    seq = db.execute("SELECT coalesce(max(seq),0)+1 FROM guest_turns WHERE account=?", (account,)).fetchone()[0]
                    db.execute("INSERT INTO guest_turns VALUES (?,?,?,?,NULL)", (account, seq, key, text))
            if paused:
                pause.skipped(f"сообщение гостя {account}")
                raise Fault(503, "assistant_paused")
            result = core.guests.handle(account, text)
            if result.to_owner:
                core.notify_owner(*result.to_owner)
            with store.tx() as db:
                db.execute("UPDATE guest_turns SET reply=? WHERE account=? AND seq=?", (result.to_guest, account, seq))
            return dict(seq=seq, client_key=key, text=text, reply=result.to_guest)

        data = await asyncio.wrap_future(core.schedule(dispatch))
        current = await locugard.verify(req, touch=False)
        require(current["account_id"] == account and current.get("role") == "guest"
                and core.guests.is_guest(account), 403, "guest_access_denied")
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def events(req):
        after = number(req.query.get("after"))
        with store.tx() as db:
            replay_through = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
        ws = web.WebSocketResponse(heartbeat=15)
        await ws.prepare(req)
        sockets.add(ws)
        closing_from_publisher = False

        async def publish():
            nonlocal after, closing_from_publisher
            recheck = asyncio.get_running_loop().time() + 2
            while not ws.closed:
                if locugard and asyncio.get_running_loop().time() >= recheck:
                    try:
                        await locugard.verify(req, touch=False)
                    except Fault:
                        closing_from_publisher = True
                        await ws.close(code=1008)
                        return
                    recheck = asyncio.get_running_loop().time() + 2
                with store.tx() as db:
                    last = db.execute(
                        "SELECT coalesce(max(seq),0) FROM events"
                    ).fetchone()[0]
                    rows = db.execute(
                        "SELECT seq,v FROM events WHERE seq>? ORDER BY seq LIMIT 128",
                        (after,),
                    ).fetchall()
                if after > last or (rows and rows[0][0] != after + 1):
                    await ws.send_json({"type": "resync_required"})
                    closing_from_publisher = True
                    await ws.close()
                    return
                for seq, value in rows:
                    await ws.send_json(dict(cursor=str(seq), live=seq > replay_through, **json.loads(value)))
                    after = seq
                if len(rows) < 128:
                    await asyncio.sleep(0.15)

        task = asyncio.create_task(publish())
        try:
            async for _ in ws:
                pass
        finally:
            sockets.discard(ws)
            if not closing_from_publisher:
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return ws

    async def catalog_view():
        sources = catalog.sources(core.cfg.home)
        async def read_source(source):
            try:
                return await asyncio.to_thread(catalog.entries, source)
            except Exception:
                return None
        lists = await asyncio.gather(*(read_source(source) for source in sources))
        return dict(sources=sources, entries=[row for rows in lists if rows for row in rows],
                    unavailable=[source for source, rows in zip(sources, lists) if rows is None])

    package_lock = asyncio.Lock()

    async def read(req):
        path = req.match_info["path"]
        if path == "permissions":
            saved = await asyncio.to_thread(core.permissions.saved)
            with store.tx() as db:
                history = [json.loads(v) for v, in db.execute(
                    "SELECT v FROM actions WHERE json_extract(v,'$.state')='approved' "
                    "ORDER BY rowid DESC LIMIT 50")]
                revoked = [json.loads(v) for v, in db.execute(
                    "SELECT v FROM meta WHERE k LIKE 'permission-revoked:%' ORDER BY rowid DESC LIMIT 50")]
            return web.json_response(dict(saved=saved, history=history, revoked=revoked),
                                     headers={"Cache-Control": "no-store"})
        if path == "modules/catalog":
            return web.json_response(await catalog_view())
        if re.fullmatch(r"messages/[0-9a-f-]{36}", path):
            with store.tx() as db:
                return web.json_response({"message": get(db, "messages", path.split("/")[1])},
                                         headers={"Cache-Control": "no-store"})
        if path == "settings/messengers":
            return web.json_response(messenger_settings.status(), headers={"Cache-Control": "no-store"})
        if path == "artifacts":
            kind = req.query.get("kind", "all")
            require(kind in ("all", "image", "file", "link"))
            offset = number(req.query.get("offset", "0"))
            query = req.query.get("q", "").strip().casefold()
            require(len(query) <= 200)

            def list_artifacts():
                with store.tx() as db:
                    files = [file_artifact(json.loads(meta))
                             for (meta,) in db.execute("SELECT v FROM files ORDER BY rowid DESC")] if kind != "link" else []
                    links = [dict(id=i, kind="link", name=t, url=u) for i, t, u in
                             db.execute("SELECT id,title,url FROM artifact_links ORDER BY rowid DESC")] if kind in ("all", "link") else []
                matches = [a for a in files + links if (kind == "all" or a["kind"] == kind)
                           and (query in a["name"].casefold() or query in a.get("url", "").casefold())]
                return {"artifacts": matches[offset:offset+50],
                        "next_offset": str(offset+50) if offset+50 < len(matches) else None}
            return web.json_response(await asyncio.to_thread(list_artifacts))
        if path.startswith("artifacts/"):
            artifact_id = path.removeprefix("artifacts/")
            with store.tx() as db:
                link = db.execute("SELECT title,url FROM artifact_links WHERE id=?", (artifact_id,)).fetchone()
                artifact = (dict(id=artifact_id, kind="link", name=link[0], url=link[1]) if link
                            else file_artifact(get(db, "files", artifact_id)))
            return web.json_response(artifact)
        if path == "notes":
            def list_notes():
                notes = core.registry.call_service("notes.list")
                require(notes is not None, 404, "notes_unavailable")
                if "project_id" in req.query:
                    notes = [n for n in notes if req.query["project_id"] in n.get("project_ids", ())]
                return {"notes": notes}
            return web.json_response(await asyncio.to_thread(list_notes))
        if path.startswith("notes/"):
            note_id = number(path[6:])
            def read_note():
                note = core.registry.call_service("notes.get", note_id)
                require(note is not None, 404, "not_found")
                return note
            return web.json_response(await asyncio.to_thread(read_note))
        if path == "music/devices":
            return web.json_response({"devices": await music_sources.devices(req)})
        if path == "music/source":
            return await music_sources.connect(req, sockets, locugard)
        if path.startswith("music/tracks/"):
            track_id = path.removeprefix("music/tracks/")
            require(re.fullmatch(r"[a-f0-9]{64}", track_id), 404, "track_not_found")
            remote = await music_sources.content(req, track_id)
            if remote is not None:
                return remote
            track = await asyncio.to_thread(core.registry.call_service, "music.track", track_id)
            require(track is not None, 404, "track_not_found")
            return web.FileResponse(track, headers={"Cache-Control": "private, no-store"})
        if path == "appearance":
            provider = core.registry.providers.get("appearance")
            return web.json_response(await asyncio.to_thread(provider) if provider else {})
        if path == "owner/first-contact":
            language = _request_language(req)
            return web.json_response(await asyncio.to_thread(first_contact.view, core, language),
                                     headers={"Cache-Control": "no-store", "Vary": "Accept-Language"})
        if path == "owner/personality":
            style = await asyncio.to_thread(core.personality.style)
            return web.json_response({key: style[key] for key in STYLE_FIELDS})
        if path == "guests":
            return web.json_response({"guests": await asyncio.wrap_future(core.schedule(core.guests.app_guests))})
        if path == "appearance/themes":
            provider = core.registry.providers.get("appearance_themes")
            require(provider is not None, 404, "appearance_unavailable")
            return web.json_response(await asyncio.to_thread(provider))
        if path == "calendar":
            start, end = (date.fromisoformat(req.query.get(key, "")) for key in ("from", "to"))
            require(0 <= (end - start).days < 42)
            registry = getattr(core, "registry", None)
            services = sorted(
                name for name in getattr(registry, "services", {})
                if name.startswith("calendar_view.")
            )
            require(services, 404, "calendar_unavailable")

            def calendar_view():
                calendars, entries = [], []
                for service in services:
                    source = registry.call_service(service, start, end)
                    require(source is not None, 503, "calendar_unavailable")
                    calendars.extend(source["calendars"])
                    entries.extend(source["events"])
                entries.sort(key=lambda event: (event["start"], event["calendar_id"], event["id"]))
                return dict(calendars=calendars, events=entries[:5000], truncated=len(entries) > 5000)

            return web.json_response(await asyncio.to_thread(calendar_view))
        if path == "events":
            return await events(req)
        if path == "proposals":
            return web.json_response(await asyncio.to_thread(core.proposals_view))
        if path.startswith("proposals/") and path.endswith("/diff"):
            pid = number(path[10:-5])
            return web.json_response(await asyncio.to_thread(core.proposal_diff, pid))
        if path == "models/machines":
            return web.json_response({"machines": await asyncio.to_thread(core.workspace.executor_catalog)})
        if path == "models":
            return web.json_response(await asyncio.to_thread(core.models_view))
        if path == "workspace":
            v_dev = str((req.get("identity") or {}).get("device_id") or "")
            v_host = str(req.headers.get("X-Client-Hostname") or req.query.get("hostname") or "")
            return web.json_response(
                await asyncio.to_thread(
                    core.workspace_view, viewer_device_id=v_dev, viewer_hostname=v_host
                )
            )
        if path.startswith("workspace/projects/") and path.endswith("/resume"):
            return web.json_response(
                await asyncio.to_thread(core.workspace_project_resume, path[19:-7])
            )
        if path.startswith("workspace/threads/") and "/" not in path[18:]:
            return web.json_response(
                await asyncio.to_thread(core.workspace_thread_view, path[18:])
            )
        with store.tx() as db:
            settings = json.loads(
                db.execute("SELECT v FROM meta WHERE k='settings'").fetchone()[0]
            )
            if path == "session":
                menu_items = (
                    core.assistant.menu()[0]
                    if hasattr(core, "assistant") and hasattr(core.assistant, "menu")
                    else ()
                )
                data = dict(
                    **store.ids,
                    role="owner",
                    account_id=req["identity"]["account_id"],
                    device_id=req["identity"]["device_id"],
                    assistant_name=settings["effective_assistant_name"],
                    max_upload_bytes=LIMIT,
                    accepted_mime_types=TYPES,
                    voice_enabled=bool(getattr(core, "voice_enabled", False)),
                    live_voice_enabled=bool(getattr(core, "voice_enabled", False) and getattr(core, "speaker", None)),
                    commands=[{"name": n, "description": d} for n, d in menu_items],
                )
            elif path == "devices":
                data = {
                    "devices": [
                        dict(
                            device_id=req["identity"]["device_id"],
                            label="Локальное подключение",
                            current=True,
                        )
                    ]
                }
            elif path == "owner/profile":
                data = core.memory.owner_profile()
            elif path == "owner/first-contact/identity":
                data = first_contact_preferences.identity(core)
            elif path == "owner/first-contact/routine":
                data = first_contact_preferences.routine(core)
            elif path == "settings":
                data = core.settings_view(db) if hasattr(core, "settings_view") else settings
            elif path == "snapshot":
                cursor = db.execute(
                    "SELECT coalesce(max(seq),0) FROM events"
                ).fetchone()[0]
                data = dict(
                    **store.page(db, MAX_SEQ),
                    cursor=str(cursor),
                    settings=settings,
                    actions=[
                        json.loads(v)
                        for v, in db.execute(
                            "SELECT v FROM actions WHERE json_extract(v,'$.state')='pending'"
                        )
                    ],
                )
            elif path == "messages":
                data = store.page(db, number(req.query.get("before", str(MAX_SEQ))))
            elif path.startswith("attachments/") and path.endswith("/content"):
                fid = path[12:-8]
                meta = get(db, "files", fid)
                body = db.execute(
                    "SELECT body FROM files WHERE id=?", (fid,)
                ).fetchone()[0]
                return web.Response(
                    body=body,
                    content_type=meta["mime_type"],
                    headers={
                        "Content-Disposition": "attachment; filename*=UTF-8''"
                        + quote(meta["name"], safe="")
                    },
                )
            else:
                raise Fault(404, "not_found")
        return web.json_response(data)

    async def write(req):
        path = req.match_info["path"]
        key = req.headers.get("Idempotency-Key")
        require(key and len(key) <= 256)
        body = b""
        if path in ("attachments", "artifacts/upload") and req.method == "POST":
            require(req.content_type == "multipart/form-data", 415, "unsupported_type")
            parts = await req.multipart()
            part = await parts.next()
            require(part and part.name == "file" and part.filename)
            name = part.filename
            require(
                name == PureWindowsPath(name).name
                and name not in (".", "..")
                and ":" not in name
            )
            mime = part.headers.get("Content-Type")
            if path == "artifacts/upload" and mime not in TYPES:
                mime = "application/octet-stream"
            require(mime in TYPES or (path == "artifacts/upload" and mime == "application/octet-stream"), 415, "unsupported_type")
            max_size = VOICE_LIMIT if path == "artifacts/upload" else LIMIT
            buf = bytearray()
            while chunk := await part.read_chunk():
                buf.extend(chunk)
                require(len(buf) <= max_size, 413, "too_large")
            require(await parts.next() is None)
            body = bytes(buf)
            p = dict(name=name, mime=mime)
        elif req.method == "DELETE":
            p = {}
        else:
            p = await req.json()
            require(isinstance(p, dict))
        if re.fullmatch(r"settings/messengers/(telegram|discord)/(begin|connect|disable)", path) and req.method == "POST":
            result = await messenger_settings.change(path.rsplit("/", 1)[-1], p, req["identity"]["device_id"], path.split("/")[2])
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        if path == "music/control" and req.method == "POST":
            return web.json_response(await music_sources.control(req, p, key))
        if path == "appearance/themes" and req.method == "PUT":
            provider = core.registry.providers.get("appearance_themes")
            require(provider is not None, 404, "appearance_unavailable")
            require(set(p) == {"name"} and isinstance(p["name"], str))
            result = await asyncio.to_thread(provider, p["name"])
            require(result is not None, 404, "theme_not_found")
            return web.json_response(result)
        signature = hashlib.sha256(
            json.dumps([req.method, path, p], sort_keys=True).encode() + body
        ).hexdigest()

        card_target = re.fullmatch(r"messages/([0-9a-f-]{36})/card-action", path)
        if req.method == "POST" and card_target:
            if "refresh" in p:
                result = await asyncio.wrap_future(core.schedule(
                    lambda: card_actions.refresh(core, card_target[1], p, key, signature)))
            else:
                result = await asyncio.to_thread(card_actions.move, core, card_target[1], p, key, signature)
            return web.json_response(result, headers={"Cache-Control": "no-store"})

        # Slow non-mutating probes and installers must not hold an SQLite transaction
        if req.method == "POST" and path == "owner/personality/preview":
            status, result = await asyncio.to_thread(personality_preview, core, p, key, signature)
            return web.json_response(result, status=status, headers={"Cache-Control": "no-store"})
        if req.method == "POST" and path == "appearance/themes/generate":
            wish = p.get("wish")
            require(set(p) == {"wish"} and isinstance(wish, str) and 1 <= len(wish.strip()) <= 500)
            require("appearance.save_preview" in core.registry.services, 404, "appearance_unavailable")
            def generate_theme():
                with store.tx() as db:
                    prior = db.execute("SELECT signature,status,v FROM requests WHERE k=?", (key,)).fetchone()
                    if prior:
                        require(prior[0] == signature, 409, "key_conflict")
                        require(prior[1] != 0, 409, "generation_in_progress")
                        return json.loads(prior[2])
                    db.execute("INSERT INTO requests VALUES (?,?,0,'{}')", (key, signature))
                try:
                    reply = core.assistant.complete_model(
                        "Design a readable app theme matching the owner's preference. Return only one JSON "
                        "object, no Markdown. Required: name (1-48 letters, digits, spaces or hyphens), "
                        "light and dark (objects with seed and optional background, card, text, accent; "
                        "all colors #RRGGBB). Optional: mode (system/light/dark), font (sans/serif/mono), "
                        "radius (0..32), density (-3..3). No other keys. Example: "
                        '{"name":"Лён","light":{"seed":"#436552"},"dark":{"seed":"#A2CEAD"}}',
                        wish.strip(), source="module.appearance", role="dialog")
                except Exception:
                    result = {"error": "theme_model_unavailable"}
                else:
                    result = core.registry.call_service("appearance.save_preview", reply.text,
                                                        default={"error": "theme_save_failed"})
                with store.tx() as db:
                    db.execute("UPDATE requests SET status=200,v=? WHERE k=?", (json.dumps(result), key))
                return result
            result = await asyncio.to_thread(generate_theme)
            error = result.get("error")
            require(not error, 422 if error == "invalid_theme" else 503, error)
            return web.json_response(result)
        if req.method == "POST" and path == "models/machine-action":
            try:
                result = await asyncio.to_thread(core.workspace.machine_model_action,
                    str(p.get("machine_id", "")), str(p.get("action", "")), str(p.get("target", "")), str(p.get("ticket", "")),
                    req.headers.get("Idempotency-Key", ""))
            except WorkspaceError as exc:
                raise Fault(422, str(exc)) from exc
            return web.json_response(result)
        if req.method == "POST" and path == "models/machine-connections":
            try:
                machines = await asyncio.to_thread(core.workspace.project_connection, str(p.get("machine_id", "")), p)
            except WorkspaceError as exc:
                raise Fault(422, str(exc)) from exc
            return web.json_response({"machines": machines})
        if req.method == "POST" and path == "models/discover" and p.get("machine_id", "main") != "main":
            try:
                machines = await asyncio.to_thread(core.workspace.executor_catalog, str(p["machine_id"]))
            except WorkspaceError as exc:
                raise Fault(422, str(exc)) from exc
            return web.json_response({"machines": machines})
        if req.method == "POST" and path == "models/discover":
            return web.json_response(
                await asyncio.to_thread(core.models_view, probe_ollama=True, probe_acp=True)
            )
        if (
            req.method == "POST"
            and path.startswith("models/connections/")
            and path.endswith("/test")
        ):
            return web.json_response(await asyncio.to_thread(core.model_connection_test, path[19:-5]))
        if (
            req.method == "POST"
            and path.startswith("models/catalog/")
            and path.endswith("/install")
        ):
            return web.json_response(await asyncio.to_thread(core.model_catalog_install, path[15:-8]))
        if (
            req.method == "POST"
            and path.startswith("models/catalog/")
            and path.endswith("/uninstall")
        ):
            return web.json_response(await asyncio.to_thread(core.model_catalog_uninstall, path[15:-10]))
        if (
            req.method == "POST"
            and path.startswith("models/catalog/")
            and path.endswith("/auth")
        ):
            return web.json_response(await asyncio.to_thread(core.model_catalog_auth, path[15:-5], p))
        if req.method == "POST" and path.startswith("workspace/threads/") and path.endswith("/inspect"):
            try:
                view = await asyncio.to_thread(core.workspace.inspect_project, path[18:-8],
                    str(p.get("op") or ""), str(p.get("relative") or ""), str(p.get("ticket") or ""))
            except (WorkspaceError, OSError, UnicodeError) as exc:
                raise Fault(422, str(exc)) from exc
            return web.json_response(view)
        if req.method == "POST" and path == "workspace/executor/exchange":
            require(isinstance(p.get("ready"), bool))
            require(isinstance(p.get("patch_contract", False), bool))
            result = p.get("result")
            require(result is None or isinstance(result, dict))
            try:
                reply = await asyncio.to_thread(core.workspace.executor_exchange,
                    str(req["identity"].get("device_id") or ""), str(p.get("machine") or ""),
                    p["ready"], result, p.get("catalog"), p.get("scanned", ""), p.get("protocol", 1),
                    patch_contract=p.get("patch_contract", False))
            except WorkspaceError as exc:
                raise Fault(403, str(exc)) from exc
            if result:
                await asyncio.to_thread(core._emit_workspace_updated)
            return web.json_response(reply)
        if req.method == "POST" and path == "workspace/machines/announce":
            v_dev = str((req.get("identity") or {}).get("device_id") or "")
            return web.json_response(
                await asyncio.to_thread(core.workspace_machine_announce, p, device_id=v_dev)
            )
        if (
            req.method == "POST"
            and path.startswith("workspace/machines/")
            and path.endswith("/check")
        ):
            return web.json_response(await asyncio.to_thread(core.workspace_machine_check, path[19:-6]))

        if path == "owner/first-contact/step" and req.method == "POST":
            state = await asyncio.to_thread(first_contact.advance, core, p, key, signature)
            return web.json_response(state, headers={"Cache-Control": "no-store"})

        prepared = None
        if req.method == "POST" and path == "modules/catalog/install":
            require(set(p) == {"source", "id", "sha256"} and all(isinstance(v, str) for v in p.values()))
            with store.tx() as db:
                prior = db.execute("SELECT signature,status,v FROM requests WHERE k=?", (key,)).fetchone()
            if prior:
                require(prior[0] == signature, 409, "key_conflict")
                return web.json_response(json.loads(prior[2]), status=prior[1])
            require(p["source"] in catalog.sources(core.cfg.home), 409, "source_removed")
            def prepare():
                try:
                    rows = catalog.entries(p["source"])
                except Exception:
                    raise Fault(502, "catalog_unavailable") from None
                row = next((r for r in rows if r["id"] == p["id"] and r["sha256"] == p["sha256"]), None)
                require(row is not None, 409, "catalog_changed")
                try:
                    root = core.registry.plugins_dir
                    expected = core._read_json(root / ".catalog" / row["id"] / "active.json")
                    manifest = catalog.package(root, row)
                except Exception:
                    raise Fault(422, "invalid_module_package") from None
                return row, manifest, expected
            async with package_lock:
                prepared = await asyncio.to_thread(prepare)

        toggle = req.method == "POST" and re.fullmatch(r"modules/([a-z][a-z0-9_]{1,31})/enabled", path)
        if prepared or toggle:
            def apply_module():
                with store.tx() as db:
                    prior = db.execute("SELECT signature,status,v FROM requests WHERE k=?", (key,)).fetchone()
                if prior:
                    require(prior[0] == signature, 409, "key_conflict")
                    return json.loads(prior[2])
                result = (core.install_catalog_module(*prepared) if prepared else
                          core.module_set_enabled(toggle[1], p.get("enabled")))
                commands = [dict(name=n, description=d) for n, d in core.assistant.menu()[0]]
                with store.tx() as db:
                    store.emit(db, "modules.updated", {"commands": commands})
                    db.execute("INSERT INTO requests VALUES (?,?,?,?)", (key, signature, 200, json.dumps(result)))
                return result
            return web.json_response(await asyncio.wrap_future(core.schedule(apply_module)))

        music_folder = None
        if req.method == "POST" and path == "modules/music/folders":
            require(set(p) == {"path"})
            with store.tx() as db:
                prior = db.execute("SELECT signature,status,v FROM requests WHERE k=?", (key,)).fetchone()
            if prior:
                require(prior[0] == signature, 409, "key_conflict")
                require(prior[1] != 0, 409, "decision_interrupted")
                return web.json_response(json.loads(prior[2]), status=prior[1])
            music_folder = await asyncio.to_thread(readable_music_folder, p["path"])

        def commit():
            with store.tx() as db:
                row = db.execute(
                    "SELECT signature,status,v FROM requests WHERE k=?", (key,)
                ).fetchone()
                if row:
                    require(signature == row[0], 409, "key_conflict")
                    require(row[1] != 0, 409, "decision_interrupted")
                    return row[1], json.loads(row[2])
                status = 200
                if req.method == "POST" and re.fullmatch(r"permissions/[a-f0-9]{64}/revoke", path):
                    require(not p)
                    entry = core.permissions.revoke(path.split("/")[1])
                    require(entry is not None, 404, "permission_not_found")
                    entry.update(state="revoked", decided_at=int(datetime.now().timestamp()))
                    db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("permission-revoked:"+key, json.dumps(entry)))
                    result = {"revoked": entry["id"]}
                elif req.method == "POST" and path in ("attachments", "artifacts/upload"):
                    status, result = 201, store.file(db, p["name"], p["mime"], body)
                    if path == "artifacts/upload":
                        result = file_artifact(result)
                elif req.method == "POST" and path == "artifacts/links":
                    status, result = 201, store.add_link(db, p.get("title"), p.get("url"))
                elif req.method == "POST" and path == "messages":
                    text, ids, parent = (
                        p.get("text", ""),
                        p.get("attachment_ids", []),
                        p.get("reply_to"),
                    )
                    require(
                        isinstance(text, str)
                        and isinstance(ids, list)
                        and all(isinstance(i, str) for i in ids)
                        and (text.strip() or ids)
                    )
                    preview = None
                    voice_turn = p.get("input_mode") == "voice"
                    if voice_turn:
                        require(not text.lstrip().startswith(("/", "\\")), 422, "voice_command")
                    if parent is not None:
                        require(isinstance(parent, str))
                        quoted = get(db, "messages", parent)
                        preview = quoted["text"] or ", ".join(f["name"] for f in quoted["attachments"])
                        preview = " ".join(preview.split())[:180]
                    result = store.message(
                        db,
                        "owner",
                        text,
                        "app",
                        files=[get(db, "files", i) for i in ids],
                        parent=parent,
                        reply_preview=preview,
                        input_mode="voice" if voice_turn else None,
                        ui_language=_request_language(req),
                        key=key,
                    )
                    db.execute(
                        "INSERT INTO jobs(id,state) VALUES (?,'queued')",
                        (result["id"],),
                    )
                    if hasattr(core, "wake_loop"):
                        core.wake_loop()
                    status = 201
                elif (
                    req.method == "PUT"
                    and path.startswith("messages/")
                    and path.endswith("/reaction")
                ):
                    require(
                        "emoji" in p
                        and (p["emoji"] is None or isinstance(p["emoji"], str))
                    )
                    result = get(db, "messages", path[9:-9])
                    result["reaction"] = p["emoji"]
                    store.update(db, result)
                    if p["emoji"] and hasattr(core, "assistant") and hasattr(core.assistant, "record_reaction"):
                        core.assistant.record_reaction(p["emoji"], (result.get("text") or "")[:120])
                elif req.method == "PATCH" and path == "owner/profile":
                    result = core.update_owner_profile(p)
                elif req.method == "PATCH" and path in ("owner/first-contact/identity", "owner/first-contact/routine"):
                    result = first_contact_preferences.apply(core, db, path.rsplit("/", 1)[1], p)
                elif req.method == "PATCH" and path == "owner/personality":
                    result = core.personality.set_knobs(checked_style(p))
                    core.settings(db)
                elif req.method == "PATCH" and path == "settings":
                    result = core.patch(db, p)
                elif req.method == "POST" and path == "memory":
                    result = core.memory_add(p.get("layer"), p.get("text"))
                elif req.method == "POST" and path == "memory/delete":
                    result = core.memory_delete(p.get("layer"), p.get("text"))
                elif req.method == "POST" and path == "cinema/watched":
                    result = core.cinema_mark_watched(p)
                elif req.method == "POST" and re.fullmatch(r"notes/[0-9]+/delete", path):
                    note_id = number(path.split("/")[1])
                    require(type(p.get("revision")) is int)
                    result = core.registry.call_service("notes.request_delete", note_id, p["revision"])
                    require(result is not None, 404, "notes_unavailable")
                    error = result.get("error")
                    require(not error, {"not_found": 404, "revision_conflict": 409}.get(error, 503), error)
                    buttons = core.assistant.confirm_buttons(int(result["action_id"]), "Удалить")
                    core.capture(db, Reply(result["text"], buttons=buttons,
                                           source=core.registry.module_source("notes")), "app")
                    status = 202
                elif (req.method == "POST" and path == "notes") or (
                    req.method == "PATCH" and path.startswith("notes/")
                ):
                    note_id = None if req.method == "POST" else number(path[6:])
                    if "artifact_ids" in p:
                        ids = p["artifact_ids"]
                        require(isinstance(ids, list) and len(ids) <= 50
                                and all(isinstance(i, str) and 0 < len(i) <= 64 for i in ids))
                        for artifact_id in dict.fromkeys(ids):
                            require(db.execute("SELECT 1 FROM files WHERE id=? UNION ALL "
                                               "SELECT 1 FROM artifact_links WHERE id=?",
                                               (artifact_id, artifact_id)).fetchone(), 404, "artifact_not_found")
                    result = core.registry.call_service("notes.save", note_id, p)
                    require(result is not None, 404, "notes_unavailable")
                    error = result.get("error")
                    require(not error, {"not_found": 404, "related_note_not_found": 404, "revision_conflict": 409,
                                        "project_not_found": 404, "decision_not_found": 404,
                                        "notes_limit": 409}.get(error, 422), error)
                    status = 201 if note_id is None else 200
                elif req.method == "POST" and path == "proposals":
                    status, result = 201, core.proposal_create(p)
                elif req.method == "PATCH" and path.startswith("proposals/") and "/" not in path[10:]:
                    result = core.proposal_update(number(path[10:]), p)
                elif (
                    req.method == "POST"
                    and path.startswith("proposals/")
                    and path.endswith("/action")
                ):
                    result = core.proposal_action(number(path[10:-7]), p)
                elif req.method == "PUT" and path == "modules/catalog/sources":
                    require(set(p) == {"sources", "previous"})
                    require(p["previous"] == catalog.sources(core.cfg.home), 409, "sources_changed")
                    selected = catalog.checked_sources(p["sources"])
                    catalog.write_atomic(core.cfg.home / "config/module-sources.json", selected)
                    result = {"sources": selected}
                elif req.method == "PUT" and path == "modules/cinema/tmdb-key":
                    require(set(p) == {"key"}, 422, "invalid_tmdb_key")
                    result = core.cinema_save_tmdb_key(p["key"])
                elif req.method == "PATCH" and path.startswith("modules/") and path.endswith("/config"):
                    result = core.module_save_onboarding(path[8:-7], p.get("fields"))
                elif music_folder is not None:
                    result = core.music_add_folder(music_folder)
                elif (
                    req.method == "POST"
                    and path.startswith("modules/")
                    and path.endswith("/config")
                ):
                    result = core.module_save_config(path[8:-7], p.get("config"))
                elif (
                    req.method == "POST"
                    and path.startswith("modules/")
                    and path.endswith("/fork")
                ):
                    result = core.module_fork(path[8:-5])
                elif req.method == "POST" and path == "models/connections":
                    status, result = 201, core.model_connection_upsert(p, db=db)
                elif (
                    req.method == "POST"
                    and path.startswith("models/connections/")
                    and path.endswith("/delete")
                ):
                    result = core.model_connection_delete(path[19:-7], db=db)
                elif (
                    req.method == "DELETE"
                    and path.startswith("models/connections/")
                    and "/" not in path[19:]
                ):
                    result = core.model_connection_delete(path[19:], db=db)
                elif req.method in ("PUT", "PATCH") and path == "models/roles":
                    result = core.model_roles_update(p, db=db)
                elif (
                    req.method == "PATCH"
                    and path.startswith("models/agents/")
                    and "/" not in path[14:]
                ):
                    result = core.model_agent_update(path[14:], p, db=db)
                elif req.method == "POST" and path == "workspace/projects":
                    status, result = 201, core.workspace_project_upsert(p, db=db)
                elif req.method == "POST" and path == "workspace/machines":
                    status, result = 201, core.workspace_machine_upsert(p, db=db)
                elif (
                    req.method == "POST"
                    and path.startswith("workspace/machines/")
                    and path.endswith("/delete")
                ):
                    result = core.workspace_machine_delete(path[19:-7], p, db=db)
                elif (
                    req.method == "DELETE"
                    and path.startswith("workspace/machines/")
                    and "/" not in path[19:]
                ):
                    result = core.workspace_machine_delete(path[19:], p, db=db)
                elif req.method == "POST" and path.startswith("workspace/threads/") and path.endswith("/control"):
                    try:
                        thread = core.workspace.thread_control(path[18:-8], p)
                    except WorkspaceError as exc:
                        raise Fault(422, str(exc)) from exc
                    result = dict(thread=thread, **core._emit_workspace_updated(db=db))
                elif req.method == "POST" and path == "workspace/threads/start":
                    status, result = 201, core.workspace_thread_create(p, db=db, creation_key=key)
                elif req.method == "POST" and path == "workspace/threads":
                    status, result = 201, core.workspace_thread_create(p, db=db)
                elif (
                    req.method == "POST"
                    and path.startswith("workspace/threads/")
                    and path.endswith("/open")
                ):
                    result = core.workspace_thread_open(path[18:-5], p, db=db)
                elif (
                    req.method == "POST"
                    and path.startswith("workspace/threads/")
                    and path.endswith("/message")
                ):
                    status, result = 201, core.workspace_thread_message(path[18:-8], p, db=db)
                elif (
                    req.method == "POST"
                    and path.startswith("workspace/threads/")
                    and path.endswith("/model")
                ):
                    result = core.workspace_thread_model(path[18:-6], p, db=db)
                elif (
                    req.method == "POST"
                    and path.startswith("workspace/threads/")
                    and path.endswith("/transfer")
                ):
                    status, result = 202, core.workspace_thread_transfer(path[18:-9], p, db=db)
                elif (
                    req.method == "POST"
                    and path.startswith("workspace/threads/")
                    and path.endswith("/run")
                ):
                    status, result = 202, core.workspace_thread_run(path[18:-4], p, db=db)
                elif (
                    req.method == "POST"
                    and path.startswith("messages/")
                    and path.endswith("/button")
                ):
                    require(isinstance(p.get("data"), str) and bool(p["data"].strip()))
                    result = get(db, "messages", path[9:-7])
                    status = 0
                elif (
                    req.method == "POST"
                    and path.startswith("actions/")
                    and path.endswith("/decision")
                ):
                    result = get(db, "actions", path[8:-9])
                    # Reserve the key before an external side effect; an interrupted
                    # decision must never be invoked again on recovery.
                    status = 0
                else:
                    raise Fault(404, "not_found")
                db.execute(
                    "INSERT INTO requests VALUES (?,?,?,?)",
                    (key, signature, status, json.dumps(result)),
                )
            if status == 0 and path.startswith("messages/") and path.endswith("/button"):
                try:
                    reply, toast, one_shot, clicked_label = core.button_callback(
                        result, p.get("data"), _request_language(req)
                    )
                except Fault:
                    with store.tx() as db:
                        db.execute("DELETE FROM requests WHERE k=?", (key,))
                    raise
                with store.tx() as db:
                    updated = get(db, "messages", result["id"])
                    if one_shot:
                        updated["buttons"] = []
                        updated["clicked_button"] = clicked_label
                        store.update(db, updated)
                    if (
                        reply.text
                        or reply.files
                        or getattr(reply, "cards", None)
                        or getattr(reply, "buttons", None)
                    ):
                        core.capture(db, reply, "app", parent=updated["id"])
                    resp = {
                        "ok": True,
                        "toast": toast,
                        "cleared": one_shot,
                        "message": updated,
                    }
                    db.execute(
                        "UPDATE requests SET status=200,v=? WHERE k=?",
                        (json.dumps(resp), key),
                    )
                return 200, resp
            if status == 0:
                try:
                    state, text = core.decision(result, p.get("choice"))
                except Fault:
                    with store.tx() as db:
                        db.execute("DELETE FROM requests WHERE k=?", (key,))
                    raise
                with store.tx() as db:
                    result = get(db, "actions", result["id"])
                    result["choice"] = p["choice"]
                    core.action(db, result, state)
                    if isinstance(text, DataResult):
                        core.capture(db, Reply(str(text), cards=text.rich_cards), "core", parent=result["message_id"])
                    elif text and state != "cancelled" and not isinstance(text, card_actions.RefreshReceipt):
                        store.message(
                            db, "assistant", text, "core", parent=result["message_id"],
                            buttons=core._serialize_buttons(getattr(text, "buttons", [])),
                            source={"kind": "system"},
                        )
                    db.execute(
                        "UPDATE requests SET status=200,v=? WHERE k=?",
                        (json.dumps(result), key),
                    )
                status = 200
            return status, result

        is_models_mutation = (
            path == "models/connections"
            or path == "models/roles"
            or path.startswith("models/agents/")
            or (path.startswith("models/connections/") and not path.endswith("/test"))
        )
        if (
            path in ("settings", "owner/profile", "owner/first-contact/identity", "owner/first-contact/routine",
                     "memory", "memory/delete", "cinema/watched", "proposals")
            or path.startswith("actions/")
            or path.startswith("permissions/")
            or (path.startswith("messages/") and path.endswith("/button"))
            or path.startswith("modules/")
            or path == "notes" or path.startswith("notes/")
            or path.startswith("proposals/")
            or path.startswith("workspace/")
            or is_models_mutation
        ):
            status, result = await asyncio.wrap_future(core.schedule(commit))
        else:
            status, result = await asyncio.to_thread(commit)
        return web.json_response(result, status=status)

    async def transcribe(req):
        require(req.content_type == "multipart/form-data", 415, "unsupported_type")
        parts = await req.multipart()
        part = await parts.next()
        require(part and part.name == "file", 422, "invalid_value")
        ext = PureWindowsPath(part.filename or "dictation.wav").suffix.lower() or ".wav"
        require(ext in VOICE_EXTS, 415, "unsupported_type")
        buf = bytearray()
        while chunk := await part.read_chunk():
            buf.extend(chunk)
            require(len(buf) <= VOICE_LIMIT, 413, "too_large")
        require(await parts.next() is None)
        text = await asyncio.to_thread(core.transcribe_audio, bytes(buf), ext)
        return web.json_response({"text": text})

    async def prepare_voice(req):
        nonlocal warm_task
        speaker = getattr(core, "speaker", None)
        require(speaker and core.voice_enabled, 503, "voice_unavailable")
        if speaker.engine == "cosyvoice" and not speaker.worker.alive() and (warm_task is None or warm_task.done()):
            warm_task = asyncio.create_task(asyncio.to_thread(speaker.warm))
        return web.json_response({"ready": True})

    async def voice_part(req):
        speaker = getattr(core, "speaker", None)
        require(speaker and core.voice_enabled, 503, "voice_unavailable")
        mid = req.match_info["mid"]
        offset = number(req.query.get("offset", "0"))
        with store.tx() as db:
            owner = get(db, "messages", mid)
            require(owner["role"] == "owner" and owner["origin"] == "app")
            row = db.execute(
                "SELECT v FROM messages WHERE seq>? AND json_extract(v,'$.reply_to')=? "
                "AND json_extract(v,'$.role')='assistant' ORDER BY seq LIMIT 1", (owner["seq"], mid)
            ).fetchone()
            running = db.execute("SELECT 1 FROM jobs WHERE id=?", (mid,)).fetchone()
        require(owner["status"] != "failed", 503, "reply_failed")
        if not row:
            return web.json_response({"state": "waiting" if running else "done"})
        reply = json.loads(row[0])
        require(reply["status"] != "failed", 503, "reply_failed")
        text = reply["text"]
        if offset and hashlib.sha256(text[:offset].encode()).hexdigest() != req.query.get("prefix"):
            return web.json_response({"state": "done"})  # final reply replaced its streamed prefix
        part = text[offset:]
        # Stop at code blocks. The canonical message remains available in the chat.
        part, fence, _ = part.partition("```")
        final = reply["status"] != "streaming" or bool(fence)
        boundary = re.search(r"[.!?…]+(?:[»”\"]+)?(?=\s)|\n", part[:241])
        if boundary:
            end = boundary.end()
        elif len(part) > 240:
            end = part.rfind(" ", 0, 241)
            end = end + 1 if end > 0 else 240
        elif final:
            end = len(part)
        else:
            return web.json_response({"state": "waiting"})
        if not end:
            return web.json_response({"state": "done"})
        chunk = part[:end]
        offset += end
        result = dict(state="part", text=chunk, offset=offset,
                      prefix=hashlib.sha256(text[:offset].encode()).hexdigest())
        if clean_for_speech(chunk):
            if req.headers.get("Accept") == "application/x-ndjson":
                return await stream_sentence(req, speaker, chunk, result)
            async with speech_lock:
                try:
                    audio = await asyncio.to_thread(speaker.speak, chunk, wav=True)
                except VoiceFail:
                    raise Fault(503, "speech_failed") from None
            result["audio"] = base64.b64encode(audio).decode("ascii")
        return web.json_response(result)

    async def stream_sentence(req, speaker, text, cursor):
        response = web.StreamResponse(headers={"Content-Type": "application/x-ndjson",
                                                "Cache-Control": "no-store"})
        await response.prepare(req)
        loop = asyncio.get_running_loop()
        packets = asyncio.Queue()
        disconnected = asyncio.Event()

        def emit(encoded):
            loop.call_soon_threadsafe(packets.put_nowait, {"state": "audio", "audio": encoded})

        async def produce():
            async with speech_lock:
                try:
                    if not disconnected.is_set() and req.transport and not req.transport.is_closing():
                        await asyncio.to_thread(speaker.stream_wav, text, emit)
                    packets.put_nowait(cursor)
                except Exception as exc:
                    core.log_error("owner_speech_stream", type(exc).__name__)
                    packets.put_nowait({"state": "error", "code": "speech_failed"})

        producer = asyncio.create_task(produce())
        try:
            while True:
                packet = await packets.get()
                await response.write(json.dumps(packet).encode() + b"\n")
                if packet["state"] != "audio":
                    break
        finally:
            disconnected.set()
            await asyncio.shield(producer)
        return response

    api = web.Application(middlewares=[guard], client_max_size=VOICE_LIMIT + 65536)

    async def shutdown(_):
        await asyncio.gather(*(ws.close(code=1001) for ws in tuple(sockets)))

    api.on_shutdown.append(shutdown)
    if releases_dir is not None:
        register_release_routes(api, releases_dir, origin=release_origin)
    api.router.add_post("/api/v1/voice/transcribe", transcribe)
    api.router.add_post("/api/v1/voice/prepare", prepare_voice)
    api.router.add_post("/api/v1/voice/reply/{mid}", voice_part)
    api.router.add_get("/api/v1/{path:.*}", read)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        api.router.add_route(method, "/api/v1/{path:.*}", write)
    return api

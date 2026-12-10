"""Owner-channel relay for music folders explicitly shared by connected devices."""
import asyncio
import hashlib
import json
from uuid import UUID

from aiohttp import WSMsgType, web

from .store import Fault, require


def readable_music_folder(value):
    """Проверить путь на сервере от имени пользователя, запускающего модуль."""
    import os
    from pathlib import Path

    require(isinstance(value, str) and 0 < len(value) <= 4096 and Path(value).is_absolute(),
            422, "music_invalid_folders")
    try:
        folder = Path(value).resolve(strict=True)
        with os.scandir(folder) as entries:
            next(entries, None)
    except (OSError, RuntimeError, ValueError):
        raise Fault(422, "music_folder_unreadable") from None
    return str(folder)


class MusicSources:
    RECHECK_INTERVAL = 2.0

    def __init__(self, core):
        self.core = core
        self.sources = {}

    async def _drop(self, mid, channel, *, code=1008):
        if self.sources.get(mid) is channel:
            self.sources.pop(mid)
            self.core.registry.call_service("music.sources", mid, [])
        waiting = channel["waiting"]
        if waiting is not None and not waiting.done():
            waiting.set_result(b"")
        for task in channel["commands"].values():
            if not task.done():
                task.set_result({"ok": False})
        ws = channel["ws"]
        if not channel["closing"] and not ws.closed:
            channel["closing"] = True
            await ws.close(code=code)

    async def connect(self, req, sockets, locugard=None):
        device = req["identity"]["device_id"]
        machines = await asyncio.to_thread(self.core.workspace.list_machines)
        machine = next((m for m in machines if m.get("device_id") == device), None)
        require(machine is not None, 403, "unknown_music_device")
        require("music.sources" in self.core.registry.services, 404, "music_unavailable")
        ws = web.WebSocketResponse(heartbeat=25, max_msg_size=2 * 1024**2)
        await ws.prepare(req)
        sockets.add(ws)
        mid = machine["id"]
        async def verify():
            if locugard:
                identity = await locugard.verify(req, touch=False)
                require(identity.get("role") != "guest" and identity["device_id"] == device
                        and identity["account_id"] == req["identity"]["account_id"], 403, "owner_required")
        channel = {"verify": verify, "ws": ws, "files": {}, "lock": asyncio.Lock(), "waiting": None,
                   "output": req.query.get("output") == "1", "device": device,
                   "name": machine.get("name") or mid, "commands": {}, "closing": False}
        watchdog = None
        closing_from_watchdog = False
        try:
            catalog = await ws.receive_json(timeout=15)
            require(isinstance(catalog, list) and len(catalog) <= 2000, 422, "invalid_music_catalog")
            items = []
            for entry in catalog:
                if not isinstance(entry, dict):
                    continue
                key, title, size = (entry.get(k) for k in ("key", "title", "size"))
                if not (isinstance(key, str) and 0 < len(key) <= 1024 and isinstance(title, str)
                        and 0 < len(title) <= 255 and type(size) is int and 0 < size <= 64 * 1024**2):
                    continue
                tid = hashlib.sha256(f"{mid}\0{device}\0{key}".encode()).hexdigest()
                channel["files"][tid] = (key, size)
                items.append(dict(id=tid, title=title, album=str(entry.get("album", ""))[:255],
                                  source=machine.get("name", mid)))
            try:
                await verify()
            except Fault:
                await ws.close(code=1008)
                return ws
            previous = self.sources.get(mid)
            self.sources[mid] = channel
            self.core.registry.call_service("music.sources", mid, items)
            if previous:
                await previous["ws"].close()
            await ws.send_json({"ready": True, "count": len(items)})
            if locugard:
                async def watch_auth():
                    nonlocal closing_from_watchdog
                    while not ws.closed:
                        await asyncio.sleep(self.RECHECK_INTERVAL)
                        if ws.closed:
                            return
                        try:
                            await verify()
                        except Fault:
                            closing_from_watchdog = True
                            await self._drop(mid, channel, code=1008)
                            return
                watchdog = asyncio.create_task(watch_auth())
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    reply = json.loads(msg.data)
                    task = channel["commands"].get(reply.get("receipt")) if isinstance(reply, dict) else None
                    if task is not None and not task.done():
                        task.set_result({"ok": reply.get("ok") is True})
                    continue
                waiting = channel["waiting"]
                if waiting is None or waiting.done():
                    break
                if msg.type == WSMsgType.BINARY:
                    waiting.set_result(msg.data)
                else:
                    waiting.set_result(b"")
                    break
        finally:
            if watchdog is not None:
                if not closing_from_watchdog:
                    watchdog.cancel()
                await asyncio.gather(watchdog, return_exceptions=True)
            await self._drop(mid, channel, code=1000)
            sockets.discard(ws)
        return ws

    async def devices(self, req):
        available = []
        for mid, ch in list(self.sources.items()):
            if not (ch["output"] and ch["device"] != req["identity"]["device_id"]):
                continue
            try:
                await ch["verify"]()
            except Fault as exc:
                if exc.status in (401, 403):
                    await self._drop(mid, ch, code=1008)
                continue
            available.append({"machine_id": mid, "name": ch["name"]})
        return available

    async def control(self, req, data, receipt):
        mid = str(data.get("machine_id", ""))
        ch = self.sources.get(mid)
        require(ch and ch["output"] and ch["device"] != req["identity"]["device_id"], 409, "player_unavailable")
        action = data.get("action")
        require(action in ("start", "pause", "resume", "next", "previous", "stop"), 422, "unknown_music_action")
        card = str(UUID(str(data.get("card"))))
        index, position = data.get("index", 0), data.get("position", 0)
        require(type(index) is int and 0 <= index < 50 and type(position) is int
                and 0 <= position <= 86400000, 422, "invalid_music_position")
        try:
            await ch["verify"]()
        except Fault as exc:
            if exc.status in (401, 403):
                await self._drop(mid, ch, code=1008)
                require(False, 409, "player_unavailable")
            raise
        require(len(ch["commands"]) < 8 and receipt not in ch["commands"], 409, "player_busy")
        future = asyncio.get_running_loop().create_future()
        ch["commands"][receipt] = future
        try:
            await ch["ws"].send_json(dict(action=action, card=card, index=index,
                                          position=position, receipt=receipt))
            result = await asyncio.wait_for(future, 120)
            require(result["ok"], 409, "playback_unavailable")
            return result
        except (TimeoutError, ConnectionError):
            require(False, 503, "music_device_offline")
        finally:
            ch["commands"].pop(receipt, None)

    async def content(self, req, tid):
        mid, channel = next(((m, c) for m, c in list(self.sources.items()) if tid in c["files"]), (None, None))
        if channel is None:
            return None
        key, size = channel["files"][tid]
        headers = {"Cache-Control": "private, no-store", "Content-Type": "application/octet-stream",
                   "Accept-Ranges": "bytes"}
        try:
            requested = req.http_range
            start, end, _ = requested.indices(size)
        except ValueError:
            raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"}) from None
        if start >= end:
            raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"})
        partial = "Range" in req.headers
        if partial:
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        headers["Content-Length"] = str(end - start)
        response = web.StreamResponse(status=206 if partial else 200, headers=headers)
        async with channel["lock"]:
            try:
                await channel["verify"]()
            except Fault as exc:
                if exc.status in (401, 403):
                    await self._drop(mid, channel, code=1008)
                    return None
                raise
            for offset in range(start, end, 256 * 1024):
                length = min(256 * 1024, end - offset)
                future = asyncio.get_running_loop().create_future()
                channel["waiting"] = future
                try:
                    await channel["ws"].send_json({"key": key, "offset": offset, "length": length})
                    chunk = await asyncio.wait_for(future, 15)
                    if len(chunk) != length:
                        raise ConnectionError("music source disconnected")
                except (ConnectionError, TimeoutError):
                    await channel["ws"].close()
                    if not response.prepared:
                        raise web.HTTPServiceUnavailable()
                    raise
                finally:
                    channel["waiting"] = None
                if not response.prepared:
                    await response.prepare(req)
                await response.write(chunk)
        await response.write_eof()
        return response

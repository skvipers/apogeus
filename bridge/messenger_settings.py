"""Подключение Telegram из настроек владельца."""
import asyncio
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing

import tomlkit

from apogeus.channels.telegram import API
from apogeus.channels.discord import request as discord_request
from apogeus.config import Config
from apogeus.gateway import Gateway, GatewayError, save_messenger_token
from apogeus.permissions import Action, Level
from .store import Fault, require


class MessengerSettings:
    def __init__(self, core):
        self.core = core
        self.lock = asyncio.Lock()
        self.pending = None

    def status(self):
        cfg = Config.load(self.core.cfg.home)
        enabled = bool(cfg.get("telegram.enabled"))
        active = self.core.messenger_id
        return dict(discord_enabled=bool(cfg.get("discord.enabled")),
                    discord_has_token=Gateway.messenger_setup(cfg).has_secret("DISCORD_TOKEN"),
                    enabled=enabled, active=active, pending_restart=enabled != (active == "telegram"),
                    has_token=Gateway.messenger_setup(cfg).has_secret("TELEGRAM_TOKEN"))

    def probe(self, token, method):
        cfg = self.core.cfg
        if token:
            require(isinstance(token, str) and re.fullmatch(r"[0-9]{1,20}:[A-Za-z0-9_-]{20,128}", token),
                    422, "invalid_bot_token")
        gateway = Gateway.messenger_setup(cfg, token)
        require(gateway.has_secret("TELEGRAM_TOKEN"), 422, "invalid_bot_token")
        try:
            status, body = gateway.request("channel.telegram", "POST", API + method,
                                          json_body={}, timeout=10)
        except GatewayError:
            raise Fault(503, "telegram_unavailable") from None
        require(status not in (401, 404), 422, "invalid_bot_token")
        require(status == 200, 503, "telegram_unavailable")
        return json.loads(body)["result"], gateway

    def save(self, enabled, chat=None, token=None, update=None, *, channel="telegram", fields=None):
        cfg = Config.load(self.core.cfg.home)
        if enabled:
            require(not any(cfg.get(f"{name}.enabled") for name in self.core.messengers
                            if name != channel), 409, "another_messenger_enabled")
        path = cfg.home / "config/apogeus.toml"
        doc = tomlkit.parse(path.read_text(encoding="utf-8")) if path.exists() else tomlkit.document()
        if channel not in doc:
            doc[channel] = tomlkit.table()
        doc[channel]["enabled"] = enabled
        if chat is not None:
            doc[channel]["owner_chat_id"] = chat

        if fields:
            doc[channel].update(fields)

        def apply():
            if token:
                save_messenger_token(cfg.secrets_dir, token, channel)
            if update is not None:
                offset = cfg.data_dir / "state/telegram_offset.txt"
                offset.parent.mkdir(parents=True, exist_ok=True)
                tmp = offset.with_suffix(".pair.tmp")
                tmp.write_text(str(update + 1), encoding="ascii")
                tmp.replace(offset)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".pair.tmp")
            tmp.write_text(tomlkit.dumps(doc), encoding="utf-8")
            tmp.replace(path)
            return "Настройки сохранены"

        # Explicit Connect / Disable click in authorized settings.
        action = Action(f"{channel}.configure", Level.ASK, f"изменить подключение {channel}", apply, external=True)
        result = self.core.permissions.submit(action)
        if result.pending_id is not None:
            result = self.core.permissions.confirm(result.pending_id)
        require(result.status in ("done", "reported"), 409, "messenger_save_failed")
        return self.status()

    async def change(self, op, payload, device, channel="telegram"):
        async with self.lock:
            state = self.status()
            if op == "disable":
                require(payload == {"confirmed": True})
                self.pending = None
                return await asyncio.wrap_future(self.core.schedule(lambda: self.save(False, channel=channel)))
            require(op in ("begin", "connect"), 404, "not_found")
            require(not state["enabled"] and not state["discord_enabled"] and not state["active"], 409, "channel_already_enabled")
            token = payload.get("token", "")
            require(isinstance(token, str))
            if channel == "discord":
                return await self.discord(op, payload, device, token)
            if op == "begin":
                bot, gateway = await asyncio.to_thread(self.probe, token, "getMe")
                username = bot.get("username", "")
                require(re.fullmatch(r"[A-Za-z0-9_]+", username), 422, "invalid_bot_token")
                code = secrets.token_urlsafe(24)
                self.pending = ((device, "telegram"), code, gateway.account_fingerprint("TELEGRAM_TOKEN", 0), time.monotonic() + 600)
                return dict(code=code, bot=username)
            require(self.pending and self.pending[0] == (device, "telegram") and self.pending[1] == payload.get("code")
                    and time.monotonic() < self.pending[3], 409, "pairing_expired")
            _, code, account, _ = self.pending
            updates, gateway = await asyncio.to_thread(self.probe, token, "getUpdates")
            require(gateway.account_fingerprint("TELEGRAM_TOKEN", 0) == account, 409, "pairing_expired")
            for update in updates:
                msg = update.get("message") or {}
                chat = msg.get("chat") or {}
                if (msg.get("text") == "/start " + code and chat.get("type") == "private"
                        and chat.get("id") == (msg.get("from") or {}).get("id")):
                    cid = chat["id"]
                    spool = self.core.cfg.data_dir / "state/telegram_delivery.sqlite3"
                    if spool.exists():
                        with closing(sqlite3.connect(spool)) as db:
                            row = db.execute("SELECT account FROM cursor WHERE singleton=1").fetchone()
                        require(row and row[0] == gateway.account_fingerprint("TELEGRAM_TOKEN", cid),
                                409, "delivery_account_mismatch")
                    result = await asyncio.wrap_future(self.core.schedule(
                        lambda: self.save(True, cid, token, update["update_id"])))
                    self.pending = None
                    return result
            raise Fault(409, "waiting_for_start")

    async def discord(self, op, payload, device, token):
        require(not token or re.fullmatch(r"[A-Za-z0-9._-]{20,256}", token), 422, "invalid_bot_token")
        gateway = Gateway.messenger_setup(self.core.cfg, token, "discord")
        require(gateway.has_secret("DISCORD_TOKEN"), 422, "invalid_bot_token")
        try:
            bot = await asyncio.to_thread(discord_request, gateway, "GET", "/users/@me")
            require(bot.get("bot") is True, 422, "invalid_bot_token")
            if op == "begin":
                code = secrets.token_urlsafe(24)
                self.pending = ((device, "discord"), code, bot["id"], time.monotonic() + 600)
                return dict(code=code, bot=bot["username"], bot_id=bot["id"])
            require(self.pending and self.pending[:3] == ((device, "discord"), payload.get("code"), bot["id"])
                    and time.monotonic() < self.pending[3], 409, "pairing_expired")
            link = payload.get("link")
            match = isinstance(link, str) and re.fullmatch(
                r"https://(?:canary\.|ptb\.)?discord\.com/channels/@me/([1-9][0-9]{0,19})/([1-9][0-9]{0,19})", link)
            require(match, 422, "invalid_dm_link")
            cid, mid = match.groups()
            channel = await asyncio.to_thread(discord_request, gateway, "GET", "/channels/" + cid)
            require(channel.get("type") == 1, 422, "invalid_dm_link")
            msg = await asyncio.to_thread(discord_request, gateway, "GET", f"/channels/{cid}/messages/{mid}")
        except GatewayError as error:
            if str(error) == "Discord HTTP 401":
                raise Fault(422, "invalid_bot_token") from None
            if str(error) in ("Discord HTTP 403", "Discord HTTP 404"):
                raise Fault(422, "invalid_dm_link") from None
            raise Fault(503, "discord_unavailable") from None
        author = msg.get("author", {})
        require(msg.get("content") == self.pending[1] and not author.get("bot") and not msg.get("webhook_id")
                and msg.get("channel_id") == cid and msg.get("id") == mid
                and any(r.get("id") == author.get("id") for r in channel.get("recipients", [])),
                422, "invalid_dm_link")
        result = await asyncio.wrap_future(self.core.schedule(lambda: self.save(
            True, token=token, channel="discord", fields={"channel_id": cid, "owner_id": author["id"], "after": mid})))
        self.pending = None
        return result

"""Личный текстовый канал владельца в Discord."""
import json
import re
import time
from urllib.parse import quote

from .messenger import Messenger, ReplyText, TextActions
from ..gateway import GatewayError


def request(gateway, method, path, body=None):
    status, raw = gateway.request("channel.discord", method, "https://discord.com/api/v10" + path,
                                  headers={"Authorization": "Bot {secret:DISCORD_TOKEN}"},
                                  json_body=body, timeout=10)
    if status == 204 and method == "PUT":
        return None
    if status != 200:
        raise GatewayError(f"Discord HTTP {status}")
    return json.loads(raw)


class Discord(Messenger):
    def __init__(self, context):
        cfg = context.config
        self.gateway = context.gateway
        self.owner = str(cfg.get("discord.owner_id"))
        channel = str(cfg.get("discord.channel_id"))
        start = str(cfg.get("discord.after"))
        if not all(re.fullmatch(r"[1-9][0-9]{0,19}", x) for x in (self.owner, channel, start)):
            raise ValueError("Сначала привяжите личный чат Discord")
        self.messages = f"/channels/{channel}/messages"
        self.cursor = cfg.data_dir / "state" / f"discord-{channel}.offset"
        self.after = max(int(start), int(self.cursor.read_text("ascii")) if self.cursor.exists() else 0)
        self.text_actions = TextActions(self.cursor.with_name(f"discord-{channel}-{self.owner}.actions.json"))
        self.next_poll = 0.0

    def poll(self):
        time.sleep(max(0, self.next_poll - time.monotonic()))
        self.next_poll = time.monotonic() + 3
        rows = request(self.gateway, "GET", f"{self.messages}?after={self.after}&limit=100")
        rows = sorted((m for m in rows if int(m["id"]) > self.after), key=lambda m: int(m["id"]))
        texts = []
        for m in rows:
            if (m.get("author", {}).get("id") == self.owner and not m["author"].get("bot")
                    and not m.get("webhook_id") and m.get("type") in (0, 19) and m.get("content")):
                text = ReplyText(m["content"])
                text.message_id = m["id"]
                texts.append(text)
        if rows:
            self.cursor.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cursor.with_suffix(".tmp")
            tmp.write_text(rows[-1]["id"], encoding="ascii")
            tmp.replace(self.cursor)
            self.after = int(rows[-1]["id"])
        return texts

    def react(self, message_id, emoji, *, standalone):
        request(self.gateway, "PUT", f"{self.messages}/{message_id}/reactions/{quote(emoji, safe='')}/@me")

    def send(self, text, buttons=None):
        text = self.text_actions.render(text, buttons)
        while text:
            end = min(len(text), 2000)
            if end < len(text):
                end = text.rfind("\n", 0, end) + 1 or end
            if text[:end].strip():
                request(self.gateway, "POST", self.messages,
                        {"content": text[:end], "allowed_mentions": {"parse": []}})
            text = text[end:]

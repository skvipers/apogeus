"""Telegram-канал. Токен — секрет TELEGRAM_TOKEN; в коде и логах только плейсхолдер.

Принимаются только сообщения из чата владельца: проверка по chat.id из метаданных апдейта,
а не по тексту. Остальные молча игнорируются (и пишутся в журнал как чужие).
"""
from __future__ import annotations

import html
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from apogeus.channels.messenger import (
    REPLY_QUOTE_MAX, Messenger, ReplyText, _clip, format_reply_context, reply_short, sent_snippet,
)
from apogeus.channels.delivery import DeliveryStore, Operation
from apogeus.runtime.jsonstore import JsonStore
from apogeus.runtime.notifier import BulletinText
from apogeus.gateway import Gateway, GatewayError
from apogeus.media.sentfiles import MAX_ONE, TEXT_EXT
from apogeus.channels.tgformat import to_html

API = "https://api.telegram.org/bot{secret:TELEGRAM_TOKEN}/"
FILE_API = "https://api.telegram.org/file/bot{secret:TELEGRAM_TOKEN}/"
MAX_RECEIVE = 1024 * 1024  # Incoming text file limit: up to 1 MB
MAX_MEDIA = 5 * 1024 * 1024  # Contact attachment image (sticker, photo) forwarded to the owner
MAX_IMAGE = 5 * 1024 * 1024  # Owner image passed to the model (API image limit is 5 MB)
IMAGE_MIMES = ("image/jpeg", "image/png", "image/webp", "image/gif")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif")


class ImageText(str):
    """Текст сообщения владельца + .images [(mime, bytes)]: основной цикл передаёт их модели."""
    images: list = []


class VoiceText(str):
    """Расшифровка голосового владельца: обычный текст для ассистента + .transcript для строки «Расшифровка»."""
    transcript: str = ""
    images: list = []  # Video note frame: [(mime, bytes)]
    timing = None  # voice.Timing: per-stage timings (download, transcription), extended later by App
    voice_reply: bool = False  # Genuine voice message from the owner (not forwarded, not audio file): eligible for voice reply


def _origin_name(origin: dict) -> str:
    """Чьё пересланное (forward_origin из метаданных Telegram): имя пользователя/чата/канала."""
    kind = origin.get("type")
    if kind == "user":
        u = origin.get("sender_user") or {}
        return " ".join(filter(None, [u.get("first_name"), u.get("last_name")])) or u.get("username", "")
    if kind == "hidden_user":
        return origin.get("sender_user_name", "")
    if kind in ("chat", "channel"):
        chat = origin.get("sender_chat") or origin.get("chat") or {}
        return chat.get("title") or chat.get("username") or ""
    return ""


def _forward_origin(msg):
    if msg.get("forward_origin"):
        return msg["forward_origin"]
    if msg.get("forward_from_chat"):
        return {"type": "channel", "chat": msg["forward_from_chat"], "message_id": msg.get("forward_from_message_id")}
    if msg.get("forward_from"):
        return {"type": "user", "sender_user": msg["forward_from"]}
    if msg.get("forward_sender_name"):
        return {"type": "hidden_user", "sender_user_name": msg["forward_sender_name"]}
    return {"type": "unknown"} if msg.get("forward_date") else {}


def _post_url(chat, mid, *, channel_origin=False):
    username = chat.get("username")
    if (chat.get("type", "channel" if channel_origin else "") not in ("channel", "supergroup")
            or not isinstance(username, str)
            or not re.fullmatch(r"[a-zA-Z0-9_]{1,32}", username) or type(mid) is not int or mid <= 0):
        return ""
    return f"https://t.me/{username}/{mid}"


# Each pair is a visible field and its Bot API type. Destination URLs, callbacks and media IDs are omitted.
_TEXT = (("text", "text"),)
_INLINE_FIELDS = {
    **dict.fromkeys(("bold italic underline strikethrough spoiler date_time text_mention subscript superscript "
                     "marked code url email_address phone_number bank_card_number ton_address mention hashtag "
                     "cashtag bot_command anchor_link reference reference_link").split(), _TEXT),
    "mathematical_expression": (("expression", "text"),), "custom_emoji": (("alternative_text", "text"),),
    "button": (("button", "button"),), "anchor": (),
}
_BLOCK_FIELDS = {
    **dict.fromkeys("paragraph heading pre footer thinking".split(), _TEXT),
    **dict.fromkeys("animation audio document photo video voice_note map".split(), (("caption", "caption"),)),
    **dict.fromkeys(("blockquote", "expandable_blockquote"), (("blocks", "block"), ("credit", "text"))),
    **dict.fromkeys(("collage", "slideshow"), (("blocks", "block"), ("caption", "caption"))),
    "pullquote": _TEXT + (("credit", "text"),), "mathematical_expression": (("expression", "text"),),
    "table": (("cells", "cell"), ("caption", "text")), "list": (("items", "list_item"),),
    "details": (("summary", "text"), ("blocks", "block")), "buttons": (("buttons", "button"),),
    "anchor": (), "divider": (),
}
_RECORD_FIELDS = {"caption": _TEXT + (("credit", "text"),), "list_item": (("label", "text"), ("blocks", "block")),
                  "cell": _TEXT, "button": _TEXT}
_PARTIAL = "\n[Показан неполный текст Telegram.]"


def _rich_visible(value, shape):
    """RichText/RichBlock from the Bot API. Only the displayed fields of known nodes are visited."""
    parts = []
    length = nodes = 0
    partial = stopped = False

    def put(s):
        nonlocal length, partial, stopped
        room = REPLY_QUOTE_MAX - length
        parts.append(s[:room])
        length += min(room, len(s))
        if len(s) > room:
            partial = stopped = True

    def walk(obj, role, depth):
        nonlocal nodes, partial, stopped
        if stopped:
            return
        nodes += 1
        if nodes > 2048:
            partial = stopped = True
            return
        if depth > 24:
            partial = True
            return
        if isinstance(obj, list):
            for index, child in enumerate(obj):
                if stopped:
                    break
                if index and role != "text":
                    put("\n")
                walk(child, "text" if role == "quote_lines" else role, depth + 1)
            return
        if isinstance(obj, str) and role == "text":
            put(obj)
            return
        if not isinstance(obj, dict):
            partial = True
            return
        if role in _RECORD_FIELDS:
            fields = _RECORD_FIELDS[role]
        else:
            kind = obj.get("type")
            schema = _BLOCK_FIELDS if role == "block" else _INLINE_FIELDS
            fields = schema.get(kind) if isinstance(kind, str) else None
        if fields is None:
            partial = True
            return
        start = length
        for field, mode in fields:
            if field in obj and obj[field] is not None:
                if length > start:
                    put("\n")
                walk(obj[field], mode, depth + 1)

    walk(value, shape, 0)
    text = "".join(parts).strip()
    if partial and text:
        text = text[:REPLY_QUOTE_MAX - len(_PARTIAL)].rstrip() + _PARTIAL
    return text, partial


def _message_body(src):
    for field in ("text", "caption"):
        if src.get(field):
            value = src[field]
            if len(value) > REPLY_QUOTE_MAX:
                return value[:REPLY_QUOTE_MAX - len(_PARTIAL)] + _PARTIAL, field, True
            return value, field, False
    if isinstance(src.get("rich_message"), dict):
        text, partial = _rich_visible(src["rich_message"].get("blocks", []), "block")
        return text, "text" if text else "none", partial
    return "", "none", False


def _material(src, origin, owner_id, *, quote="", external=None):
    """Источник сообщения, ссылка и текст принадлежат одной переписке. Вложения здесь только описываются."""
    sender = src.get("from") or {}
    chat = src.get("chat") or {}
    if origin:
        author = _origin_name(origin)
    elif src.get("sender_chat") or chat.get("type") == "channel":
        author = _origin_name({"type": "chat", "sender_chat": src.get("sender_chat") or chat})
    elif sender.get("is_bot"):
        author = "ты (помощник), твоё сообщение"
    elif sender.get("id") == owner_id:
        author = "сам владелец, его прошлое сообщение"
    else:
        author = _origin_name({"type": "user", "sender_user": sender})
    public = (_post_url(origin.get("chat") or {}, origin.get("message_id"), channel_origin=True)
              if origin.get("type") == "channel" else "")
    if not public and external:
        public = _post_url(external.get("chat") or {}, external.get("message_id"))
    if not public and not origin:
        public = _post_url(chat, src.get("message_id"))
    media = {**(external or {}), **src}
    kind = next((k for k in MEDIA_KINDS if media.get(k)), "")
    attachment = MEDIA_KINDS.get(kind, "")
    if kind and isinstance(media[kind], dict) and media[kind].get("file_name"):
        attachment += f" «{_clip(media[kind]['file_name'], 80)}»"
    body, kind, partial = _message_body(src)
    return {"author": author or "Автор неизвестен", "text": body or quote, "url": public, "text_partial": partial,
            "quote": quote[:REPLY_QUOTE_MAX], "attachment": attachment,
            "text_kind": kind if body else ("quote" if quote else "none")}


def _reply(msg, owner_id):
    src = msg.get("reply_to_message") or {}
    external = msg.get("external_reply") or {}
    quoted = msg.get("quote") or {}
    quote, _, partial = _message_body(quoted)
    if not quote and quoted.get("rich_texts"):
        quote, partial = _rich_visible(quoted["rich_texts"], "quote_lines")
    if not (src or external or msg.get("quote")):
        return None, ""
    origin = _forward_origin(src) or external.get("origin") or {}
    material = _material(src, origin, owner_id, quote=quote, external=external)
    if partial and material["text_kind"] in ("quote", "none"):
        material["text_partial"] = True
    author = material["author"]
    if _forward_origin(src):
        author = f"пересланное сообщение (от: {author})"
    when = origin.get("date") or src.get("date")
    stamp = time.strftime("%d.%m %H:%M", time.localtime(when)) if isinstance(when, int) and when > 0 else ""
    content = material["text"] if material["text_kind"] in ("text", "caption") else ""
    ctx = format_reply_context(author, content, caption=material["text_kind"] == "caption", when=stamp,
                               attachment=material["attachment"], quote=material["quote"], url=material["url"],
                               external=not src)
    return material, ctx


def reply_context(msg: dict, owner_id: int) -> str:
    """Описание выбранного сообщения для модели. Само сообщение владельца сюда не подставляется."""
    return _reply(msg, owner_id)[1]


MAX_VOICE = 10 * 1024 * 1024  # Voice message for STT: up to 10 MB and up to 5 minutes
MAX_VOICE_S = 300
SPEECH_KINDS = ("voice", "audio", "video_note")  # All message types routed through speech recognition
VOICE_NAMES = {"voice": "голосовое", "audio": "аудио", "video_note": "кружок"}  # Base name for the saved original audio


def sniff_image(data: bytes) -> str:
    """mime по сигнатуре (расширению и заявленному типу не верим); пусто — формат модели не подойдёт."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


QUIET_GAP_S = 300 # Same suppressed error is logged to errors.log at most once every 5 minutes
TOKEN_RE = re.compile(r"bot\d+:[\w-]+")  # Safety guard: bot token must never appear in log text
log = logging.getLogger("apogeus.channels.telegram")
MAX_MESSAGE = 4096  # Telegram limit is in UTF-16 code units; split with a safety margin


def split_message(text: str, limit: int = 3800) -> list[str]:
    if limit < 1:
        raise ValueError("лимит сообщения должен быть положительным")
    parts = []
    while len(raw := text.encode("utf-16-le")) > 2 * limit:
        prefix = raw[:2 * limit].decode("utf-16-le", errors="ignore")
        if not prefix:
            raise ValueError("символ не помещается в лимит сообщения")
        cut = prefix.rfind("\n")
        if cut <= 0 or cut < len(prefix) // 2:
            cut = len(prefix)
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


CAPTION_MAX = 1024  # Photo caption limit in characters after markup parsing
FORM_HEADERS = {kind: Path(__file__).with_name("assets") / f"{kind}.png" for kind in ("briefing", "operator")}


def _visible_len(html_text: str) -> int:
    """Длина подписи, какой её считает Telegram: без тегов, сущности — одним символом, UTF-16."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", html_text))
    return len(plain.encode("utf-16-le")) // 2


def split_caption(text: str) -> tuple[str, str]:
    """Подпись — начало текста по целым строкам, пока она (с разметкой) влезает в лимит; остаток отдельно.
    Первая строка длиннее лимита: подписи нет, весь текст уйдёт сообщением."""
    lines = text.split("\n")
    n = 0
    while n < len(lines) and _visible_len(to_html("\n".join(lines[:n + 1]).rstrip())) <= CAPTION_MAX:
        n += 1
    return "\n".join(lines[:n]).rstrip(), "\n".join(lines[n:]).strip()


MEDIA_KINDS = {  # Telegram message field -> Russian accusative label shown to the owner
    "sticker": "стикер", "photo": "фото", "voice": "голосовое", "video_note": "видеокружок",
    "video": "видео", "audio": "аудио", "animation": "гифку", "document": "файл",
    "location": "геопозицию", "contact": "контакт", "poll": "опрос", "venue": "место", "dice": "кубик",
}
SENT_KEEP = 300  # Number of recent outbound messages kept for reaction lookup


def emoji_of(reaction: dict) -> str:
    """Обычный эмодзи; кастомные и платные реакции — без символа (None → пропускаем)."""
    return reaction.get("emoji", "") if reaction.get("type") == "emoji" else ""


class TelegramError(GatewayError):
    def __init__(self, method: str, status: int, data: dict):
        super().__init__(f"telegram {method}: HTTP {status} {data.get('description', '')}")
        self.status = status
        retry_after = (data.get("parameters") or {}).get("retry_after")
        self.retry_after = retry_after if isinstance(retry_after, int) and retry_after > 0 else None


class Telegram(Messenger):
    contact_namespace = "telegram"
    supports_voice = True
    CALLER = "channel.telegram"

    def __init__(self, gateway: Gateway, owner_chat_id: int, state_dir: Path, poll_timeout_s: int = 10):
        if not gateway.has_secret("TELEGRAM_TOKEN"):
            raise RuntimeError("нет секрета TELEGRAM_TOKEN в secrets/*.env")
        if not owner_chat_id:
            raise RuntimeError("не задан telegram.owner_chat_id")
        self.gw = gateway
        self.owner = int(owner_chat_id)
        self.offset_path = state_dir / "telegram_offset.txt"
        self.poll_timeout_s = poll_timeout_s
        self.foreign = 0
        self.strangers: list[dict] = []
        self.callbacks: list[dict] = []
        self.reactions: list[dict] = []
        self.sent_path = state_dir / "telegram_sent.json"
        self._sent_index_lock = threading.Lock()
        self.format_fallbacks = 0          # Count of times we had to fall back to plain text
        self.transcriber = None            # voice.Transcriber: without it, voice messages are not transcribed
        self.on_file = None                # callback(name, bytes) — save an incoming text file
        self.on_voice = None               # callback(name, bytes, duration) — archive original voice/audio/video note
        self.on_skipped = None          # callback(description) — non-text message did not reach the assistant
        self.on_format_fallback = None    # callback(error_description) — so format fallback is never silent
        self.on_quiet = None              # callback(where, description) — intentionally suppressed error (at most once per QUIET_GAP_S)
        self.quiet_counts: dict[str, int] = {}   # where -> total suppressed count (expected and unexpected)
        self._quiet_last: dict[str, float] = {}  # where -> last logged timestamp
        self._quiet_held: dict[str, int] = {}    # where -> count withheld during rate-limit cooldown
        self._clock = time.monotonic
        self._operations = ContextVar("telegram_operations", default=None)
        self._record_lock = threading.Lock()

    @contextmanager
    def capture(self):
        operations = self._operations.get()
        if operations is not None:
            yield operations
            return
        operations = []
        token = self._operations.set(operations)
        try:
            yield operations
        finally:
            self._operations.reset(token)

    @property
    def capturing(self) -> bool:
        return self._operations.get() is not None

    @contextmanager
    def without_capture(self):
        token = self._operations.set(None)
        try:
            yield
        finally:
            self._operations.reset(token)

    def _defer(self, kind: str, *args, body=None) -> bool:
        operations = self._operations.get()
        if operations is None:
            return False
        operations.append(Operation(kind, args, body))
        return True

    def execute(self, operation: Operation):
        kind, args, body = operation.kind, operation.args, operation.body
        if kind == "reaction":
            return self.react(args[0], args[1], standalone=args[2])
        if kind == "service_record":
            return self.send_record(*args)
        if kind == "text":
            return self._send_part(*args)
        if kind == "form":
            return self._send_form(*args)
        if kind in ("api", "callback"):
            return self._call(*args)
        name, caption = args
        if kind == "file":
            return self.send_file(name, body, caption)
        if kind == "photo":
            return self.send_photo(name, body, caption)
        if kind == "card":
            return self._send_card_photo(name, body, caption)
        if kind == "voice":
            return self.send_voice(body, caption)
        raise ValueError(f"неизвестный вид отправки: {kind}")

    def _quiet(self, where: str, exc: BaseException, expected: bool = False):
        """Ошибка, которая не должна ронять поток (кнопка устарела, «typing», вежливый ответ), но и не молчит.
        expected — известная безобидная причина (HTTP 400: кнопка устарела, сообщение не изменилось, нет
        файла индекса): только счётчик и debug. Остальное — запись через on_quiet с типом ошибки и контекстом,
        не чаще раза в QUIET_GAP_S на место (обрыв сети не должен забить errors.log каждым «typing»).
        Токен из текста вычищается."""
        self.quiet_counts[where] = self.quiet_counts.get(where, 0) + 1
        text = f"{type(exc).__name__}: {TOKEN_RE.sub('bot***', str(exc))}"
        if expected:
            log.debug("telegram %s: %s", where, text)
            return
        now = self._clock()
        last = self._quiet_last.get(where)
        if last is not None and now - last < QUIET_GAP_S:
            self._quiet_held[where] = self._quiet_held.get(where, 0) + 1
            return
        held = self._quiet_held.pop(where, 0)
        self._quiet_last[where] = now
        if held:
            text += f" (ещё {held} таких за последние {QUIET_GAP_S // 60} мин не записано)"
        log.warning("telegram %s: %s", where, text)
        if self.on_quiet:
            self.on_quiet(where, text)

    def _call(self, method: str, payload: dict, timeout: float = 30) -> dict:
        status, body = self.gw.request(self.CALLER, "POST", API + method, json_body=payload, timeout=timeout)
        data = json.loads(body or b"{}")
        if status != 200 or not data.get("ok"):
            raise TelegramError(method, status, data)
        if method == "sendMessage" and payload.get("chat_id") == self.owner:  # Index only the owner's chat
            self._remember_sent(data, payload.get("text", ""))
        return data

    # --- sent-message index: lets reactions identify which message was reacted to ---
    def _remember_sent(self, data: dict, text: str):
        mid = (data.get("result") or {}).get("message_id")
        if not mid:
            return
        try:
            with self._sent_index_lock:
                idx = json.loads(self.sent_path.read_text(encoding="utf-8")) if self.sent_path.exists() else {}
                idx[str(mid)] = sent_snippet(text)
                for k in sorted(idx, key=int)[:-SENT_KEEP]:
                    del idx[k]
                self.sent_path.parent.mkdir(parents=True, exist_ok=True)
                self.sent_path.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
        except (OSError, ValueError) as e:
            # Index is a convenience: without it reactions lack quotes, but write errors/corruption are logged
            self._quiet("sent_index", e)

    def sent_text(self, message_id: int) -> str:
        try:
            with self._sent_index_lock:
                return json.loads(self.sent_path.read_text(encoding="utf-8")).get(str(message_id), "")
        except FileNotFoundError as e:  # Index does not exist yet — normal
            self._quiet("sent_text", e, expected=True)
            return ""
        except (OSError, ValueError) as e:  # Corrupted index: reaction proceeds without quote, but log the failure
            self._quiet("sent_text", e)
            return ""

    def poll(self) -> list[str]:
        offset = int(self.offset_path.read_text()) if self.offset_path.exists() else 0
        texts = []
        for upd in self.get_updates(offset):
            offset = max(offset, upd["update_id"] + 1)
            texts.extend(self.route_update(upd))
        self.offset_path.parent.mkdir(parents=True, exist_ok=True)
        self.offset_path.write_text(str(offset))
        return texts

    def receive_batch(self, store, stopped):
        updates = self.get_updates(store.next_offset())
        if stopped():
            return False
        callbacks = []
        for update in updates:
            if callback := self.callback_detail(update.get("callback_query") or {}):
                callbacks.append((update["update_id"], callback["id"]))
        store.receive(updates, callbacks)
        return bool(updates)

    def get_updates(self, offset: int) -> list[dict]:
        data = self._call("getUpdates", {"offset": offset, "timeout": self.poll_timeout_s,
                                         "allowed_updates": ["message", "callback_query", "message_reaction"]},
                          timeout=self.poll_timeout_s + 15)
        updates = data.get("result")
        if not isinstance(updates, list):
            raise GatewayError("getUpdates: Telegram не вернул список обновлений")
        return updates

    def route_update(self, upd: dict) -> list[str]:
        if "message_reaction" in upd:
            self._take_reaction(upd["message_reaction"])
            return []
        if "callback_query" in upd:
            self._take_callback(upd["callback_query"])
            return []
        msg = upd.get("message") or {}
        if not self._is_owner_message(msg):
            self._take_stranger(msg)
            return []
        texts = []
        saved = self._take_owner(msg, texts)
        origin = _forward_origin(msg)
        reply_material, ctx = _reply(msg, self.owner)
        material = reply_material
        if origin:
            material = _material(msg, origin, self.owner)
            if saved:
                material["saved_file"] = saved
            if not texts:
                texts.append(ReplyText(material["text"] or material["attachment"] or "Пересланное сообщение"))
        for index, item in enumerate(texts):
            if type(item) is str:
                item = texts[index] = ReplyText(item)
            item.telegram_turn = True
            if origin:
                item.forwarded = True
                if isinstance(item, VoiceText):
                    item.voice_reply = False
            if material:
                item.telegram_material = material
            if ctx:
                preview = (reply_material["quote"] or reply_material["text"]
                           or reply_material["attachment"] or "Сообщение")
                item.reply_preview = _clip(" ".join(preview.split()), 180)
                if not item.lstrip().startswith("/"):
                    item.reply_context = ctx
                parent = msg.get("reply_to_message") or {}
                if parent.get("document") and parent.get("message_id"):
                    item.reply_document_id = parent["message_id"]
            if msg.get("message_id"):
                item.message_id = msg["message_id"]
        return texts

    def _take_owner(self, msg: dict, texts: list):
        """Сообщение владельца → элемент(ы) в texts по виду (текст, голосовое, картинка, файл…)."""
        if msg.get("text"):
            texts.append(msg["text"])
        elif msg.get("rich_message"):
            body, _, _ = _message_body(msg)
            if body:
                texts.append(ReplyText(body))
            elif not _forward_origin(msg):
                self._ack_unsupported(msg, texts)
        elif self.transcriber and any(msg.get(k) for k in SPEECH_KINDS):
            self._take_voice(msg, texts)
        elif msg.get("photo") or self._is_image_document(msg.get("document")):
            self._take_image(msg, texts)
        elif (msg.get("document") or {}).get("file_id"):
            return self._take_document(msg, texts)
        elif any(msg.get(k) for k in ("sticker", "video_note", "video", "animation")):
            self._take_visual(msg, texts)
        elif msg:
            self._ack_unsupported(msg, texts)

    def _is_owner_message(self, msg: dict) -> bool:
        """Владелец — это личный чат с его id И автор с его id (оба из метаданных апдейта, не из текста).
        Группа/канал с id владельца в тексте или пересланное сообщение сюда не проходят."""
        chat = msg.get("chat") or {}
        return chat.get("id") == self.owner and chat.get("type", "private") == "private" \
            and (msg.get("from") or {}).get("id", self.owner) == self.owner

    def _take_stranger(self, msg: dict):
        """Не владелец. Личное сообщение живого человека — данные для Contacts (имя, текст); остальное
        (группы, каналы, боты, пустые апдейты) — только счётчик. Ни в какой диалог это не попадает."""
        self.foreign += 1
        chat, user = msg.get("chat") or {}, msg.get("from") or {}
        if chat.get("type") != "private" or not chat.get("id") or user.get("is_bot") or user.get("id") != chat.get("id"):
            return
        kind = next((k for k in MEDIA_KINDS if k in msg), None)
        text = msg.get("text") or msg.get("caption") or (f"[{MEDIA_KINDS[kind]}]" if kind else "")
        if len(self.strangers) < 50:  # Per-batch cap so a spammer cannot bloat memory
            item = {"chat_id": chat["id"], "name": " ".join(filter(None, [
                user.get("first_name"), user.get("last_name")])), "username": user.get("username") or "",
                "text": str(text)[:1000]}
            if kind:
                item["media"] = self._media_info(kind, msg)
            self.strangers.append(item)

    @staticmethod
    def _media_info(kind: str, msg: dict) -> dict:
        """Вложение из чужого чата: что это и какой файл показать владельцу (картинка: сам стикер, если он
        статичный, иначе миниатюра; фото — самое большое). Только метаданные, файл тут не качается."""
        obj = msg.get(kind)
        obj = obj if isinstance(obj, dict) else {}
        file_id, size = "", 0
        if kind == "photo" and isinstance(msg.get("photo"), list) and msg["photo"]:
            best = max((p for p in msg["photo"] if isinstance(p, dict)), key=lambda p: p.get("file_size") or 0,
                       default={})
            file_id, size = best.get("file_id") or "", int(best.get("file_size") or 0)
        elif kind == "sticker" and not obj.get("is_animated") and not obj.get("is_video"):
            file_id, size = obj.get("file_id") or "", int(obj.get("file_size") or 0)
        elif kind in ("sticker", "video", "animation", "video_note", "document"):
            th = obj.get("thumbnail") or obj.get("thumb") or {}
            file_id, size = th.get("file_id") or "", int(th.get("file_size") or 0)
        return {"kind": MEDIA_KINDS[kind], "type": kind, "file_id": str(file_id), "size": size,
                "emoji": str(obj.get("emoji") or "")[:16] if kind == "sticker" else "",
                "caption": str(msg.get("caption") or "")[:1000]}

    def send_media(self, media: dict, label: str, caption: str = ""):
        """Картинка вложения контакта владельцу одним сообщением: фото с подписью «label» (+ подпись контакта
        простым текстом). Нет картинки или не скачалась — GatewayError/ValueError: вызывающий шлёт текстом."""
        fid = media.get("file_id")
        if not fid:
            raise ValueError("нет картинки")
        if int(media.get("size") or 0) > MAX_MEDIA:
            raise ValueError("файл слишком большой")
        info = self._call("getFile", {"file_id": fid})
        path = (info.get("result") or {}).get("file_path")
        if not path:
            raise ValueError("Telegram не отдал файл")
        status, body = self.gw.request(self.CALLER, "GET", FILE_API + path, timeout=60)
        if status != 200 or not body or len(body) > MAX_MEDIA:
            raise ValueError(f"не скачался ({status})")
        ext = Path(path).suffix.lower() or ".jpg"
        self.send_photo("media" + ext, body, label + (f" {caption}" if caption else ""))

    def take_strangers(self) -> list[dict]:
        out, self.strangers = self.strangers, []
        return out

    def send_to(self, chat_id: int, text: str):
        """Простым текстом (без разметки) в чужой чат. Вызывать только из Contacts после «да» владельца
        либо для фиксированного ответа незнакомцу."""
        for part in split_message(text):
            payload = {"chat_id": int(chat_id), "text": part}
            if not self._defer("api", "sendMessage", payload):
                self._call("sendMessage", payload)

    @staticmethod
    def _is_image_document(doc) -> bool:
        """Скриншот, отправленный как файл (без сжатия): картинка по mime или расширению."""
        if not isinstance(doc, dict) or not doc.get("file_id"):
            return False
        mime = str(doc.get("mime_type") or "")
        return mime in IMAGE_MIMES or Path(str(doc.get("file_name") or "")).suffix.lower() in IMAGE_EXT

    def _take_image(self, msg: dict, texts: list):
        """Фото/скриншот владельца: качаем (до MAX_IMAGE) и отдаём модели вместе с подписью. Без лишних
        сообщений: ответит модель. Не скачалось или формат не тот — одна строка вместо тишины + errors.log."""
        caption = str(msg.get("caption") or "").strip()
        try:
            if msg.get("photo"):
                cands = [p for p in msg["photo"] if isinstance(p, dict) and p.get("file_id")]
                if not cands:
                    raise ValueError("нет файла")
                small = [p for p in cands if int(p.get("file_size") or 0) <= MAX_IMAGE]
                pick = max(small or cands, key=lambda p: (p.get("width") or 0) * (p.get("height") or 0))
                file_id, size = pick["file_id"], int(pick.get("file_size") or 0)
            else:
                file_id, size = msg["document"]["file_id"], int(msg["document"].get("file_size") or 0)
            if size > MAX_IMAGE:
                raise ValueError("больше 5 МБ")
            info = self._call("getFile", {"file_id": file_id})
            path = (info.get("result") or {}).get("file_path")
            if not path:
                raise ValueError("Telegram не отдал файл")
            status, body = self.gw.request(self.CALLER, "GET", FILE_API + path, timeout=60)
            if status != 200 or not body:
                raise ValueError(f"не скачалось ({status})")
            if len(body) > MAX_IMAGE:
                raise ValueError("больше 5 МБ")
            mime = sniff_image(body)
            if not mime:
                raise ValueError("формат не поддерживается")
        except (GatewayError, ValueError, KeyError) as e:
            if self.on_skipped:
                self.on_skipped(f"image: не принято — {type(e).__name__}: {e}"[:200])
            try:
                self.send(f"Картинку не смог открыть: {e}." if isinstance(e, ValueError) else
                          "Картинку не смог скачать, пришли ещё раз.")
            except GatewayError as e2:
                self._quiet("image_reply", e2)
            if caption:
                texts.append(caption)
            return
        item = ImageText(caption or "(владелец прислал картинку без подписи)")
        item.images = [(mime, body)]
        texts.append(item)

    def _download_image(self, file_id: str, size: int = 0) -> tuple[str, bytes]:
        """Файл Telegram → (mime по сигнатуре, байты); любой отказ — ValueError/GatewayError."""
        if size > MAX_IMAGE:
            raise ValueError("больше 5 МБ")
        info = self._call("getFile", {"file_id": file_id})
        path = (info.get("result") or {}).get("file_path")
        if not path:
            raise ValueError("Telegram не отдал файл")
        status, body = self.gw.request(self.CALLER, "GET", FILE_API + path, timeout=60)
        if status != 200 or not body or len(body) > MAX_IMAGE:
            raise ValueError(f"не скачалось ({status})")
        mime = sniff_image(body)
        if not mime:
            raise ValueError("формат не поддерживается")
        return mime, body

    def _frame(self, kind: str, msg: dict) -> list:
        """Кадр вложения для модели: статичный стикер — сам стикер, остальное (анимированный стикер, видео,
        гифка, видеокружок) — миниатюра, которую даёт Telegram (ffmpeg не нужен). Нет кадра или не скачался —
        пустой список и строка в errors.log: ответ всё равно будет, по тексту и эмодзи."""
        pick = self._media_info(kind, msg)
        if not pick["file_id"]:
            return []
        try:
            return [self._download_image(pick["file_id"], pick["size"])]
        except (GatewayError, ValueError) as e:
            if self.on_skipped:
                self.on_skipped(f"{kind}: кадр не получен — {type(e).__name__}: {e}"[:200])
            return []

    def _take_visual(self, msg: dict, texts: list):
        """Стикер, видео, гифка, видеокружок без распознавания звука: модель получает кадр и пометку (что это,
        эмодзи стикера, подпись). Звук тут не слышен — так и сказано в пометке, чтобы модель не выдумывала."""
        from apogeus.media.voice import visual_note
        kind = next(k for k in ("sticker", "video_note", "video", "animation") if msg.get(k))
        obj = msg[kind] if isinstance(msg[kind], dict) else {}
        frames = self._frame(kind, msg)
        item = ImageText(visual_note(MEDIA_KINDS[kind], bool(frames), str(obj.get("emoji") or "")[:16],
                                     sound=kind != "sticker", caption=str(msg.get("caption") or "")))
        item.images = frames
        texts.append(item)

    def _keep_voice(self, kind: str, voice: dict, body: bytes, ext: str):
        """Оригинал аудио → on_voice(имя, байты, длительность) (sent_files). Сбой сохранения не мешает
        распознаванию: строка в errors.log через on_skipped, владельцу ничего."""
        if not self.on_voice:
            return
        ext = ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext or "") else ".ogg"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        orig = Path(str(voice.get("file_name") or "")).name if kind == "audio" else ""
        name = orig or f"{VOICE_NAMES.get(kind, 'audio')}-{stamp}{ext}"
        try:
            self.on_voice(name, body, int(voice.get("duration") or 0))
        except (OSError, ValueError) as e:
            if self.on_skipped:
                self.on_skipped(f"{kind}: оригинал не сохранён — {type(e).__name__}: {e}"[:200])

    def _take_voice(self, msg: dict, texts: list):
        """Голосовое, аудиофайл или видеокружок владельца: качаем, распознаём локально (Transcriber), отдаём
        ассистенту текстом с пометкой (voice.for_model): распознано автоматически; пересланное — чужие слова
        (по метаданным forward_*, не по тексту). Сбой — одна строка владельцу без подробностей, причина в
        errors.log (on_skipped)."""
        from apogeus.media.voice import VoiceError, fail_text, for_model
        kind = next(k for k in SPEECH_KINDS if msg.get(k))
        what = MEDIA_KINDS[kind]
        voice = msg[kind] if isinstance(msg[kind], dict) else {}
        frames = self._frame(kind, msg) if kind == "video_note" else []  # Video note: pass frame and audio together
        try:
            if not voice.get("file_id"):
                raise VoiceError("нет файла")
            if int(voice.get("file_size") or 0) > MAX_VOICE or int(voice.get("duration") or 0) > MAX_VOICE_S:
                raise VoiceError("слишком длинное")
            from apogeus.media.voice import Timing
            timing = Timing(voice.get("duration") or 0)
            t0 = time.time()
            info = self._call("getFile", {"file_id": voice["file_id"]})
            path = (info.get("result") or {}).get("file_path")
            if not path:
                raise VoiceError("Telegram не отдал файл")
            status, body = self.gw.request(self.CALLER, "GET", FILE_API + path, timeout=60)
            if status != 200 or not body or len(body) > MAX_VOICE:
                raise VoiceError(f"не скачалось ({status})")
            timing.add("скачивание", time.time() - t0)
            ext = Path(path).suffix.lower()
            self._keep_voice(kind, voice, body, ext)  # Save before transcription: keep the original even if STT fails
            t0 = time.time()
            text = self.transcriber.transcribe(body, ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext) else ".ogg")
            timing.add("распознавание", time.time() - t0)
        except (VoiceError, GatewayError, ValueError) as e:
            if self.on_skipped:
                self.on_skipped(f"{kind}: не распознано — {type(e).__name__}: {e}"[:300])
            if frames:  # Audio failed, but we have a frame: respond using the frame instead of staying silent
                from apogeus.media.voice import visual_note
                item = ImageText(visual_note(what, True, "", sound=True, caption=str(msg.get("caption") or ""),
                                             heard_failed=True))
                item.images = frames
                texts.append(item)
                return
            try:
                self.send(fail_text(what))
            except GatewayError as e2:
                self._quiet("voice_reply", e2)
            return
        forwarded = any(msg.get(k) for k in ("forward_origin", "forward_from", "forward_from_chat", "forward_date"))
        item = VoiceText(for_model(text, what, forwarded)
                         + (f"\n\nПодпись: {msg['caption']}" if msg.get("caption") else ""))
        item.transcript = text
        item.voice_reply = kind == "voice" and not forwarded
        item.timing = timing
        if frames:
            item = VoiceText(item + "\n[К видеокружку приложен кадр из него]")
            item.transcript, item.images, item.timing = text, frames, timing
        texts.append(item)

    def _take_document(self, msg: dict, texts: list):
        """Сохраняем текстовый файл или исходные байты PDF владельца.
        Любой отказ или сбой — явная строка владельцу и запись в лог (on_skipped), не молчание."""
        doc = msg["document"]
        name = Path(str(doc.get("file_name") or "файл")).name
        if not Path(name).suffix and doc.get("mime_type") == "application/pdf":
            name += ".pdf"
        caption = msg.get("caption")
        saved = ""
        archived = None
        is_pdf = name.lower().endswith(".pdf")
        forwarded = bool(_forward_origin(msg))
        ok, content = self._fetch_document(doc, name)
        if ok:
            data = content.encode("utf-8") if isinstance(content, str) else content
            unit = "симв." if isinstance(content, str) else "байт"
            reply = f"Получил {name}, {len(content)} {unit}"
            if unit == "байт":
                reply += "."
            try:
                if self.on_file:
                    stored = self.on_file(name, data)
                    if isinstance(stored, Path):
                        if not stored.is_file() or stored.is_symlink():
                            raise OSError("архивная копия недоступна")
                        archived = stored.absolute()
                        saved = name
                    elif isinstance(stored, int) and stored > 0:
                        saved = name
                    elif stored == 0:
                        raise OSError("файл не сохранён")
            except OSError as e:
                reply = f"Не смог сохранить {name}: {type(e).__name__}."
                ok = False
                if self.on_skipped:
                    self.on_skipped(f"document: не сохранён ({type(e).__name__})")
        else:
            reply = content
            if self.on_skipped:
                self.on_skipped(f"document: не принят — {content}")
        if ok and is_pdf and saved:
            item = ReplyText(f"{caption}\n(приложен файл {name})" if caption else f"PDF · {name}")
            # Older callbacks return a count. Keep the downloaded bytes until the
            # assistant can identify their exact archive entry.
            item.incoming_pdfs = ((name, archived if archived is not None else data),)
            item.attachment_question = "" if forwarded else (caption or "")
            texts.append(item)
            return saved
        if ok and is_pdf and not forwarded:
            reply += " Сохранение файла для чтения не подтверждено."
        if not (ok and forwarded):
            try:
                self.send(reply)
            except GatewayError as e:  # File ack failed to send; still continue processing the file and caption
                self._quiet("document_reply", e)
        if is_pdf and not forwarded:
            return saved  # Do not pass the caption as a standalone command when the attachment is unavailable.
        if ok and caption:
            texts.append(f"{caption}\n(приложен файл {name})")
        elif caption:
            texts.append(caption)
        return saved

    def _fetch_document(self, doc: dict, name: str) -> tuple[bool, str | bytes]:
        ext = Path(name).suffix.lower()
        mime = str(doc.get("mime_type") or "")
        pdf = ext == ".pdf"
        if not pdf and ext not in TEXT_EXT and not (not ext and mime.startswith("text/")):
            return False, f"Не принял {name}: поддерживаются PDF и текстовые файлы (md, txt, json, csv…)."
        limit = MAX_ONE if pdf else MAX_RECEIVE
        if int(doc.get("file_size") or 0) > limit:
            return False, f"Не принял {name}: больше {limit // 1048576} МБ."
        try:
            info = self._call("getFile", {"file_id": doc["file_id"]})
            path = (info.get("result") or {}).get("file_path")
            if not path:
                return False, f"Не смог прочитать {name}: Telegram не отдал файл."
            status, body = self.gw.request(self.CALLER, "GET", FILE_API + path, timeout=60, read_limit=limit + 1)
        except (GatewayError, ValueError) as e:
            return False, f"Не смог прочитать {name}: не скачался ({type(e).__name__})."
        if status != 200:
            return False, f"Не смог прочитать {name}: Telegram ответил {status}."
        if len(body) > limit:
            return False, f"Не принял {name}: больше {limit // 1048576} МБ."
        if pdf:
            return (True, body) if body.startswith(b"%PDF-") else (False, f"Не принял {name}: файл не похож на PDF.")
        if b"\x00" in body:
            return False, f"Не смог прочитать {name}: это не текст."
        try:
            return True, body.decode("utf-8-sig")
        except UnicodeDecodeError:
            return False, f"Не смог прочитать {name}: не UTF-8."

    def _ack_unsupported(self, msg: dict, texts: list):
        """Сообщение без текста (стикер, фото, голосовое, файл…): отвечаем фактом получения и пишем в лог.
        Подпись (caption), если есть, идёт ассистенту как обычный текст."""
        kind = next((k for k in MEDIA_KINDS if k in msg), None)
        what = MEDIA_KINDS[kind] if kind else "сообщение"
        if self.on_skipped:
            self.on_skipped(f"{kind or 'unknown:' + ','.join(sorted(msg)[:6])}: не дошло до ассистента — "
                            "нет текста, медиа не обрабатываются")
        try:
            self.send(f"Получил {what}, содержимое не вижу." + (" Подпись прочитал." if msg.get("caption") else ""))
            # Stickers, videos, voice notes not yet supported: send a short reply instead of silence
        except GatewayError as e:  # Courtesy reply failed: do not drop remaining updates in the batch, but log the failure
            self._quiet("unsupported_reply", e)
        if msg.get("caption"):
            texts.append(msg["caption"])

    def _take_callback(self, cq: dict):
        """Нажатие кнопки: владелец определяется по метаданным (кто нажал и в каком чате), не по тексту."""
        detail = self.callback_detail(cq)
        if detail:
            self.callbacks.append(detail)
        else:
            self.foreign += 1

    def callback_detail(self, cq: dict):
        if not isinstance(cq, dict):
            return None
        msg = cq.get("message") or {}
        chat = msg.get("chat") or {}
        if ((cq.get("from") or {}).get("id") != self.owner or chat.get("id") != self.owner
                or chat.get("type", "private") != "private"):
            return None
        if cq.get("data") and cq.get("id") and msg.get("message_id"):
            return {"id": cq["id"], "data": cq["data"], "message_id": msg["message_id"]}
        return None

    def _take_reaction(self, mr: dict):
        """Реакция владельца: чат и автор — по метаданным. Берём только добавленные эмодзи (снятие не считаем)."""
        if (mr.get("chat") or {}).get("id") != self.owner or (mr.get("user") or {}).get("id") != self.owner:
            self.foreign += 1
            return
        old = {emoji_of(r) for r in mr.get("old_reaction") or []}
        mid = mr.get("message_id")
        for r in mr.get("new_reaction") or []:
            e = emoji_of(r)
            if e and e not in old and mid:
                self.reactions.append({"emoji": e, "message_id": mid, "text": self.sent_text(mid)})

    def take_reactions(self) -> list[dict]:
        out, self.reactions = self.reactions, []
        return out

    def take_callbacks(self) -> list[dict]:
        out, self.callbacks = self.callbacks, []
        return out

    def answer_callback(self, callback_id: str, text: str = ""):
        payload = {"callback_query_id": callback_id, "text": text[:200]}
        if self._defer("api", "answerCallbackQuery", payload):
            return
        try:
            self._call("answerCallbackQuery", payload)
        except GatewayError as e:
            # HTTP 400 — callback expired ('query is too old') or already answered: expected, count only.
            # Network/5xx — log it: the owner sees a stuck loading spinner on the button.
            self._quiet("answer_callback", e, expected="HTTP 400" in str(e))

    def set_commands(self, commands: list[tuple[str, str]]):
        """Меню команд (подсказки при наборе «/») — только в чате владельца."""
        accepted, skipped = [], []
        for name, description in commands:
            if len(accepted) >= 100 or not re.fullmatch(r"[a-z0-9_]{1,32}", name):
                skipped.append(name)
            else:
                accepted.append({"command": name, "description": description[:256]})
        self._call("setMyCommands", {"commands": accepted, "scope": {"type": "chat", "chat_id": self.owner}})
        return skipped

    def clear_buttons(self, message_id: int):
        payload = {"chat_id": self.owner, "message_id": message_id, "reply_markup": {"inline_keyboard": []}}
        if self._defer("api", "editMessageReplyMarkup", payload):
            return
        try:
            self._call("editMessageReplyMarkup", payload)
        except GatewayError as e:
            # HTTP 400 — 'message is not modified' or deleted: buttons are already gone, expected
            self._quiet("clear_buttons", e, expected="HTTP 400" in str(e))

    def react(self, message_id, emoji, *, standalone):
        if self._defer("reaction", message_id, emoji, standalone):
            return
        try:
            return self._call("setMessageReaction", {"chat_id": self.owner, "message_id": message_id,
                              "reaction": [{"type": "emoji", "emoji": emoji}]})
        except TelegramError as exc:
            if exc.status != 400:
                raise
            self._quiet("reaction", exc)
            if standalone:
                self.send(emoji)

    def send_record(self, record, text, buttons):
        if self._defer("service_record", record, text, buttons):
            return
        pid, revision = record["id"], record["revision"]
        account = self.gw.account_fingerprint("TELEGRAM_TOKEN", self.owner)
        store = JsonStore(self.offset_path.with_name(f"telegram_records_{account}.json"), {})
        with self._record_lock:
            records = store.load()
            previous = records.get(str(pid))
            if previous and previous["revision"] >= revision:
                return
            suffix = f"\n\n/proposal {pid} — подробнее"
            body = f"Доработка №{pid} · {record['title']}\n{text}"
            if any(data.startswith("ai:ship:") for row in buttons or [] for _, data in row):
                body = "Требуется решение\n\n" + body
            # Bot API UTF-16 limit. The full report remains available via command.
            raw = body.encode("utf-16-le")[:2 * (MAX_MESSAGE - len(suffix))]
            payload = {"chat_id": self.owner, "text": raw.decode("utf-16-le", "ignore") + suffix}
            keyboard = [[{"text": label, "callback_data": data} for label, data in row] for row in buttons or []]
            if keyboard:
                payload["reply_markup"] = {"inline_keyboard": keyboard}
            mid = previous["message_id"] if previous else None
            if mid is not None:
                try:
                    self._call("editMessageText", {**payload, "message_id": mid,
                               "reply_markup": {"inline_keyboard": keyboard}})
                except TelegramError as exc:
                    reason = str(exc).lower()
                    if exc.status == 400 and ("message to edit not found" in reason or "message can't be edited" in reason):
                        mid = None
                    elif exc.status != 400 or "message is not modified" not in reason:
                        raise
            if mid is None:
                mid = self._call("sendMessage", payload)["result"]["message_id"]
            else:
                self._remember_sent({"result": {"message_id": mid}}, payload["text"])
            records[str(pid)] = {"message_id": mid, "revision": revision}
            try:
                store.save(records)
            except OSError as exc:
                raise GatewayError(f"Доработка №{pid}: сообщение доставлено, привязка не сохранена") from exc
            return {"result": {"message_id": mid}}

    def send(self, text: str, buttons: list | None = None):
        """buttons — строки кнопок [[(подпись, callback_data), ...], ...]; крепятся к последней части."""
        kind = None
        if isinstance(text, BulletinText):
            kind = "briefing"
        elif any(re.fullmatch(r"perm:yes:[0-9]+", data) for row in buttons or [] for _, data in row):
            kind = "operator"
            text = "**Требуется решение**\n\n" + text
        if kind:
            caption, rest = split_caption(text)
            if caption:
                self._send_form(kind, caption, None if rest else buttons)
                if rest:
                    self._send_text(rest, buttons)
                return
        self._send_text(text, buttons)

    def _send_form(self, kind, caption, buttons):
        if self._defer("form", kind, caption, buttons):
            return
        path = FORM_HEADERS[kind]
        try:
            image = path.read_bytes()
        except OSError as exc:
            self._quiet("form_header", exc)
        else:
            try:
                photo_caption = caption.removeprefix("**Утренняя сводка**\n") if kind == "briefing" else caption
                return self._upload("sendPhoto", "photo", path.name, image, to_html(photo_caption), "HTML", buttons)
            except TelegramError as exc:
                if exc.status != 400:
                    raise
                self._quiet("form_header", exc)
        return self._send_text(caption, buttons)

    def send_reply(self, text, message_id):
        return self._send_text(text, None, reply_to=message_id)

    def _send_text(self, text, buttons, *, reply_to=None):
        parts = split_message(text)
        for i, part in enumerate(parts):
            payload = {"chat_id": self.owner, "text": part}
            if i == 0 and reply_to:
                payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
            if buttons and i == len(parts) - 1:
                payload["reply_markup"] = {"inline_keyboard": [
                    [{"text": label, ("url" if data.startswith(("http://", "https://")) else "callback_data"): data}
                     for label, data in row] for row in buttons]}
            result = self._send_part(payload, part)
        return result if parts else None

    def _send_part(self, payload: dict, raw: str):
        """Сначала HTML-разметкой; если Telegram её отверг (HTTP 400) или текст слишком длинный после
        экранирования — тот же текст простым, чтобы сообщение не пропало."""
        if self._defer("text", payload, raw):
            return
        html_text = to_html(raw)
        if len(html_text.encode("utf-16-le")) // 2 <= MAX_MESSAGE:
            try:
                return self._call("sendMessage", {**payload, "text": html_text, "parse_mode": "HTML"})
            except GatewayError as e:
                if "HTTP 400" not in str(e):
                    raise  # Network/server error is not a formatting issue; plain-text retry would not help
                self.format_fallbacks += 1
                if self.on_format_fallback:
                    self.on_format_fallback(str(e))
        return self._call("sendMessage", payload)

    def _upload(self, method: str, field_name: str, name: str, data: bytes, caption: str = "",
                parse_mode: str = "", buttons=None):
        boundary = "apogeus" + os.urandom(12).hex()
        def field(k, v):
            return (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
        safe = name.replace('"', "")
        if parse_mode:  # Do not truncate formatted captions here: slicing mid-tag would break markup
            cap = caption
        else:
            cap = caption[:CAPTION_MAX]
        markup = {"inline_keyboard": [[{"text": label, "callback_data": cb} for label, cb in row]
                                      for row in buttons]} if buttons else None
        body = field("chat_id", self.owner) + (field("caption", cap) if cap else b"") + \
            (field("reply_markup", json.dumps(markup, ensure_ascii=False)) if markup else b"") + \
            (field("parse_mode", parse_mode) if cap and parse_mode else b"") + \
            (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field_name}\"; filename=\"{safe}\"\r\n"
             f"Content-Type: application/octet-stream\r\n\r\n").encode("utf-8") + data + \
            f"\r\n--{boundary}--\r\n".encode()
        status, resp = self.gw.request(self.CALLER, "POST", API + method, data=body, timeout=60,
                                       headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        result = json.loads(resp or b"{}")
        if status != 200 or not result.get("ok"):
            raise TelegramError(method, status, result)
        self._remember_sent(result, caption or f"[{'картинка' if method == 'sendPhoto' else 'файл'}]")
        return result

    def send_file(self, name: str, data: bytes, caption: str = ""):
        """Документом, а не фото: Telegram не пережимает — PNG годится, например, для аватарки."""
        if not self._defer("file", name, caption, body=data):
            return self._upload("sendDocument", "document", name, data, caption)

    def send_photo(self, name: str, data: bytes, caption: str = ""):
        """Картинкой (для карточек): показывается сразу в ленте. Если Telegram не принял как фото — документом."""
        if self._defer("photo", name, caption, body=data):
            return
        try:
            return self._upload("sendPhoto", "photo", name, data, caption)
        except GatewayError as e:
            if "HTTP 400" not in str(e):
                raise
            return self.send_file(name, data, caption)

    def send_voice(self, data: bytes, text: str):
        """Голосовое (ogg/opus) с текстом ответа в подписи — одним сообщением, без кнопок. Подпись с HTML-разметкой;
        не приняли (HTTP 400) — та же подпись простым текстом, откат пишется в лог. Сбой — GatewayError."""
        caption = text.strip()
        if self._defer("voice", "voice.ogg", caption, body=data):
            return
        html_caption = to_html(caption)
        if _visible_len(html_caption) <= CAPTION_MAX:
            try:
                return self._upload("sendVoice", "voice", "voice.ogg", data, html_caption, "HTML")
            except GatewayError as e:
                if "HTTP 400" not in str(e):
                    raise
                self.format_fallbacks += 1
                if self.on_format_fallback:
                    self.on_format_fallback(str(e))
        return self._upload("sendVoice", "voice", "voice.ogg", data, caption)

    def recording(self):
        """«Записывает голосовое…» на время синтеза; косметика, сбой считаем."""
        try:
            self._call("sendChatAction", {"chat_id": self.owner, "action": "record_voice"}, timeout=3)
        except GatewayError as e:
            self._quiet("recording", e)

    def send_card(self, name: str, data: bytes, text: str, buttons: list | None = None):
        """Карточка одним сообщением: фото, а текст — подписью с HTML-разметкой. Подпись ограничена 1024
        символами: что не влезло по строкам — вторым сообщением. Разметку не приняли (HTTP 400) —
        та же подпись простым текстом, откат пишется в лог (on_format_fallback)."""
        caption, rest = split_caption(text)
        if not caption or _visible_len(to_html(caption)) > CAPTION_MAX:
            caption, rest = "", text
        self._send_card_photo(name, data, caption)
        if rest:
            self.send(rest, buttons)
        elif buttons:
            self.send("Выберите действие:", buttons)

    def _send_card_photo(self, name: str, data: bytes, caption: str):
        if self._defer("card", name, caption, body=data):
            return
        if caption:
            try:
                return self._upload("sendPhoto", "photo", name, data, to_html(caption), "HTML")
            except GatewayError as e:
                if "HTTP 400" not in str(e):
                    raise
                self.format_fallbacks += 1
                if self.on_format_fallback:
                    self.on_format_fallback(str(e))
        return self.send_photo(name, data, caption)

    def typing(self):
        try:
            self._call("sendChatAction", {"chat_id": self.owner, "action": "typing"}, timeout=3)
        except GatewayError as e:  # Typing indicator is cosmetic; count failures and log at most once per 5 minutes
            self._quiet("typing", e)


def connect(context):
    cfg = context.config
    owner = cfg.get("telegram.owner_chat_id")
    state = cfg.data_dir / "state"
    channel = Telegram(context.gateway, owner, state, cfg.get("telegram.poll_timeout_s"))
    channel.delivery_store = None
    spool = state / "telegram_delivery.sqlite3"
    if spool.exists() or cfg.get("telegram.durable_delivery"):
        account = context.gateway.account_fingerprint("TELEGRAM_TOKEN", owner)
        channel.delivery_store = DeliveryStore(spool, channel.offset_path, account)
        if not cfg.get("telegram.durable_delivery"):
            context.log_error("telegram_delivery", "Очередь уже создана и продолжает обслуживаться")
    channel.on_file = context.save_file
    channel.on_voice = context.save_voice
    channel.on_skipped = lambda why: context.log_error("telegram_skipped", why)
    channel.on_format_fallback = lambda why: context.log_error("telegram_format", why)
    channel.on_quiet = lambda where, why: context.log_error(f"telegram_{where}", why)
    return channel

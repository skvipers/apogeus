import datetime as dt
import re
import time
from uuid import uuid4


SNOW_REQUEST = re.compile(
    r"(?:^|[,;.!]\s*|\s+и\s+)(?:пожалуйста[, ]+)?"
    r"(?:включи(?:те)?|добавь(?:те)?|запусти(?:те)?|покажи(?:те)?|устрой|создай(?:те)?|сделай(?:те)?|хочу|давай)"
    r"\s+(?:мне\s+|нам\s+)?(?:немного\s+|мягкий\s+)?"
    r"(?:снег(?:опад|а)?|новогодн(?:ее настроение|юю атмосферу))\b", re.I)


class Card(str):
    def __new__(cls, text, data):
        result = super().__new__(cls, text)
        result.rich_cards = [data]
        return result


def snow(source, key=None, duration=None):
    if duration is None and source != "request":
        duration = 90
    return Card("Снег в приложении.", {"type": "atmosphere_snow", "source": source,
                "event_id": key or str(uuid4()), "expires_at": int(time.time()) + 90, "duration": duration})


def setup(api):
    settings = api.store("config.json", {})
    binding = api.store("calendar.json", {})
    delivered = api.store("delivered.json", {})

    def config():
        raw = settings.load()
        return {"allow_context": isinstance(raw, dict) and raw.get("allow_context") is True}

    api.provide("config:atmosphere", config)

    @api.directive("snow", r"^@snow(?:[ \t]+(track|[1-9][0-9]{0,4}))?[ \t]*$",
                   "По просьбе создать новогоднее настроение или включить снег добавь @snow отдельной строкой. "
                   "Прямая просьба без срока — @snow до ручного выключения. Таймер: @snow 300 (секунды). "
                   "На время трека — @snow track, можно вместе с @musicplayer. "
                   "Без прямой просьбы ориентируйся на настройку эффектов по контексту.",
                   with_request=True)
    def snow_directive(matches, request):
        explicit = SNOW_REQUEST.search(request.strip())
        if explicit or config()["allow_context"]:
            value = matches[0]
            duration = int(value) if value.isdigit() else value or None
            return snow("request" if explicit else "context", duration=duration)

    @api.context
    def seasonal_context(question):
        if config()["allow_context"] and api.now().month in (12, 1) and re.search(
                r"новогод|нов(?:ый|ым) год|рождеств", question, re.I):
            return "Владелец разрешил эффекты по контексту. Если уместно, добавь @snow к праздничному ответу."

    @api.directive("postcard", r"^@postcard[ \t]+([^\n]+)$",
                   "По просьбе создать открытку добавь @postcard [тема] и текст одной строкой. "
                   "Выбирай [birthday] для дня рождения, [new_year] для Нового года, "
                   "[neutral] для благодарности и других поводов. Учитывай пожелание владельца. "
                   "В обычном тексте скажи, что открытка готова.")
    def postcard(matches):
        raw = matches[0].strip()
        prefix = re.match(r"^\[(neutral|birthday|new_year)\](?:\s+|$)", raw)
        theme = prefix[1] if prefix else "neutral"
        message = (raw[prefix.end():] if prefix else raw)[:1200]
        if message:
            return Card(message, {"type": "greeting_postcard", "text": message, "theme": theme})

    @api.command("atmosphere", "снег или привязка к календарю: /atmosphere snow | calendar ID | calendar off")
    def command(args):
        words = args.strip().split()
        if words == ["snow"]:
            return snow("request")
        if words == ["calendar", "off"]:
            binding.save({})
            return "Запуск снега по календарю отключён."
        if len(words) == 2 and words[0] == "calendar" and re.fullmatch(r"[1-9]\d{0,8}", words[1]):
            binding.save({"event": int(words[1])})
            return f"Снег привязан к началу события #{words[1]}."
        return "Включить снег: /atmosphere snow. Для события со временем: /atmosphere calendar ID (номер из /calendar)."

    @api.every(30, "calendar_snow")
    def calendar_snow():
        event_id = binding.load().get("event")
        if not event_id:
            return
        now = api.now()
        events = api.call("calendar.events", date_from=now.date(), date_to=now.date(), include_hidden=True,
                          limit=5000, default=[])
        for event in events:
            if event["id"] != event_id or event.get("all_day"):
                continue
            start = dt.datetime.fromisoformat(event["occ_start"])
            key = f"calendar:{event_id}:{start.isoformat()}"
            if 0 <= (now.replace(tzinfo=None) - start).total_seconds() < 90 and delivered.load().get("key") != key:
                api.report(snow("calendar", key), "", "")
                delivered.save({"key": key})

"""Заметки владельца и короткие рабочие записи по тегам.

Заметка: теги, 1–2 строки текста, достоверность (проверено / из чтения кода / гипотеза), дата.
Запись: /note теги | текст | достоверность, либо директивой модели @note (см. ядро) — владелец видит
только короткое «Записал №N». Поиск: инструмент note_find <тег ...> (только чтение, для модели) и
/notes [тег]. Связи — через общие теги (в результате поиска: «связано через тег …»), без графа.
Устаревшая заметка (старше STALE_DAYS или отмеченная /noteold N) помечается «устарела» и идёт в конец.
Полные заметки с заголовком и многострочным текстом используют то же хранилище
data/modules/notes/notes.json и доступны из приложения. Сети нет.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import threading
from functools import wraps
from collections import Counter
from pathlib import Path
import time

MAX_TEXT = 300
MAX_BODY = 20000
MAX_TAGS = 6
MAX_TAG = 30
MAX_ITEMS = 1000
STALE_DAYS = 90
FIND_LIMIT = 8
CTX_TAGS = 25

TRUST = {
    "проверено": "проверено", "проверена": "проверено", "запуск": "проверено", "запуском": "проверено",
    "из чтения кода": "из чтения кода", "чтение кода": "из чтения кода", "код": "из чтения кода",
    "из кода": "из чтения кода", "статика": "из чтения кода",
    "гипотеза": "гипотеза", "предположение": "гипотеза",
}
DEFAULT_TRUST = "гипотеза"  # Default to the most cautious trust level when unspecified
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def clean(s: str, limit: int) -> str:
    return " ".join(_CTRL_RE.sub(" ", s).split())[:limit].strip()


def norm_tag(s: str) -> str:
    s = re.sub(r"[^\w-]+", "", s.casefold().lstrip("#"))
    return s[:MAX_TAG]


def parse_tags(s: str) -> list[str]:
    tags = []
    for t in re.split(r"[,\s]+", s):
        t = norm_tag(t)
        if t and t not in tags:
            tags.append(t)
    return tags[:MAX_TAGS]


def norm_trust(s: str) -> str | None:
    s = clean(s, 40).casefold()
    return DEFAULT_TRUST if not s else TRUST.get(s)


def parse_add(args: str):
    """«теги | текст | достоверность» → (теги, текст, достоверность) или строка-ошибка."""
    parts = [p.strip() for p in args.split("|")]
    if len(parts) < 2:
        return "Формат: /note теги | текст | проверено / из чтения кода / гипотеза"
    tags = parse_tags(parts[0])
    text = clean(parts[1], MAX_TEXT)
    if not tags or not text:
        return "Нужны хотя бы один тег и текст: /note windows, git | os.replace падает при чтении | проверено"
    trust = norm_trust(parts[2]) if len(parts) > 2 else DEFAULT_TRUST
    if trust is None:
        return "Достоверность: проверено, из чтения кода или гипотеза."
    return tags, text, trust


def load_state(path) -> dict:
    p = Path(path)
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(st, dict) or not isinstance(st.get("items"), list):
            raise ValueError("wrong shape")
    except FileNotFoundError:
        return {"next": 1, "items": []}
    except (OSError, ValueError) as e:
        try:
            bad = p.with_name(p.name + ".bad")
            if not bad.exists() and p.exists():
                bad.write_bytes(p.read_bytes())
            with p.with_name("load_errors.log").open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {p.name}: {type(e).__name__}; начато с пустого\n")
        except OSError:
            pass
        return {"next": 1, "items": []}
    st.setdefault("next", max((i.get("id", 0) for i in st["items"] if isinstance(i, dict)), default=0) + 1)
    return st


def save_state(path, st: dict):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def fmt(iso: str) -> str:
    return dt.date.fromisoformat(iso).strftime("%d.%m.%Y")


def is_stale(i: dict, today: dt.date) -> bool:
    return bool(i.get("stale")) or (today - dt.date.fromisoformat(i["date"])).days > STALE_DAYS


def line(i: dict, today: dt.date) -> str:
    mark = " ⚠ устарела" if is_stale(i, today) else ""
    tags = " ".join("#" + t for t in i["tags"])
    preview = clean(i["text"], MAX_TEXT)
    if len(i["text"]) > MAX_TEXT:
        preview += "…"
    return f"№{i['id']} {tags} — {preview} [{i['trust']}, {fmt(i['date'])}]{mark}"


def find(st: dict, tags: list[str], today: dt.date, limit: int = FIND_LIMIT) -> list:
    """Заметки, у которых есть хоть один из тегов: больше общих тегов — выше, устаревшие — в конец."""
    want = set(tags)
    hits = [(len(want & set(i["tags"])), i) for i in st["items"] if want & set(i["tags"])]
    # Active before outdated, more shared tags first, newer first
    hits.sort(key=lambda h: (is_stale(h[1], today), -h[0], -h[1]["id"]))
    return [i for _, i in hits[:limit]]


def related_tags(found: list, tags: list[str]) -> list[str]:
    """Другие теги найденных заметок — связи через общие теги."""
    c = Counter(t for i in found for t in i["tags"] if t not in tags)
    return [t for t, _ in c.most_common(5)]


def search_text(st: dict, query: str, today: dt.date) -> str:
    tags = parse_tags(query)
    if not tags:
        return "Нужен тег: note_find windows"
    found = find(st, tags, today)
    if not found:
        known = ", ".join(top_tags(st)) or "заметок пока нет"
        return f"По тегам {', '.join(tags)} заметок нет. Известные теги: {known}."
    out = [line(i, today) for i in found]
    rel = related_tags(found, tags)
    if rel:
        out.append("Связано через теги: " + ", ".join(rel))
    return "\n".join(out)


def top_tags(st: dict, n: int = CTX_TAGS) -> list[str]:
    return [t for t, _ in Counter(t for i in st["items"] for t in i["tags"]).most_common(n)]


def setup(api):
    path = api.data_dir / "notes.json"
    settings = api.store("config.json", {})
    lock = threading.RLock()

    def config():
        return {"ai_write": settings.load().get("ai_write", True) is True}

    api.provide("config:notes", config)

    def writing(fn):
        @wraps(fn)
        def guarded(*args, **kwargs):
            with lock:
                return fn(*args, **kwargs)
        return guarded

    def ai_write(fn):
        @wraps(fn)
        def guarded(matches):
            if not config()["ai_write"]:
                return ["Изменение заметок через ИИ выключено."]
            return fn(matches)
        return guarded

    def today():
        return dt.date.today()

    def view(item):
        return {**item, "title": item.get("title") or clean(item["text"], 80),
                "revision": item.get("revision", 0), "artifact_ids": item.get("artifact_ids", []),
                "related_note_ids": item.get("related_note_ids", []),
                "project_ids": item.get("project_ids", []),
                "decision_ids": item.get("decision_ids", [])}

    @writing
    def remove_note(note_id, revision):
        state = load_state(path)
        item = next((i for i in state["items"] if i["id"] == note_id), None)
        if item is None or view(item)["revision"] != revision:
            raise ValueError("Заметка изменилась или уже удалена. Откройте список заново.")
        state["items"].remove(item)
        for other in state["items"]:
            links = other.get("related_note_ids", [])
            if note_id in links:
                other["related_note_ids"] = [i for i in links if i != note_id]
                other["revision"] = view(other)["revision"] + 1
        save_state(path, state)
        return f"Удалил №{note_id}."

    def request_delete(note_id, revision):
        item = next((i for i in load_state(path)["items"] if i["id"] == note_id), None)
        if item is None:
            return {"error": "not_found"}
        if type(revision) is not int or view(item)["revision"] != revision:
            return {"error": "revision_conflict"}
        description = f"удалить без возможности восстановления заметку №{note_id} «{view(item)['title']}»"
        outcome = api.submit("delete", 2, description,
                             lambda: remove_note(note_id, revision), external=True, terse=True)
        if outcome.pending_id is None:
            return {"error": "confirmation_unavailable", "text": outcome.text}
        return {"action_id": str(outcome.pending_id), "text": outcome.text}

    @writing
    def save_note(note_id, payload):
        st = load_state(path)
        item = next((i for i in st["items"] if i["id"] == note_id), None)
        if note_id is not None and item is None:
            return {"error": "not_found"}
        if item and ("project_ids" in payload or "decision_ids" in payload):
            payload = {"title": view(item)["title"], "text": item["text"],
                       "tags": ", ".join(item["tags"]), **payload}
        title, text, tags = (payload.get(key) for key in ("title", "text", "tags"))
        if not isinstance(title, str) or not clean(title, 121) or len(title.strip()) > 120:
            return {"error": "invalid_value", "field": "title"}
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_BODY:
            return {"error": "invalid_value", "field": "text"}
        if isinstance(tags, list) and all(isinstance(t, str) for t in tags):
            tags = ",".join(tags)
        if not isinstance(tags, str) or len(tags) > 300:
            return {"error": "invalid_value", "field": "tags"}
        related = payload.get("related_note_ids", [])
        if (not isinstance(related, list) or len(related) > 50
                or any(type(i) is not int or i == note_id for i in related)):
            return {"error": "invalid_value"}
        if not set(related).issubset(i["id"] for i in st["items"]):
            return {"error": "related_note_not_found"}
        if "project_ids" in payload or "decision_ids" in payload:
            projects = {p["id"]: p for p in (api.provided("workspace.projects") or [])}
            ids = payload.get("project_ids", (item or {}).get("project_ids", []))
            if not isinstance(ids, list) or not all(isinstance(i, str) and i in projects for i in ids):
                return {"error": "project_not_found"}
            decisions = {d["id"] for i in ids for d in projects[i].get("open_decisions", [])}
            selected = payload.get("decision_ids", [i for i in (item or {}).get("decision_ids", []) if i in decisions])
            if not isinstance(selected, list) or not all(isinstance(i, str) and i in decisions for i in selected):
                return {"error": "decision_not_found"}
        if item is None:
            if len(st["items"]) >= MAX_ITEMS:
                return {"error": "notes_limit"}
            item = {"id": st["next"], "date": today().isoformat(), "trust": DEFAULT_TRUST}
            st["next"] += 1
            st["items"].append(item)
        elif type(payload.get("revision")) is not int or payload["revision"] != view(item)["revision"]:
            return {"error": "revision_conflict"}
        item.update(title=clean(title, 120), text=text.strip(), tags=parse_tags(tags),
                    revision=item.get("revision", 0) + 1)
        if "artifact_ids" in payload:
            item["artifact_ids"] = list(dict.fromkeys(payload["artifact_ids"]))
        if "related_note_ids" in payload:
            item["related_note_ids"] = list(dict.fromkeys(related))
        if "project_ids" in payload or "decision_ids" in payload:
            item.update(project_ids=list(dict.fromkeys(ids)), decision_ids=list(dict.fromkeys(selected)))
        save_state(path, st)
        return view(item)

    if hasattr(api, "expose"):
        api.expose("notes.list", lambda: [view(i) for i in reversed(load_state(path)["items"])])
        def get_note(note_id):
            return next((view(i) for i in load_state(path)["items"] if i["id"] == note_id), None)
        api.expose("notes.get", get_note)
        api.expose("notes.save", save_note)
        api.expose("notes.request_delete", request_delete)

    @api.command("note", "заметка: /note теги | текст | проверено / из чтения кода / гипотеза")
    @writing
    def note(args):
        res = parse_add(args)
        if isinstance(res, str):
            return res
        tags, text, trust = res
        st = load_state(path)
        if len(st["items"]) >= MAX_ITEMS:
            return f"В хранилище уже {MAX_ITEMS} заметок. Убери лишние: /unnote N"
        for i in st["items"]:
            if i["text"].casefold() == text.casefold() and set(i["tags"]) == set(tags):
                return f"Уже есть №{i['id']}."
        it = {"id": st["next"], "tags": tags, "text": text, "trust": trust, "date": today().isoformat()}
        st["next"] += 1
        st["items"].append(it)
        save_state(path, st)
        return f"Записал №{it['id']}."

    @api.command("notes", "заметки по тегу: /notes [тег]")
    def notes(args):
        st = load_state(path)
        if not st["items"]:
            return "Заметок нет. Добавить: /note теги | текст | достоверность"
        if not args.strip():
            return "Теги: " + ", ".join(top_tags(st, 40)) + "\nПоиск: /notes тег"
        return search_text(st, args, today())

    def _find_item(args, st):
        a = args.strip().lstrip("№#")
        return next((i for i in st["items"] if a.isdigit() and i["id"] == int(a)), None)

    @api.command("noteshow", "показать карточку заметки: /noteshow N")
    def noteshow(args):
        item = _find_item(args, load_state(path))
        if not item:
            return "Заметка не найдена."

        class NoteCard(str):
            rich_cards = [{"type": "note", **view(item)}]

        projects = ", ".join(item.get("project_ids", []))
        return NoteCard(f"Заметка №{item['id']} · {view(item)['title']}\n\n{item['text']}"
                        + (f"\nПроекты: {projects}" if projects else ""))

    @api.command("projectnotes", "заметки проекта: /projectnotes ID [add|link|unlink]")
    def projectnotes(args):
        project_id, _, rest = args.strip().partition(" ")
        project = next((p for p in (api.provided("workspace.projects") or []) if p["id"] == project_id), None)
        if project is None:
            return "Укажите ID проекта: /projectnotes ID"
        prefix = f"/projectnotes {project_id}"
        action, _, value = rest.strip().partition(" ")
        items = load_state(path)["items"]
        if not action:
            buttons = [(f"/noteshow {i['id']}", view(i)["title"]) for i in items
                       if project_id in i.get("project_ids", [])]
            return api.buttons(f"Связанные заметки · {project['name']} ({len(buttons)})",
                               buttons + [(prefix + " add", "Создать заметку"), (prefix + " link", "Привязать существующую")])
        if action == "add":
            payload = parse_fields(value)
            if not payload:
                return f"{prefix} add заголовок | текст | теги"
            result = save_note(None, {**payload, "project_ids": [project_id]})
        elif action in ("link", "unlink"):
            if not value:
                candidates = [i for i in items if (project_id in i.get("project_ids", [])) == (action == "unlink")]
                return api.buttons(f"Выберите заметку или введите {prefix} {action} №",
                                   [(f"{prefix} {action} {i['id']}", view(i)["title"]) for i in candidates[-10:]])
            number, _, decision = value.partition(" ")
            item = _find_item(number, {"items": items})
            if not item:
                return "Заметка не найдена."
            ids = [p for p in item.get("project_ids", []) if p != project_id]
            payload = {"project_ids": ids, "revision": view(item)["revision"]}
            if action == "link":
                ids.append(project_id)
                if decision:
                    if decision not in [d["id"] for d in project["open_decisions"]]:
                        return "Решение проекта не найдено."
                    payload["decision_ids"] = [*item.get("decision_ids", []), decision]
            result = save_note(item["id"], payload)
        else:
            return f"{prefix} add · link № [ID решения] · unlink №"
        return noteshow(str(result["id"])) if "id" in result else "Не удалось сохранить заметку. Обновите карточку."

    def parse_fields(args):
        if args.lstrip().startswith("{"):
            try:
                payload = json.loads(args)
            except ValueError:
                return None
            return ({key: payload[key] for key in ("title", "text", "tags", "revision") if key in payload}
                    if isinstance(payload, dict) else None)
        parts = [part.strip() for part in args.split("|", 2)]
        return dict(zip(("title", "text", "tags"), parts)) if len(parts) == 3 else None

    @api.command("noteedit", "изменить заметку: /noteedit N | заголовок | текст | теги")
    def noteedit(args):
        note_id, _, fields = args.partition("|")
        payload = parse_fields(fields)
        if payload is None:
            return "Формат: /noteedit N | заголовок | текст | теги"
        item = _find_item(note_id, load_state(path))
        if not item:
            return "Заметка не найдена."
        if not {"title", "text", "tags"}.intersection(payload):
            return "Укажите, что изменить в заметке: заголовок, текст или теги."
        current = view(item)
        payload = {key: payload.get(key, current[key]) for key in ("title", "text", "tags", "revision")}
        result = save_note(item["id"], payload)
        if "error" not in result:
            return noteshow(str(item["id"]))
        if result["error"] == "revision_conflict":
            return f"Заметка №{item['id']} уже изменилась. Прочитайте её заново и повторите правку."
        return {
            "title": "Укажите заголовок заметки длиной от 1 до 120 символов.",
            "text": f"Укажите текст заметки длиной от 1 до {MAX_BODY} символов.",
            "tags": "Передайте теги строкой или списком строк общей длиной до 300 символов.",
        }.get(result.get("field"), "Заметка не найдена. Обновите список.")

    @api.command("noteadd", "создать заметку: /noteadd заголовок | текст | теги")
    def noteadd(args):
        payload = parse_fields(args)
        if payload is None:
            return "Формат: /noteadd заголовок | текст | теги"
        result = save_note(None, payload)
        return "Не удалось создать заметку." if "error" in result else noteshow(str(result["id"]))

    @api.command("noteold", "пометить заметку устаревшей: /noteold N")
    @writing
    def noteold(args):
        st = load_state(path)
        it = _find_item(args, st)
        if not it:
            return "Номер из /notes тег: /noteold 3"
        it["stale"] = True
        it["revision"] = view(it)["revision"] + 1
        save_state(path, st)
        return f"Пометил устаревшей №{it['id']}."

    @api.command("unnote", "удалить заметку: /unnote N")
    def unnote(args):
        it = _find_item(args, load_state(path))
        if not it:
            return "Номер из /notes тег: /unnote 3"
        result = request_delete(it["id"], view(it)["revision"])
        return result.get("text", "Заметка изменилась. Откройте её заново.")

    @api.tool("note_find", "поиск заметок по тегам, заголовку или фрагменту текста: note_find запрос")
    def note_find(args):
        state = load_state(path)
        query = args.strip().casefold()
        if query and not find(state, parse_tags(args), today()):
            matches = [item for item in reversed(state["items"])
                       if query in view(item)["title"].casefold() or query in item["text"].casefold()]
            if matches:
                return "\n".join(f"{line(item, today())} · {view(item)['title']}"
                                 for item in matches[:FIND_LIMIT])
        return search_text(state, args, today())

    @api.tool("note_read", "прочитать полный текст заметки по номеру: note_read N", read_only=True)
    def note_read(args):
        item = _find_item(args, load_state(path))
        return json.dumps(view(item), ensure_ascii=False) if item else "Заметка не найдена."

    @api.context
    def ctx(question):
        st = load_state(path)
        if not st["items"]:
            return None
        words = set(re.findall(r"[\w-]+", question.casefold()))
        if not (words & set(top_tags(st, 200)) or re.search(r"заметк|похож\w* проблем|уже (?:было|встречал)", question, re.I)):
            return None
        return ("Заметки по тегам (под-память; искать инструментом note_find <тег>, перед тем как разбирать "
                "похожую проблему). Известные теги: " + ", ".join(top_tags(st)) +
                ". Устаревшие заметки не считай фактом.")

    if hasattr(api, "directive"):
        @api.directive("noteadd", r"^@noteadd[ \t]+([^\n]+)$",
                       'По просьбе владельца создать заметку: @noteadd {"title":"…","text":"…","tags":"тег1, тег2"}. '
                       "Переносы строк передавай как \\n в JSON.")
        @ai_write
        def add_directive(matches):
            result = noteadd(matches[0])
            return result if hasattr(result, "rich_cards") else [result]

        @api.directive("noteshow", r"^@noteshow[ \t]+([0-9]+)[ \t]*$",
                       "Чтобы показать владельцу карточку заметки, добавь отдельную строку @noteshow N.")
        def show_directive(matches):
            result = noteshow(matches[0])
            return result if hasattr(result, "rich_cards") else [result]

        @api.directive("noteedit", r"^@noteedit[ \t]+([^\n]+)$",
                       'По явной просьбе владельца изменить заметку: @noteedit N | {"title":"…","text":"…","tags":["тег"],"revision":0}. '
                       "Сначала найди номер через note_find и прочитай заметку через note_read. "
                       "Передай прочитанную revision и только изменяемые поля. Поле text заменяет весь текст.")
        @ai_write
        def edit_directive(matches):
            result = noteedit(matches[0])
            return result if hasattr(result, "rich_cards") else [result]

        @api.directive(
            "note",
            r"^@note[ \t]+(\S[^\n]*?)[ \t]*$",
            """## Заметки
Короткий вывод по работе (причина бага, подвох, решение), который пригодится при похожей проблеме, — в конец
ответа строку (до 2 за ответ)
@note теги через запятую | 1–2 строки | проверено / из чтения кода / гипотеза
(«проверено» — только если проверено запуском; прочитал код — «из чтения кода»; иначе «гипотеза»). Это не
профиль и не @remember. Владелец увидит короткое «записал». Перед разбором похожей проблемы поищи
инструментом note_find <тег> (если инструменты доступны); устаревшие заметки не считай фактом.""",
        )
        @ai_write
        def note_directive(matches):
            notes = []
            for args in matches[:2]:
                out = api.run_command("note", args)
                if out:
                    notes.append(str(out))
            return notes

"""Model-selected public data, rendered from verified response bytes without another model call."""
from __future__ import annotations

import csv
import io
import json
import math
import operator
import time
from datetime import datetime, timezone

from . import interactive_cards as cards
from .gateway import Blocked
from .modsystem import ConfirmText
from .modsystem.api import module_ui_language
from .permissions import Level, PublicRead

HELP = """график, динамика, цены, котировки, курс, погода, таблица, chart, prices, public API JSON/CSV.
Для фактических рядов предпочитай public_data вместо web, если известен публичный HTTPS API без ключа.
Один вызов на строке: @use public_data {"url":"https://example.org/data","title":"Показания","fields":{"Время":"timestamp","Значение":"value"},"view":"line","time":"s","sort":"asc","limit":24}
fields: 1–4 подписи → пути к полям через точку или индексы с нуля. Первый столбец — ось X.
Для массива строк или свечей в корне НЕ добавляй path. Для вложенного массива path задаёт путь к нему.
format: json (по умолчанию) или csv с заголовком. Для параллельных массивов объекта columns:true.
view: table, line или bar. Для Unix времени обязательно укажи секунды → "time":"s", миллисекунды → "time":"ms".
Для готовых строк дат и других подписей опусти time.
Опции: where по исходным полям, например {"value":{"gte":0},"region":"EU"}, sort:asc/desc по первому полю,
limit: последние 1–24 строки после сортировки. Без секретов и личных данных. С разрешения владельца
сервер сам построит карточку. Не придумывай URL, данные или результат.
Для закрепления добавь "compact":{"icon":"chart","title":"BTC","detail":"${last_2} · {change_pct_2}"}.
Короткое название до 24 символов, без эмодзи. В detail до 80 символов, значения только через поля:
{first_N}, {last_N} — первая и последняя показанные строки, N — номер столбца с 1 в fields.
{change_pct_N} — изменение между ними со знаком и %, для тренда используй sort:asc.
Для прогноза выбирай первую нужную строку, не выдавай последнюю за текущую. Иконки: """ + ", ".join(cards.COMPACT_ICONS)

OPS = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}


class DataError(ValueError):
    pass


class DataResult(str):
    def __new__(cls, card):
        result = super().__new__(cls, card["fallback"])
        result.rich_cards = [card]
        return result


def require(ok, message):
    if not ok:
        raise DataError(message)


def short(value, limit=80):
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() and bool(value.strip())


def plan(args):
    require(len(args) <= 4096, "Слишком длинное описание запроса.")
    try:
        spec = json.loads(args)
    except (ValueError, RecursionError):
        raise DataError("Нужен один JSON-объект с url, title и fields.") from None
    require(isinstance(spec, dict) and set(spec) <= {
        "url", "title", "format", "path", "fields", "view", "limit", "sort", "time", "where", "columns", "compact"
    }, "Неизвестные параметры public_data.")
    require(isinstance(spec.get("url"), str) and short(spec.get("title"), 120), "Укажи url и title.")
    fields = spec.get("fields")
    require(isinstance(fields, dict) and 1 <= len(fields) <= 4 and
            all(short(k, 64) and (short(v) or type(v) is int and 0 <= v < 10000)
                for k, v in fields.items()), "Нужно 1–4 поля: подпись → путь.")
    spec["fields"] = {key: str(value) for key, value in fields.items()}
    if "compact" in spec:
        slots = {f"{kind}_{i}" for i in range(1, len(fields)+1) for kind in ("first", "last", "change_pct")}
        try:
            cards.validate_compact(spec["compact"], slots)
        except cards.InvalidCard as exc:
            raise DataError(str(exc)) from None
    view = spec.get("view", "table")
    require(view in ("table", "line", "bar") and (view == "table" or len(fields) >= 2),
            "Для line/bar нужны подписи и хотя бы один числовой ряд.")
    limit = spec.get("limit", 24)
    require(type(limit) is int and (2 if view == "line" else 1) <= limit <= 24, "Проверь limit (до 24).")
    require(spec.get("sort") in (None, "asc", "desc") and spec.get("time") in (None, "s", "ms"),
            "Допустимы sort:asc/desc и time:s/ms.")
    require(spec.get("format", "json") in ("json", "csv") and type(spec.get("columns", False)) is bool
            and ("path" not in spec or short(spec["path"], 160))
            and not (spec.get("format") == "csv" and ("path" in spec or spec.get("columns"))),
            "Проверь format. path и columns доступны для JSON.")
    where = spec.get("where", {})
    require(isinstance(where, dict) and len(where) <= 8, "where должен содержать до 8 условий.")
    for key, value in where.items():
        require(short(key), "Нужен путь фильтра.")
        if isinstance(value, dict):
            require(value and value.keys() <= OPS.keys() and all(type(n) in (float, int) and
                    abs(n) <= 1e15 for n in value.values()), "Сравнения gt/gte/lt/lte требуют чисел.")
        else:
            require(short(value) or type(value) is bool or
                    (type(value) in (int, float) and abs(value) <= 1e15), "Нужно скалярное значение фильтра.")
    return spec


def pick(row, path):
    if isinstance(row, dict) and path in row:
        return row[path]
    for key in path.split("."):
        if isinstance(row, dict) and key in row:
            row = row[key]
        elif isinstance(row, list) and key.isascii() and key.isdigit() and int(key) < len(row):
            row = row[int(key)]
        else:
            raise DataError(f"В ответе нет поля {path}.")
    return row


def rows(spec, body):
    text = body.decode("utf-8-sig")
    if spec.get("format") == "csv":
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        names = reader.fieldnames or []
        require(names and len(set(names)) == len(names) and all(names), "Нужна строка уникальных заголовков CSV.")
        for row in reader:
            require(None not in row and None not in row.values(), "Строка CSV не соответствует заголовку.")
            yield row
        return
    data = json.loads(text)
    if "path" in spec:
        data = pick(data, spec["path"])
    if spec.get("columns"):
        keys = set(spec["fields"].values()) | set(spec.get("where", {}))
        arrays = {key: pick(data, key) for key in keys}
        require(all(isinstance(a, list) for a in arrays.values()) and len({len(a) for a in arrays.values()}) == 1,
                "Ожидались массивы одинаковой длины.")
        for values in zip(*arrays.values()):
            yield dict(zip(arrays, values))
    else:
        require(isinstance(data, (list, dict)), "Нужен массив или объект JSON.")
        yield from data if isinstance(data, list) else [data]


def number(value):
    try:
        if type(value) is not bool:
            n = float(value)
            if math.isfinite(n):
                return n
    except (ValueError, TypeError, OverflowError):
        pass
    raise DataError("Ожидалось конечное число. Проверь поля и пропуски в данных.")


def matches(row, where):
    for key, expected in where.items():
        value = pick(row, key)
        if isinstance(expected, dict):
            if not all(OPS[op](number(value), bound) for op, bound in expected.items()):
                return False
        elif type(expected) in (int, float):
            if number(value) != expected:
                return False
        elif type(value) is not type(expected) or value != expected:
            return False
    return True


def select(spec, body):
    selected = []
    try:
        for index, row in enumerate(rows(spec, body)):
            require(index < 10000, "Больше 10 000 строк. Сузь запрос.")
            if matches(row, spec.get("where", {})):
                values = [pick(row, path) for path in spec["fields"].values()]
                require(all(type(v) in (str, int, float) for v in values), "Нужны строки или числа без пропусков.")
                selected.append(values)
        require(selected, "Подходящих строк нет.")
        if spec.get("sort"):
            try:
                keys = [number(row[0]) for row in selected]
            except DataError:
                require(all(isinstance(row[0], str) for row in selected), "Несовместимые значения для сортировки.")
                keys = [row[0] for row in selected]
            selected = [row for _, row in sorted(zip(keys, selected), key=lambda pair: pair[0],
                                                 reverse=spec["sort"] == "desc")]
        selected = selected[-spec.get("limit", 24):]
        for row in selected:
            if spec.get("time"):
                stamp = number(row[0]) / (1000 if spec["time"] == "ms" else 1)
                row[0] = datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            if spec.get("view", "table") != "table":
                row[0] = str(row[0])
                row[1:] = map(number, row[1:])
        return selected
    except DataError:
        raise
    except (csv.Error, ValueError, RecursionError, OverflowError, OSError):
        raise DataError("Не удалось прочитать ответ. Проверь формат UTF-8, структуру и время.") from None


def compact_values(data):
    values = {}
    for i, (first, last) in enumerate(zip(data[0], data[-1]), 1):
        for key, value in (("first", first), ("last", last)):
            values[f"{key}_{i}"] = int(value) if isinstance(value, float) and value.is_integer() else value
        change = "—"
        if len(data) > 1:
            try:
                start, end = number(first), number(last)
                if start:
                    pct = (end - start) / abs(start) * 100
                    if math.isfinite(pct):
                        change = f"{pct:+.2f}%"
            except DataError:
                pass  # Text columns have no numeric change.
        values[f"change_pct_{i}"] = change
    return values


def render(spec, body, host, language):
    data = select(spec, body)
    names = list(spec["fields"])
    view = spec.get("view", "table")
    en = language == "en"
    source = ("Source: " if en else "Источник: ") + host
    nodes = {}
    if view != "table":
        require(view != "line" or len(data) >= 2, "Для линии нужно хотя бы две точки.")
        series = [dict(label=name, values=[row[i] for row in data]) for i, name in enumerate(names[1:], 1)]
        chart = dict(type="chart", kind=view, title=spec["title"], labels=[r[0] for r in data], series=series)
        nodes["plot"] = {"text": source, "blocks": [chart], "items": [
            dict(id="table", label="Table" if en else "Таблица", to="page0")]}
    for page, offset in enumerate(range(0, len(data), 12)):
        items = []
        if page:
            items.append(dict(id="prev", label="Previous" if en else "Назад", to="page0"))
        if offset + 12 < len(data):
            items.append(dict(id="next", label="Next" if en else "Далее", to="page1"))
        if view != "table":
            items.append(dict(id="plot", label="Chart" if en else "К графику", to="plot"))
        nodes[f"page{page}"] = {
            "text": source + (f" · {page + 1}/2" if len(data) > 12 else ""),
            "blocks": [dict(type="table", columns=names, rows=data[offset:offset+12])],
            "items": items,
        }
    program = dict(version=1, title=spec["title"], layout="list", start=next(iter(nodes)), nodes=nodes)
    try:
        state = cards.initial_state(program)
    except cards.InvalidCard as exc:
        raise DataError(f"Данные не помещаются в карточку: {exc}") from None
    if "compact" in spec:
        state["data_compact"] = cards.compact_view(spec["compact"], compact_values(data))
    if "url" in spec:
        # Only the trusted renderer can attach a refresh recipe. Never project
        # query values or allow a card program to supply a new destination.
        state["public_read"] = dict(spec=spec, language=language)
        state["updated_at"] = int(time.time())
    return DataResult(cards.AuthoredCard(state, language))


def read_action(spec, gateway, language):
    target = gateway.public_target(spec["url"])

    def download():
        return render(spec, gateway.public_get(spec["url"]), target.hostname, language)

    en = language == "en"
    description = ("Fetch public data for" if en else "Получить публичные данные для карточки")
    description += f" «{spec['title']}»\nGET {spec['url']}"
    action = PublicRead("public_data.get", Level.ASK, description, download,
                        external=True, terse=True, url=spec["url"], title=spec["title"])
    if action.scope:
        # Older clients render description verbatim beside their generic Always button.
        action.description += ("\nAlways in the app allows new values for the same query parameters."
                               if en else "\n«Всегда» в приложении разрешает менять значения этих параметров.")
    return action


def request(args, gateway, permissions):
    try:
        action = read_action(plan(args), gateway, module_ui_language.get())
    except Blocked:
        return "ошибка: нужен публичный адрес HTTPS без авторизации, секретов и личных данных."
    except DataError as exc:
        return f"ошибка: {exc}"
    outcome = permissions.submit(action)
    if outcome.pending_id is not None:
        return ConfirmText(outcome.text, outcome.pending_id, "Fetch" if module_ui_language.get() == "en" else "Получить")
    return outcome.text

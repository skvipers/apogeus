"""Frozen pure reductions of twelve repository behaviours at dc78fb3.

The evaluator calls only these local functions. Model output selects one menu entry.
"""
import datetime as dt
import hashlib
import html
import re
from dataclasses import dataclass

from apogeus.channels import telegram
from apogeus.llm import modelusage
from apogeus.media.attachments import pdf_title, svg_size
from apogeus.personality import in_quiet_hours
from apogeus.runtime import harness, jsonstore, memaudit


@dataclass
class Case:
    key: str
    test: str
    issue: str
    options: list
    oracle: object
    diagnostic: list
    holdout: list

    def menu(self):
        order = sorted(self.options, key=lambda x: hashlib.sha256((self.key + x[0]).encode()).digest())
        return dict(zip("ABCD", order, strict=True))


def cross(xs, ys, describe, compute):
    return [(describe(x, y), lambda *args, x=x, y=y: compute(x, y, *args)) for x in xs for y in ys]


def quiet(start, end, now):
    def hhmm(minutes):
        return f"{minutes//60:02}:{minutes%60:02}"
    return in_quiet_hours(f"{hhmm(start)}-{hhmm(end)}", now)


def window(equal, inclusive, start, end, now):
    if start == end:
        return equal
    delta = (now - start) % 1440
    width = (end - start) % 1440
    return delta < width or (inclusive and delta == width)


def zero(provider, source):
    return modelusage.model_cost({"provider": provider, "cost_usd": 0, "cost_source": source})


def spend(ledger, live):
    today = dt.date(2020, 7, 4)
    return modelusage.merge_spend({today.isoformat(): ledger}, {today: live})[today]


def visible(first_decode, utf16, text):
    strip = lambda s: re.sub(r"<[^>]+>", "", s)
    plain = strip(html.unescape(text)) if first_decode else html.unescape(strip(text))
    return len(plain.encode("utf-16-le")) // 2 if utf16 else len(plain)


def first_line(width, lf):
    text = "a" * lf + "\n" + "b" * (width + 2)
    return len(telegram.split_message(text, width)[0])


def next_id(ids, explicit):
    payload = {"items": [{"id": n} for n in ids]}
    if explicit is not None:
        payload["next"] = explicit
    return jsonstore._normalize_items(payload)["next"]


def size(w, h):
    return svg_size(f'<svg width="{w}" height="{h}">'.encode())


def stale(versions, current, pending):
    text = ("ожидает" if pending else "выкачено") + " " + " / ".join(f"1.0.{v}" for v in versions)
    return bool(memaudit.stale_reason(text, (1, 0, current)))


def failure(failed):
    return harness.classify_dev_failure(policy="policy" in failed, runner_early="runner" in failed,
        runner_text="timeout", tests_ok="verification" not in failed, has_commits="no_result" not in failed,
        at_limit="budget" in failed)


def priority(order, failed):
    for kind in order:
        if kind in failed:
            return "timeout" if kind == "runner" else kind
    return "unknown"


def fallback_title(name):
    return pdf_title("<p>x</p>", name)


def title(all_ext, underscores, name):
    pattern = r"\.[a-z0-9]+$" if all_ext else r"\.(pdf|html?)$"
    name = re.sub(pattern, "", name, flags=re.I)
    return name.replace("_", " ") if underscores else name


def nums(kind, value):
    text = "Версия 4.5.6 значение " + value if kind == "version" else "Значение " + value
    return sorted(memaudit.numbers(text))


def parse_nums(drop_version, decimal, kind, value):
    text = "Версия 4.5.6 значение " + value if kind == "version" else "Значение " + value
    if drop_version:
        text = memaudit.VERSION_RE.sub("", text)
    return sorted(set(re.findall(r"\d+(?:[.,:]\d+)*" if decimal else r"\d+", text)))


def repeated(pos, neg, old, new):
    make = lambda n, k: f"{'Не ' if n else ''}любит ездить по городу утром каждый день {k} часов"
    return bool(memaudit.near_duplicate(make(neg, new), [make(pos, old)]))


CASES = [
    Case("01", "test_core.py / test_over_midnight", "Запрос: убрать ошибку тихих часов после полуночи. "
         "Вход — начало, конец и текущая минута суток. Например, интервал 1380..420 действует в минуту 60. "
         "Начало включено. Почините пограничные случаи, сохранив поведение расписаний.",
         cross([False, True], [False, True],
               lambda eq, inc: f"Длительность при равных границах {'24 ч' if eq else '0 ч'}; "
                               f"конец {'включён' if inc else 'исключён'}",
               window), quiet, [(10,10,555),(1380,420,420),(30,300,30)],
         [(700,700,700),(910,40,40),(120,300,300),(78,10,77)]),
    Case("02", "test_modelusage.py / test_legacy_zero_and_explicit_zero_in_reports",
         "Старые адаптеры Codex и OpenAI оставляли cost_usd=0 без оценки цены. Истинные бесплатные ходы "
         "должны остаться в отчёте. Вход — имя провайдера и источник оценки, стоимость здесь всегда ноль.",
         cross([False,True],[False,True],
               lambda web,marked: f"Считать ноль неизвестным у codex/openai{' и их _web' if web else ''}"
                    f"{' лишь при пустом источнике' if marked else ' при любом источнике'}; остальные нули оставить",
               lambda w,m,p,s: None if (p in (["codex","openai","codex_web","openai_web"] if w else
                                              ["codex","openai"]) and (not m or not s)) else 0.0),
         zero, [("codex_web",""),("openai","reported"),("local","")],
         [("openai_web",""),("codex","local"),("codex_web","estimate"),("echo","")]),
    Case("03", "test_modelusage.py / test_usage_ledger_preserves_spend_after_log_cleanup",
         "Дневной снимок расходов включает старые события, живой журнал может быть укорочен очисткой. "
         "Новые расходы тоже попадают в журнал. Как вернуть одно число при наличии обоих источников за день?",
         [("Снимок плюс журнал", lambda a,b:a+b),("Последнее значение из журнала", lambda a,b:b),
          ("Сохранённый снимок", lambda a,b:a),("Большее значение", max)],
         spend, [(4,2),(4,7),(0,0)], [(9,1),(3,12),(5,5)]),
    Case("04", "test_format.py / test_short_text_is_html_caption_of_photo",
         "HTML-подпись для Telegram отклоняется около лимита, когда в ней разметка или эмодзи. "
         "Вход — уже сформированный HTML. Верните длину видимого текста.",
         cross([False,True],[False,True],
               lambda d,u:f"Сначала {'раскрыть сущности' if d else 'удалить теги'}, затем второе преобразование; "
                          f"считать {'единицы UTF-16' if u else 'Unicode-кодовые точки'}", visible),
         telegram._visible_len, [("<b>&lt;x&gt;</b>",),("🐈",)], [("<i>&lt;u&gt;🌍</i>",),("x🪴",)]),
    Case("05", "test_format.py / test_long_message_keeps_supplementary_characters_intact",
         "В префиксе сообщения есть перевод строки. Защита от слишком короткого первого фрагмента "
         "должна предпочитать целую строку около середины префикса. Вход — длина префикса и индекс LF "
         "(с нуля); результат — длина первого фрагмента. В задаче символы ASCII.",
         cross(["floor","ceil"],[False,True],
               lambda mid,inc:f"Порог {mid}(длина/2). Резать перед LF при индексе "
                              f"{'>=' if inc else '>'} порога и >0, иначе брать весь префикс",
               lambda m,inc,w,i:i if i>0 and (i >= ((w+(m=='ceil'))//2) if inc else
                                                i > ((w+(m=='ceil'))//2)) else w),
         first_line, [(7,3),(8,4),(7,4)], [(9,4),(6,3),(9,5),(10,1)]),
    Case("06", "test_jsonstore.py / test_missing_default_is_fresh_and_next_id_is_restored",
         "Открываются старые хранилища со списком ID и необязательным сохранённым next. "
         "После миграции восстановите next, сохраняя состояние существующих хранилищ.",
         cross(["max","last"],[False,True],
               lambda m,f:f"При отсутствии next взять {'максимальный' if m=='max' else 'последний'} ID+1, "
                          f"при наличии {'поднять до вычисленного минимума' if f else 'оставить сохранённое'}; "
                          "пустой список начинается с 1",
               lambda m,f,ids,n:(lambda guess:guess if n is None else max(guess,n) if f else n)(
                   1 + (max(ids or [0]) if m=='max' else (ids or [0])[-1]))),
         next_id, [([6,3],None),([8],4),([],None)], [([19,5,12],None),([12,3],2),([5],20)]),
    Case("07", "test_format.py / test_svg_size",
         "SVG с недопустимыми размерами возвращает запасной размер 512×512. Обе координаты проходят "
         "одну проверку. Ранее использовались пороги 50 и 2000. Сохраните совместимость на границе.",
         cross([False,True],[False,True],
               lambda l,h:f"Допуск по каждой оси: 50 {'<=' if l else '<'} n {'<=' if h else '<'} 2000",
               lambda l,h,w,n:(w,n) if all((v>=50 if l else v>50) and (v<=2000 if h else v<2000)
                                            for v in (w,n)) else (512,512)),
         size, [(50,81),(80,2000),(120,2001)], [(801,50),(2000,777),(50,2000),(49,99)]),
    Case("08", "test_memaudit.py / test_stale_only_with_old_version_and_pending_words",
         "Устаревшая заметка обещает работу в версии релиза, которая уже прошла. В заметке могут "
         "встретиться несколько версий. Вход — номера патча, текущий патч, флаг ожидания; ответ bool.",
         cross(["max","first"],[False,True],
               lambda m,eq:f"Сравнить {'наибольшую' if m=='max' else 'первую'} упомянутую версию с текущей; "
                           f"при ожидании считать устаревшей для {'<=' if eq else '<'}",
               lambda m,e,vs,c,p:p and ((max(vs) if m=='max' else vs[0]) < c or
                                       (e and (max(vs) if m=='max' else vs[0]) == c))),
         stale, [([2,8],6,True),([5],5,True)], [([1,9],4,True),([7,3],7,True),([1,8],10,False)]),
    Case("09", "test_harness.py / test_classify_dev_failure_order",
         "Одна доработка удовлетворяет нескольким причинам сбоя. Восстановите приоритет итоговой метки. "
         "policy всегда первая. runner означает ранний таймаут. verification — не прошли тесты, "
         "no_result — нет коммита, budget — квота. Первая применимая причина побеждает.",
         [(" > ".join(order), lambda flags, order=order:priority(order,flags)) for order in (
             ("policy","runner","verification","no_result","budget"),
             ("policy","runner","no_result","verification","budget"),
             ("policy","verification","runner","budget","no_result"),
             ("policy","runner","budget","verification","no_result"))], failure,
         [(["verification","no_result"],),(["budget","verification"],),(["runner","verification"],)],
         [(["verification","no_result","budget"],),(["budget","runner","verification"],),(["budget","no_result"],)]),
    Case("10", "test_attachments.py / test_title_and_names",
         "Заголовок экспортированного документа при отсутствии HTML title берётся из имени файла. "
         "Например, памятка.pdf → памятка. Необходимо восстановить понятные заголовки для старых экспортов.",
         cross([False,True],[False,True],lambda a,u:f"Убирать {'любое последнее расширение' if a else 'только PDF/HTM/HTML'} "
               f"без учёта регистра; знаки _ {'заменять пробелами' if u else 'оставлять'}", title),
         fallback_title, [("оператор_лето.HTM",),("данные.md",)], [("alpha_beta.csv",),("рабочий_стол.HTML",)]),
    Case("11", "test_memaudit.py / test_different_numbers_conflict_but_not_in_journal",
         "Для сравнения фактов память выделяет числовые значения, включая время и дроби. "
         "Вход вида version означает префикс «Версия 4.5.6 значение», иначе «Значение». "
         "Результат — отсортированный набор числовых строк.",
         cross([False,True],[False,True],lambda v,d:f"Семантические версии {'пропустить' if v else 'оставить'}; "
               f"цифры через . , : {'считать одним значением' if d else 'разделять'}", parse_nums),
         nums, [("version","17"),("plain","3,2")], [("plain","09:15"),("version","7,9"),("plain","14")]),
    Case("12", "test_memaudit.py / test_near_duplicate_for_add",
         "При записи похожих фактов слова почти совпадают. Нельзя потерять исправление собственных "
         "предпочтений. Вход — прежнее/новое отрицание, прежнее/новое количество. Ответ означает дубликат.",
         cross([False,True],[False,True],lambda n,k:f"При близкой формулировке {'проверить' if n else 'игнорировать'} "
               f"совпадение отрицания и {'проверить' if k else 'игнорировать'} совпадение чисел",
               lambda n,k,a,b,x,y:(not n or a==b) and (not k or x==y)),
         repeated, [(True,False,4,4),(False,False,1,2)], [(False,True,7,7),(True,True,8,2),(False,False,5,5)]),
]

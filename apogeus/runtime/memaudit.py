"""Аудит памяти: почти-дубликаты, противоречия, записи, устаревшие после выкаченных версий.

Только правила (без модели), только чтение: функции возвращают находки, ничего не меняют.
Применяет находки модуль memaudit — по нажатию владельца. Тот же «почти-дубликат» проверяет
Memory.add(dedupe=True), чтобы @remember не плодил повторы.
"""
from __future__ import annotations

import re

WORD_RE = re.compile(r"[a-zа-яё]{3,}", re.I)
NUM_RE = re.compile(r"\d+(?:[.,:]\d+)*")
VERSION_RE = re.compile(r"\bv?(\d+)\.(\d+)\.(\d+)\b")
NEG = {"не", "нет", "ни", "никогда", "перестал", "перестала", "бросил", "бросила", "отказался", "отказалась"}
STOP = {"это", "того", "чтобы", "когда", "если", "очень", "тоже", "ещё", "уже", "быть", "будет", "можно",
        "просто", "всегда", "который", "которые", "этот", "эта", "этом", "этого", "его", "для", "или",
        "как", "что", "так", "все", "всё", "при", "про", "без", "под", "над", "они", "владелец", "владельца",
        "владельцу"}
# 'Not done yet' phrasing: an entry with this marker and an old version is likely stale
PENDING_WORDS = ("ожидает", "ждёт", "ждет", "в разработке", "планируем", "планируется", "ещё не", "пока нет",
                 "пока не", "не выкачен", "не выкатили", "в испытательном", "на проверке", "в очереди")

DUP = 0.75         # Shared-stem Jaccard ratio threshold for near-duplicates
CLASH = 0.5        # Contradictions need lower similarity when negation or numbers differ
NEAR_ADD = 0.8     # Stricter threshold on @remember so legitimate updates are not dropped
MIN_STEMS = 3
MAX_PER_LAYER = 1500
MAX_FINDINGS = 5


def stems(text: str) -> frozenset:
    return frozenset(w.lower()[:5] for w in WORD_RE.findall(text)
                     if w.lower() not in STOP and w.lower() not in NEG)


def negated(text: str) -> bool:
    return any(w.lower() in NEG for w in re.findall(r"[a-zа-яё]+", text, re.I))


def numbers(text: str) -> frozenset:
    return frozenset(NUM_RE.findall(VERSION_RE.sub("", text)))


def jaccard(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def near_duplicate(text: str, existing: list[str]) -> str | None:
    """Уже есть запись про то же самое (тот же смысл, не противоположный и с теми же числами)?"""
    s = stems(text)
    if len(s) < MIN_STEMS:
        return None
    for t in existing:
        o = stems(t)
        if (len(o) >= MIN_STEMS and jaccard(s, o) >= NEAR_ADD and negated(t) == negated(text)
                and numbers(t) == numbers(text)):
            return t
    return None


def parse_version(text: str):
    vs = [tuple(int(x) for x in m.groups()) for m in VERSION_RE.finditer(text)]
    return max(vs) if vs else None


def stale_reason(text: str, current: tuple) -> str | None:
    v = parse_version(text)
    if v is None or v >= current:
        return None
    low = text.lower()
    if any(w in low for w in PENDING_WORDS):
        return "в записи «ещё не готово» про версию {}.{}.{}, а сейчас {}.{}.{}".format(*v, *current)
    return None


def audit(
    data: dict[str, list[tuple[str, str]]],
    current: tuple,
    ignored: set | frozenset = frozenset(),
    *,
    dup_threshold: float = DUP,
    clash_threshold: float = CLASH,
    max_findings: int = MAX_FINDINGS,
    check_conflicts: bool = True,
    check_stale: bool = True,
    check_duplicates: bool = True,
) -> list[dict]:
    """data: слой → [(дата, текст)]. Находка: {kind, layer, drop, keep|None, why}.
    kind: conflict (противоречие), stale (устарела), dup (почти-дубликат); порядок — по важности."""
    found: list[dict] = []
    gone: set = set()                       # Already flagged for deletion: (layer, text)
    for layer, items in data.items():
        items = items[:MAX_PER_LAYER]
        info = [(d, t, stems(t), negated(t), numbers(t)) for d, t in items]
        if check_stale:
            for d, t, *_ in info:
                why = stale_reason(t, current) if layer != "profile" else None
                if why:
                    found.append({"kind": "stale", "layer": layer, "drop": t, "keep": None, "why": why})
                    gone.add((layer, t))
        if not (check_conflicts or check_duplicates):
            continue
        min_sim = min(clash_threshold if check_conflicts else 1.0, dup_threshold if check_duplicates else 1.0)
        for i in range(len(info)):
            di, ti, si, ni, nui = info[i]
            if len(si) < MIN_STEMS:
                continue
            for j in range(i + 1, len(info)):
                dj, tj, sj, nj, nuj = info[j]
                if len(sj) < MIN_STEMS or (layer, ti) in gone or (layer, tj) in gone or ti == tj:
                    continue
                sim = jaccard(si, sj)
                if sim < min_sim:
                    continue
                # Newer means later date, or later position in the file on a tie
                old, new = (ti, tj) if (di or "") <= (dj or "") else (tj, ti)
                if (check_conflicts and sim >= clash_threshold and layer != "journal"
                        and (ni != nj or (nui and nuj and nui != nuj and sim >= max(0.6, clash_threshold)))):
                    what = "одно утверждает противоположное другому" if ni != nj else "разные числа об одном и том же"
                    found.append({"kind": "conflict", "layer": layer, "drop": old, "keep": new,
                                  "why": f"противоречие ({what}); оставляю более новую"})
                    gone.add((layer, old))
                elif check_duplicates and sim >= dup_threshold and ni == nj and nui == nuj:
                    keep, drop = (ti, tj) if len(ti) >= len(tj) else (tj, ti)
                    found.append({"kind": "dup", "layer": layer, "drop": drop, "keep": keep,
                                  "why": "почти одно и то же; оставляю более полную запись"})
                    gone.add((layer, drop))
    order = {"conflict": 0, "stale": 1, "dup": 2}
    found = [f for f in found if finding_key(f) not in ignored]
    found.sort(key=lambda f: order[f["kind"]])
    return found[:max(1, int(max_findings))]


def finding_key(f: dict) -> str:
    import hashlib
    return hashlib.sha1(f"{f['layer']}\n{f['drop']}\n{f.get('keep') or ''}".encode("utf-8")).hexdigest()[:12]

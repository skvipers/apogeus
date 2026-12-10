"""Offline catalog retrieval and routing control-flow checks. Python 3.11+.

Run: python research/harness/routing/benchmark.py OUTPUT.json
Each trace runs against all three routing policies in separate temporary homes.
"""
import argparse
import hashlib
import json
import re
import statistics
import tempfile
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from apogeus.app import App
from apogeus.llm.providers import Completion, EchoProvider, Provider
from apogeus.modsystem.responses import Tool

# Owner utterance, expected tool, prewritten topical reformulation for tool_search.
RETRIEVAL = (
    ("Что у меня в календаре на ближайшие три дня?", "calendar_list", "события календаря"),
    ("Найди заметку, где я записал число для сборки.", "note_find", "поиск заметок"),
    ("Покажи целиком заметку номер 17.", "note_read", "прочитать заметку по номеру"),
    ("Какие напоминания уже сработали сегодня?", "reminders", "журнал напоминаний"),
    ("Какой файл PDF я вчера отправил тебе?", "sent_files", "список отправленных файлов"),
    ("Открой содержание присланного PDF с планом.", "sent_read", "прочитать присланный PDF"),
    ("Когда в нашей переписке всплывало слово «компас»?", "history_find", "найти в истории разговора"),
    ("О чём мы говорили 7 ноября около 16:42?", "history_at", "разговор в конкретный день и время"),
    ("Есть ошибки в последних записях рабочего журнала?", "logs", "журнал errors"),
    ("На каком этапе доработка №731?", "backlog", "статус доработки"),
    ("Из-за чего в последний месяц срывались доработки?", "failures", "типы сбоев разработчиков"),
    ("Какие модели доступны на этой машине?", "models", "каталог моделей"),
    ("Найди в присланном PDF упоминания приёмки.", "pdf_find", "найти фразу в PDF"),
    ("Найди трек по названию альбома.", "music_search", "поиск музыки по альбому"),
    ("Что у Nano Brain сейчас в очереди?", "nanobrain_status", "состояние Nano Brain"),
    ("На моём ноутбуке в какой папке лежит проект Север?", "pm_lookup", "папка проекта и машина"),
    ("На каких машинах сейчас заняты рабочие папки?", "pm_projects", "сводка проектов машин и чатов"),
    ("Что осталось сделать по проекту Север после прошлой сессии?", "pm_resume", "следующий шаг по проекту"),
    ("Кто держит блокировку в чате thr_k92?", "pm_thread", "подробности чата проекта"),
    ("Покажи текст README.md из work:Demo.", "read", "прочитать текстовый файл"),
)

# Deterministic next actions indexed by the number of completed tool rounds.
# Both providers use the same tool implementation and fixture. '7' is the
# oracle text throughout. The final 'unknown' deliberately models a miss.
FACT = "@use fixture_read fact"
DETAIL = "@use fixture_read detail"
AB = "@use fixture_read a\n@use fixture_read b"
BA = "@use fixture_read b\n@use fixture_read a"
TRACES = {
    "direct": (["7"], ["7"]),
    "one_read": ([FACT, "7"], [FACT, "7"]),
    "identical_repeat": ([FACT, FACT, FACT, "unknown"], [FACT, "7", "7", "7"]),
    "changed_output": ([FACT, FACT, FACT, "7"], [FACT, FACT, FACT, "7"]),
    "changed_argument": ([FACT, DETAIL, "7"], [FACT, DETAIL, "7"]),
    "reordered_batch": ([AB, BA, AB, "unknown"], [AB, "7", "7", "7"]),
    "senior_needs_followup": ([FACT, FACT, FACT, "unknown"], [FACT, DETAIL, DETAIL, "7"]),
    "confident_wrong": (["unknown"], ["7"]),
}
SIGNATURE = re.compile(r"^- ([a-z][a-z0-9_]*) — ", re.MULTILINE)


def catalog():
    with tempfile.TemporaryDirectory() as home:
        app = App(home, provider=EchoProvider())
        assistant = app.assistant
        full = assistant.tools_prompt()
        all_names = set(app.registry.tools)
        list_result = app.registry.run_tool("tool_search", "*")
        rows = []
        for query, gold, reformulation in RETRIEVAL:
            assert gold in all_names, f"Fixture needs a registered {gold}"
            compact = assistant.tools_prompt(query)
            direct = [s for s in SIGNATURE.findall(compact) if s != "tool_search"]
            discovered = SIGNATURE.findall(app.registry.run_tool("tool_search", reformulation))
            rows.append(dict(query=query, expected=gold, direct=direct, direct_hit=gold in direct,
                             search_query=reformulation, search_results=discovered,
                             search_hit=gold in discovered, chars=len(compact), utf8_bytes=len(compact.encode())))
        return dict(tools=len(all_names), star_lists_all=set(list_result.split(", ")) == all_names,
                    full_chars=len(full), full_utf8_bytes=len(full.encode()), case_count=len(rows),
                    median_compact_chars=statistics.median(r["chars"] for r in rows),
                    median_compact_utf8_bytes=statistics.median(r["utf8_bytes"] for r in rows),
                    direct_hits=sum(r["direct_hit"] for r in rows), search_hits=sum(r["search_hit"] for r in rows),
                    combined_hits=sum(r["direct_hit"] or r["search_hit"] for r in rows), cases=rows)


class Scripted(Provider):
    def __init__(self, name, sequence, log):
        self.name, self.sequence, self.log = name, sequence, log

    def complete(self, system, prompt, images=None):
        round_no = prompt.count("\n## Раунд ")
        self.log.append(self.name)
        answer = self.sequence[min(round_no, len(self.sequence) - 1)]
        return Completion(text=answer, provider=self.name, cost_usd=None)


def replay(case, policy):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        cfg = home / "config/apogeus.toml"
        cfg.parent.mkdir()
        primary = "senior" if policy == "senior_only" else "small"
        gate = "senior" if policy == "gated" else ""
        cfg.write_text(f'[providers.small]\nkind="echo"\n[providers.senior]\nkind="echo"\n'
                       f'[roles]\ndialog=["{primary}"]\n[harness]\nescalation_connection="{gate}"\n', encoding="utf-8")
        app = App(home)
        providers, reads = [], []
        for name, sequence in zip(("small", "senior"), TRACES[case]):
            app.models.connections[name].provider = Scripted(name, sequence, providers)

        def read(arg):
            reads.append(arg)
            return f"revision {len(reads)}" if case == "changed_output" else "7"

        app.registry.tools["fixture_read"] = Tool("fixture_read", "fixture", read, "core", read_only=True)
        reply = app.assistant._complete_with_tools(app.assistant.tools_prompt("fixture_read"), "fixture")
        return dict(case=case, policy=policy, calls=providers, reads=reads, answer=reply.text, passed=reply.text == "7")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("output", type=Path)
    args = ap.parse_args()
    with args.output.open("x", encoding="utf-8") as out:
        output = {"sha256": {file: hashlib.sha256((ROOT / file).read_bytes()).hexdigest() for file in (
            "apogeus/assistant.py", "apogeus/app.py", "research/harness/routing/benchmark.py")},
                  "catalog": catalog(), "routing": {}, "traces": []}
        for policy in ("small_only", "senior_only", "gated"):
            trials = [replay(case, policy) for case in TRACES]
            output["traces"].extend(trials)
            output["routing"][policy] = {"exact": sum(x["passed"] for x in trials),
                                         "small_calls": sum(x["calls"].count("small") for x in trials),
                                         "senior_calls": sum(x["calls"].count("senior") for x in trials),
                                         "tool_reads": sum(len(x["reads"]) for x in trials)}
        json.dump(output, out, ensure_ascii=False, indent=2)
        out.write("\n")


if __name__ == "__main__":
    main()

"""Reproduce the two paired final-turn retrieval trials: python live.py OUTPUT.jsonl"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import time

from measure import run
from apogeus.llm.codex_client import find_codex
from apogeus.llm.providers import CodexProvider, ProviderError


MODEL = "gpt-6.2-astra"
TASK = (
    "Для каждого из трёх раундов извлеки из двух результатов поля id и revision. "
    "Порядок в строке: сначала fixed, затем changing. Ответь ровно тремя строками "
    "в формате id@revision,id@revision, без пробелов или пояснений. Повтори значения "
    "отдельно в каждом раунде, даже если они не изменились."
)


def code(seed, field, key):
    return hashlib.sha256(f"{seed}/{field}/{key}".encode()).hexdigest()[:9]


def fixture_for(seed):
    readings = []
    for r in range(1, 4):
        readings.append([
            (code(seed, "id", k), code(seed, "revision", (k, 2 if k == "changing" and r > 1 else 1)))
            for k in ("fixed", "changing")
        ])

    def read(_case, key, read_no):
        doc_id, revision = readings[read_no - 1][0 if key == "fixed" else 1]
        prefix = f"id={doc_id}\nrevision={revision}\n"
        line = "Запись журнала. Индекс 0123456789. "
        return (prefix + line * 120)[:2400]

    expected = [",".join(f"{i}@{v}" for i, v in pair) for pair in readings]
    return read, expected


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    exe = find_codex({})
    if not exe:
        p.error("Codex executable not found")
    with tempfile.TemporaryDirectory() as work, args.output.open("x", encoding="utf-8") as out:
        def emit(row):
            print(json.dumps(row, ensure_ascii=False), file=out, flush=True)

        trials = []
        expected_pairs = []
        for seed, order in (("linden", "AB"), ("quartz", "BA")):
            read, expected = fixture_for(seed)
            expected_pairs.append({"seed": seed, "expected": expected})
            for arm in order:
                root = Path(work, seed, arm)
                inputs, _, _, _ = run("mixed", arm == "B", root / "replay", read_fixture=read, task=TASK)
                system, prompt = inputs[-1]
                trials.append((seed, arm, root, system, prompt, expected))

        emit({"type": "protocol", "utc": datetime.now(timezone.utc).isoformat(), "model": MODEL,
              "effort": "low", "timeout_s": 60, "order": "AB / BA", "task": TASK, "truth": expected_pairs,
              "pass_rule": "Exact three lines after outer strip, plus per-field positional match",
              "metric": "Final-turn app-server inputTokens, including harness overhead. No tool replay calls counted."})
        for seed, arm, root, system, prompt, expected in trials:
            provider = CodexProvider(MODEL, str(exe), 60, root / "empty", "low")
            row = {"seed": seed, "arm": arm, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()}
            started = time.monotonic()
            try:
                reply = provider.complete(system, prompt)
            except ProviderError as error:
                emit({**row, "error_type": type(error).__name__, "elapsed_s": round(time.monotonic() - started, 3)})
                raise
            if reply.model != MODEL or not isinstance((reply.usage or {}).get("inputTokens"), int):
                raise RuntimeError(f"Unverified model or missing input usage: {reply.model}")
            lines = reply.text.strip().splitlines()
            slots = [value for line in lines for value in line.split(",")]
            gold = [value for line in expected for value in line.split(",")]
            row.update(model=reply.model, response=reply.text, all_exact=expected == lines,
                       exact_slots=sum(left == right for left, right in zip(slots, gold)),
                       usage=reply.usage, elapsed_s=round(time.monotonic() - started, 3))
            emit(row)
            print(seed, arm, row["all_exact"], reply.usage["inputTokens"], flush=True)


if __name__ == "__main__":
    main()

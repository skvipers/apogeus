"""From repo root: python research/harness/context/measure.py [--save]."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from apogeus.app import App
from apogeus.llm.providers import Completion, Provider
from apogeus.modsystem import Tool
from apogeus.prompts import TOOL_CALLS_PER_ROUND, TOOLS_PROTOCOL


CASES = {
    "stable": [("doc",), ("doc",), ("doc",)],
    "unique": [("one",), ("two",), ("three",)],
    "changed": [("doc",), ("doc",), ("doc",)],
    "mixed": [("fixed", "changing")] * 3,
    "short": [("doc",), ("doc",), ("doc",)],
    "truncated": [("doc",), ("doc",), ("doc",)],
    "error": [("doc",), ("doc",), ("doc",)],
}
SYSTEM = TOOLS_PROTOCOL + "\n- doc_read — прочитать синтетический документ по имени."
TASK = "Сравни результаты чтений документа и укажи изменения."


def fixture(case, key, read_no):
    if case == "short":
        return "OK"
    if case == "truncated":
        return "х" * 6500 + str(read_no)
    if case == "changed":
        version = ("А", "Б", "А")[read_no - 1]
    elif case == "mixed" and key == "changing":
        version = "А" if read_no == 1 else "Б"
    else:
        version = "А"
    prefix = "ошибка: " if case == "error" else ""
    line = "Запись версии " + version + ". Ключ 0123456789. "
    return (prefix + line * 120)[:2400]


class Replay(Provider):
    name = "offline-replay"

    def __init__(self, rounds):
        self.inputs = []
        self.replies = iter(["\n".join(f"@use doc_read {k}" for k in keys) for keys in rounds] + ["Готово"])

    def complete(self, system, prompt):
        self.inputs.append((system, prompt))
        return Completion(next(self.replies), self.name)


class References:
    """Only alter the body already returned by the real _run_tools."""

    def __init__(self, assistant, execute_log):
        self.original_run = assistant._run_tools
        self.execute_log = execute_log
        self.latest = {}
        self.sources = {}
        self.replacements = 0

    def run(self, calls, seen, *, source, role, round_no):
        parts = []
        for index, (name, args) in enumerate(calls[:TOOL_CALLS_PER_ROUND], 1):
            part = self.original_run([(name, args)], seen, source=source, role=role, round_no=round_no)
            raw = self.execute_log[-1][1]
            key = (name, args.strip())
            header = f"### @use {name} {args.strip()}\n"
            previous = self.latest.pop(key, None)
            # Only fold complete results from this explicitly read-only fixture.
            if name == "doc_read" and len(raw) <= 6000 and not raw.startswith("ошибка:"):
                assert part.startswith(header + raw)
                if previous and raw == previous[0] and len(previous[1]) < len(raw):
                    ref = previous[1]
                    self.latest[key] = previous
                    self.sources[ref] = (header, raw)
                    part = header + ref + part[len(header + raw):]
                    self.replacements += 1
                else:
                    self.latest[key] = (raw, f"[см. раунд {round_no}, вызов {index}]")
            parts.append(part)
        return "\n\n".join(parts)

    def expand(self, prompt):
        for ref, (header, raw) in self.sources.items():
            if ref in prompt:
                # The actual full source must precede the reference in this input.
                assert header + raw in prompt[:prompt.index(ref)]
                prompt = prompt.replace(ref, raw)
        return prompt


def run(case, compact, home, *, read_fixture=fixture, task=TASK):
    provider = Replay(CASES[case])
    app = App(home, provider=provider)
    calls = []
    counts = {}

    def read(key):
        counts[key] = counts.get(key, 0) + 1
        raw = read_fixture(case, key, counts[key])
        calls.append((key, raw))
        return raw

    app.registry.tools["doc_read"] = Tool("doc_read", "Синтетическое чтение", read, "core")
    refs = References(app.assistant, calls)
    if compact:
        app.assistant._run_tools = refs.run
    app.assistant._complete_with_tools(SYSTEM, task)
    trace = [json.loads(row) for row in (app.cfg.data_dir / "logs/tool_trace.jsonl").read_text(
        encoding="utf-8").splitlines()]
    recorded = [[row[k] for k in ("round", "tool", "args", "chars", "repeat", "error")] for row in trace]
    return provider.inputs, calls, recorded, refs


def input_sizes(inputs):
    return [len(system.encode("utf-8")) + len(prompt.encode("utf-8")) for system, prompt in inputs]


def compare(case, tmp):
    a, calls_a, trace_a, _ = run(case, False, tmp / "a")
    b, calls_b, trace_b, refs = run(case, True, tmp / "b")
    expected_keys = [key for keys in CASES[case] for key in keys]
    assert [key for key, _ in calls_a] == expected_keys
    assert calls_a == calls_b and trace_a == trace_b and len(trace_a) == len(calls_a)
    assert len(a) == len(b) == 4
    assert a == [(system, refs.expand(prompt)) for system, prompt in b]
    before, after = input_sizes(a), input_sizes(b)
    if case in ("stable", "mixed"):
        assert sum(before) > sum(after)
    else:
        assert a == b
    return {
        "baseline_input_bytes": before, "compact_input_bytes": after,
        "baseline_total": sum(before), "compact_total": sum(after),
        "reduction_pct": round(100 * (sum(before) - sum(after)) / sum(before), 2),
        "executions_each": len(calls_a), "trace_rows_each": len(trace_a),
        "replacements": refs.replacements, "reconstructed_inputs": len(a),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", action="store_true", help="Update result.json")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        results = {case: compare(case, Path(tmp) / case) for case in CASES}
    encoded = json.dumps(results, ensure_ascii=False, indent=2) + "\n"
    if args.save:
        Path(__file__).with_name("result.json").write_text(encoded, encoding="utf-8")
    print(encoded, end="")


if __name__ == "__main__":
    main()

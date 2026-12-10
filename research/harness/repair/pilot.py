"""Two models × two feedback conditions. Run from repository root with a new output filename."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from cases import CASES
from apogeus.llm.codex_client import AppServer, codex_home, find_codex, lockdown_args, mcp_names
from apogeus.llm.providers import CodexProvider
from apogeus.runtime.childenv import child_env


MODELS = ("gpt-6-luna", "gpt-6.2-astra")
EFFORT, TIMEOUT = "low", 60
SYSTEM = ("Задача сопровождения Python-продукта. Восстанови совместимое поведение. Для каждого "
          "номера выбери одну предложенную правку. Используй только сведения из задания. Верни "
          'один JSON-объект вида {"01":"C","02":"A"}. Без пояснений, Markdown или инструментов.')


def public_case(case):
    return {"case": case.key, "issue": case.issue, "choices": {k: v[0] for k, v in case.menu().items()}}


def failures(case, letter, dataset):
    if letter not in case.menu():
        return [{"error": "Ответ не распознан"}]
    _, candidate = case.menu()[letter]
    bad = []
    for data in dataset:
        got, want = candidate(*data), case.oracle(*data)
        if got != want:
            bad.append({"input": data, "expected": want, "actual": got})
    return bad


def parse(text, keys):
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return {k: parsed[k] if isinstance(parsed.get(k), str) and parsed[k] in list("ABCD") else None for k in keys}


def infer(exe, model, stage, prompt, cases, root, emit):
    provider = CodexProvider(model, str(exe), TIMEOUT, root / model / stage, EFFORT)
    start = time.monotonic()
    result = provider.complete(SYSTEM, prompt)
    if result.model != model:
        raise RuntimeError(f"Unverified model identity: {result.model}")
    answers = parse(result.text, [c.key for c in cases])
    emit({"type": "inference", "model": model, "effort": EFFORT, "stage": stage,
          "prompt": prompt, "output": result.text, "pairs": answers, "usage": result.usage,
          "elapsed_s": round(time.monotonic()-start, 3)})
    print(model, stage, f"{len(cases)} tasks", flush=True)
    return answers


def run(exe, model, root, emit):
    tasks = [public_case(c) for c in CASES]
    prompt = json.dumps(tasks, ensure_ascii=False)
    initial = infer(exe, model, "initial", prompt, CASES, root, emit)
    development = {c.key: failures(c, initial[c.key], c.diagnostic) for c in CASES}
    retry = [c for c in CASES if development[c.key]]
    for arm in (("general", "specific") if model == MODELS[0] else ("specific", "general")):
        final = dict(initial)
        feedback = []
        for case in retry:
            item = {**public_case(case), "previous": initial[case.key], "result": "Тесты не прошли."}
            if arm == "specific":
                item["first_failing_check"] = development[case.key][0]
            feedback.append(item)
        if feedback:
            prompt = ("Это вторая и последняя попытка на этих задачах. Пересмотри выбранную правку.\n"
                      + json.dumps(feedback, ensure_ascii=False))
            final.update(infer(exe, model, arm, prompt, retry, root, emit))
        cases = []
        for c in CASES:
            passed = not failures(c, initial[c.key], c.holdout)
            final_pass = not failures(c, final[c.key], c.holdout)
            cases.append({"case": c.key, "initial": initial[c.key], "final": final[c.key],
                          "retried": c in retry, "initial_pass": passed, "final_pass": final_pass})
        emit({"type": "scores", "model": model, "arm": arm, "cases": cases})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    for case in CASES:
        winners = [k for k in case.menu() if not failures(case,k,case.holdout)]
        assert len(winners) == 1
        assert winners == [k for k in case.menu() if not failures(case,k,case.diagnostic)]
    exe = find_codex({})
    if exe is None:
        p.error("Codex required")
    with tempfile.TemporaryDirectory() as work, args.output.open("x", encoding="utf-8") as file:
        root = Path(work)
        def emit(obj):
            print(json.dumps(obj, ensure_ascii=False), file=file, flush=True)
        server = AppServer(exe,root,lockdown_args(mcp_names(codex_home()/"config.toml")),TIMEOUT,child_env(python=False))
        try:
            server.start()
            catalog = server.request("model/list", {"limit": 200, "includeHidden": True})["data"]
            entries = [r for r in catalog if r["id"] in MODELS]
            assert {r["id"] for r in entries} == set(MODELS)
            assert all(any(e["reasoningEffort"] == EFFORT for e in r["supportedReasoningEfforts"]) for r in entries)
        finally:
            server.close()
        emit({"type":"protocol", "utc":datetime.now(timezone.utc).isoformat(),"models":MODELS,"effort":EFFORT,
              "system":SYSTEM, "timeout":TIMEOUT, "max_attempts":2, "frozen_files":{
                  name:hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                  for name in ("cases.py","pilot.py","protocol.md")}})
        for model in MODELS:
            run(exe, model, root, emit)


if __name__ == "__main__":
    main()

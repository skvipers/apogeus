"""Summarize OUT/<case>/<cid>.jsonl. Exit 1 for an incomplete matrix, 2 for invalid records."""
import argparse
import json
import math
from pathlib import Path
import sys

MODELS = ("luna", "astra", "neon")
ARMS = ("plain", "skill")
TIMES = ("elapsed_s", "grade_s", "wall_s")
TOKENS = ("input", "cache_read_input", "cache_write_input", "output", "total")


def number(obj, key, *, integer=False):
    value = obj.get(key)
    if value is None:
        return None
    valid_type = type(value) is int if integer else type(value) in (float, int)
    if not valid_type or value < 0 or not math.isfinite(value):
        raise ValueError(f"{key} must be a nonnegative number or null")
    return value


def token_usage(cid, raw):
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("usage must be an object or null")
    def get(key):
        return number(raw, key, integer=True)
    if cid == "neon":
        total, output = get("totalTokens"), get("outputTokens")
        input_count = total - output if total is not None and output is not None else None
        read, write = get("cachedReadTokens"), get("cachedWriteTokens")
    else:
        input_count, output = get("input_tokens"), get("output_tokens")
        total = input_count + output if input_count is not None and output is not None else None
        read, write = get("cached_input_tokens"), get("cache_write_input_tokens")
    if input_count is not None and (input_count < 0 or (read is not None and read > input_count)):
        raise ValueError("inconsistent input and cached token counters")
    return dict(zip(TOKENS, (input_count, read, write, output, total), strict=True))


def collect(out):
    groups = {}
    for path in sorted(out.glob("*/*.jsonl")):
        case, cid = path.parent.name, path.stem
        if cid not in MODELS:
            raise ValueError(f"unknown model file: {path}")
        with path.open(encoding="utf-8-sig") as file:
            for line_no, line in enumerate(file, 1):
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or (row.get("case"), row.get("cid")) != (case, cid):
                        raise ValueError("case/cid disagree with pathname")
                    arm, attempt = row.get("arm"), row.get("attempt")
                    if arm not in ARMS or type(attempt) is not int or attempt not in (1, 2):
                        raise ValueError("invalid arm or attempt")
                    if any(type(row.get(k)) is not bool for k in ("runner_ok", "passed")):
                        raise ValueError("runner_ok and passed must be booleans")
                    if row["passed"] and not row["runner_ok"]:
                        raise ValueError("a failed runner cannot pass")
                    history = groups.setdefault((case, cid, arm), [])
                    if attempt != 1 + len(history) or (history and history[-1]["passed"]):
                        raise ValueError("out-of-order, duplicate or post-success attempt")
                    history.append({"passed": row["passed"], "runner_ok": row["runner_ok"],
                                    "times": {k: number(row, k) for k in TIMES},
                                    "tokens": token_usage(cid, row.get("usage"))})
                except ValueError as exc:
                    raise ValueError(f"{path}:{line_no}: {exc}") from exc
    return groups


def totals(rows, group, keys):
    result = {}
    for key in keys:
        values = [r[group][key] for r in rows]
        result[key] = sum(values) if values and all(v is not None for v in values) else None
    return result


def analyze(out, expected_cases=None):
    if not out.is_dir():
        raise ValueError(f"output directory not found: {out}")
    groups = collect(out)
    observed_cases = {p.parent.name for p in out.glob("*/*.jsonl")}
    cases = sorted(set(expected_cases) if expected_cases else observed_cases)
    if observed_cases - set(cases):
        raise ValueError(f"unexpected cases: {sorted(observed_cases - set(cases))}")
    trajectories, issues, models = [], [], {}
    if not cases:
        issues.append("no cases found")
    for cid in MODELS:
        models[cid] = {}
        for arm in ARMS:
            cell = []
            for case in cases:
                history = groups.get((case, cid, arm), [])
                complete = bool(history) and (len(history) == 2 or history[-1]["passed"])
                if not complete:
                    issues.append(f"{case}/{cid}/{arm}: missing attempt {len(history)+1}")
                tr = {"case": case, "cid": cid, "arm": arm, "complete": complete,
                      "attempts": len(history), "first_pass": history[0]["passed"] if history else None,
                      "final_pass": history[-1]["passed"] if complete else None,
                      "runner_failures": sum(not h["runner_ok"] for h in history),
                      "times": totals(history, "times", TIMES), "tokens": totals(history, "tokens", TOKENS)}
                cell.append(tr)
                trajectories.append(tr)
            models[cid][arm] = {
                "expected": len(cell), "started": sum(t["attempts"] > 0 for t in cell),
                "completed": sum(t["complete"] for t in cell),
                "first_accepted": sum(t["first_pass"] is True for t in cell),
                "final_accepted": sum(t["final_pass"] is True for t in cell),
                "attempts_observed": sum(t["attempts"] for t in cell),
                "runner_failures_observed": sum(t["runner_failures"] for t in cell),
                "times": totals(cell, "times", TIMES) if all(t["complete"] for t in cell) else dict.fromkeys(TIMES),
                "tokens": totals(cell, "tokens", TOKENS) if all(t["complete"] for t in cell) else dict.fromkeys(TOKENS),
            }
    return {"complete": not issues, "issues": issues, "cases": cases, "models": models, "trajectories": trajectories}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--cases", nargs="+", help="complete expected case IDs, including unstarted cases")
    args = parser.parse_args()
    try:
        result = analyze(args.out, args.cases)
    except (ValueError, OSError) as exc:
        print(json.dumps({"complete": False, "error": str(exc)}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())

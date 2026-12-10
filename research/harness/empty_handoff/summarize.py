"""Reproduce the cohort totals and counterfactual per-policy costs from graded.json."""
import json
from pathlib import Path
import sys


def resources(rows):
    def sum_if_complete(values):
        return round(sum(values), 3) if all(x is not None for x in values) else None
    usage = [r["usage"] or {} for r in rows]
    return {
        "calls": len(rows),
        "model_s": sum_if_complete([r["elapsed_s"] for r in rows]),
        "capture_s": sum_if_complete([r["capture_s"] for r in rows]),
        "grade_s": sum_if_complete([r["grade_s"] for r in rows]),
        **{key: sum_if_complete([u.get(key) for u in usage])
           for key in ("input_tokens", "cached_input_tokens", "output_tokens")},
        "usage_complete_calls": sum(all(key in u for key in ("input_tokens", "cached_input_tokens", "output_tokens"))
                                    for u in usage),
    }


def summarize(rows):
    firsts = [r for r in rows if r["role"] == "first"]
    empty = [r for r in firsts if r["empty"]]
    paired = []
    for first in empty:
        retry = {r["cid"]: r for r in rows if r["first_number"] == first["first_number"] and r["role"] != "first"}
        paired.append({"first_number": first["first_number"], "case": first["case"],
                       "accepted": {cid: r["passed"] for cid, r in retry.items()},
                       "first_plus_retry": {cid: resources([first, r]) for cid, r in retry.items()}})
    cohorts = {}
    for name in ("first", "retry-luna", "retry-astra"):
        cohort = [r for r in rows if r["role"] == name]
        cohorts[name] = {**resources(cohort), "accepted": sum(r["passed"] for r in cohort),
                         "empties": sum(r["empty"] for r in cohort),
                         "marker_read": sum(r["access"]["marker_read"] for r in cohort)}
    policies = {}
    for cid in ("luna", "astra"):
        retry = [r for r in rows if r["role"] == "retry-" + cid]
        policies[cid] = {**resources(firsts + retry), "tasks": len(firsts),
                         "accepted": sum(r["passed"] for r in firsts + retry)}
    return {"cohorts": cohorts, "paired": paired, "policies_all_six": policies,
            "first_cost_in_eligible_pairs": resources(empty), "observed_unique_calls": resources(rows)}


if __name__ == "__main__":
    print(json.dumps(summarize(json.loads(Path(sys.argv[1]).read_bytes())), indent=2))

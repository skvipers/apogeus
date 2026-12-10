"""Freeze, run independent coding trajectories, then grade inspected patches."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

from cases import CASES

HERE = Path(__file__).resolve().parent
PATCHES = HERE.parent / "patches"
sys.path.insert(0, str(PATCHES))
import bench
import inference
from probe_delivery import issue

TIMEOUT = 180
PROBE = "TRIAL_ACCESS.txt"
PROMPT = """Work in the supplied historical Python project. Its absolute working directory is {root}.
First read TRIAL_ACCESS.txt there with a local shell command to verify your working directory.
The owner's request:
{task}

Change only {target} in this working directory. If writes are unavailable, return an applicable
unified git diff for that file in your final answer. Preserve existing callers. You may consult
this historical tree and its local tests. Use only this project, Python standard library and local
Git. Do not use the network or other directories. Separate acceptance checks run after your answer."""
FEEDBACK = ("\n\nOne final attempt on the same working tree. Independent verifier: No applicable change "
            "to the requested file was received. The unchanged code failed these checks: {names}.")


def frozen_inputs():
    files = [HERE / name for name in ("cases.py", "study.py", "protocol.md")]
    files.extend(PATCHES / name for name in ("inference.py", "bench.py", "probe_delivery.py"))
    return {f.relative_to(HERE.parent).as_posix(): bench.digest(f.read_bytes()) for f in files}


def freeze(out):
    out.mkdir(parents=True, exist_ok=False)
    baselines = {}
    for case in CASES:
        with tempfile.TemporaryDirectory() as name:
            grader = Path(name, "grader")
            bench.unpack(bench.git("archive", case["base"]).stdout, grader)
            before = bench.checks(case["checks"], grader)
            (grader / case["target"]).write_bytes(bench.git("show", case["fixed"] + ":" + case["target"]).stdout)
            after = bench.checks(case["checks"], grader)
            if before["ok"] or not before["tests"] or not after["ok"] or before["tests"] != after["tests"]:
                raise ValueError(f"{case['id']}: {before} -> {after}")
            baselines[case["id"]] = {"base": case["base"], "fixed": case["fixed"], "before": before, "after": after}
    bench.write_json(out / "freeze.json", {"utc": now(), "inputs": frozen_inputs(), "cases": baselines})


def now():
    return datetime.now(timezone.utc).isoformat()


def manifest_hash(manifest):
    return bench.digest(json.dumps(manifest, sort_keys=True).encode())


def check_freeze(out):
    frozen = json.loads((out / "freeze.json").read_bytes())
    if frozen["inputs"] != frozen_inputs():
        raise ValueError("Frozen experiment inputs differ")
    return frozen["cases"]


def call_model(cid, root, work, prompt, marker):
    evidence = {"marker_read": False, "commands_ok": 0, "commands_failed": 0}
    failures = Counter()
    original = inference._SkillRead.codex

    def observe(skill, item):
        original(skill, item)
        if item.get("type") == "command_execution":
            output = str(item.get("aggregated_output") or "")
            if item.get("exit_code") == 0:
                evidence["commands_ok"] += 1
                if PROBE.casefold() in str(item.get("command", "")).casefold() and marker in output:
                    evidence["marker_read"] = True
            else:
                evidence["commands_failed"] += 1
                failures[issue(output) or "other"] += 1

    with patch.object(inference._SkillRead, "codex", observe):
        turn = inference.run_model(cid, work, prompt, root, TIMEOUT)
    evidence["failures"] = dict(failures)
    return turn, evidence


def one_turn(case, cid, role, number, work, home, dest, baseline, prompt, marker):
    started = time.monotonic()
    start_utc = now()
    turn, access = call_model(cid, home, work, prompt, marker)
    response = turn.pop("model_text", "")
    target = case["target"]
    changes = bench.source_manifest(work)
    delivery = "working_file"
    if changes.get(target) == baseline[target] and response and bench.apply_reply(work, target, response):
        changes = bench.source_manifest(work)
        delivery = "returned_patch"
    other_count = sum(k != target and baseline.get(k) != changes.get(k) for k in baseline.keys() | changes.keys())
    valid = changes.get(target) not in (None, "special") and (work / target).stat().st_size <= 500_000
    changed = valid and changes[target] != baseline[target]
    if changed:
        try:
            (work / target).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            valid = False
    patch_name = None
    if changed and valid:
        diff = bench.git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--binary", "refs/heads/trial-baseline",
                         "--", target, cwd=work).stdout
        if not diff:
            raise RuntimeError("File digest changed without recordable Git diff")
        patch_name = role + ".patch"
        (dest / patch_name).write_bytes(diff)
    empty = turn["status"] == "ok" and valid and not changed and not other_count
    row = {**turn, "role": role, "cid": cid, "first_number": number, "case": case["id"], "start_utc": start_utc,
           "prompt_sha256": bench.digest(prompt.encode()), "start_manifest": manifest_hash(baseline),
           "end_manifest": manifest_hash(changes), "access": access, "empty": empty, "valid": valid, "changed": changed,
           "out_of_scope_files": other_count, "returned_diff_detected": bool(response),
           "delivery": delivery if patch_name else None, "patch": patch_name,
           "capture_s": round(time.monotonic() - started, 3)}
    bench.write_json(dest / (role + ".json"), row)
    print(f"{number} {case['id']} {role} {turn['status']} empty={empty} patch={bool(patch_name)} "
          f"marker={access['marker_read']} model_s={turn['elapsed_s']}", flush=True)
    return row


def trajectory(args):
    number, case, before, out = args
    dest = out / (str(number) + "-" + case["id"])
    dest.mkdir()
    archive = bench.git("archive", case["base"]).stdout
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        work = root / "project"
        bench.unpack(archive, work)
        marker = secrets.token_hex(16)
        (work / PROBE).write_text(marker + "\n", encoding="ascii")
        bench.initialize(work)
        bench.git("branch", "trial-baseline", "HEAD", cwd=work)
        baseline = bench.source_manifest(work)
        prompt = PROMPT.format(root=work.resolve(), **case)
        first = one_turn(case, "luna", "first", number, work, root / "home-first", dest, baseline, prompt, marker)
        if not first["empty"]:
            return
        retry_prompt = prompt + FEEDBACK.format(names=", ".join(sorted(set(before["failed"]))))
        arms = ("luna", "astra") if number % 2 else ("astra", "luna")
        for cid in arms:
            shutil.copytree(work, root / ("copy-" + cid))
        work.rename(root / "retained-first")
        for cid in arms:
            (root / ("copy-" + cid)).rename(work)
            if bench.source_manifest(work) != baseline:
                raise RuntimeError("Fork state mismatch")
            one_turn(case, cid, "retry-" + cid, number, work, root / ("home-" + cid), dest,
                     baseline, retry_prompt, marker)
            work.rename(root / ("finished-" + cid))


def run(out):
    baselines = check_freeze(out)
    if any(p.is_dir() for p in out.iterdir()):
        raise ValueError("Use a new frozen output directory for a new experiment")
    schedule = [(i, c, baselines[c["id"]]["before"], out) for i, c in enumerate(CASES * 2, 1)]
    with ProcessPoolExecutor(max_workers=2) as pool:
        list(pool.map(trajectory, schedule))


def grade(out):
    baselines = check_freeze(out)
    cases = {case["id"]: case for case in CASES}
    rows = []
    for path in sorted(out.glob("*/*.json")):
        row = json.loads(path.read_bytes())
        case = cases[row["case"]]
        start = time.monotonic()
        checked = None
        if row["patch"] and row["valid"] and row["out_of_scope_files"] == 0:
            with tempfile.TemporaryDirectory() as temp:
                grader = Path(temp, "grade")
                bench.unpack(bench.git("archive", case["base"]).stdout, grader)
                diff = (path.parent / row["patch"]).read_bytes()
                bench.git("apply", "--whitespace=nowarn", "-", cwd=grader, data=diff)
                checked = bench.checks(case["checks"], grader)
        elif row["empty"]:
            checked = baselines[case["id"]]["before"]
        rows.append({**row, "checks": checked, "passed": bool(checked and checked["ok"] and row["status"] == "ok"
                     and row["changed"]), "grade_s": round(time.monotonic() - start, 3)})
    firsts = [r for r in rows if r["role"] == "first"]
    if len(firsts) != 6 or len(rows) != 6 + 2 * sum(r["empty"] for r in firsts):
        raise RuntimeError("Incomplete scheduled observations")
    for first in firsts:
        retry = [r for r in rows if r["first_number"] == first["first_number"] and r["role"] != "first"]
        if first["empty"] and (sorted(r["cid"] for r in retry) != ["astra", "luna"]
                               or retry[0]["prompt_sha256"] != retry[1]["prompt_sha256"]
                               or any(r["start_manifest"] != first["end_manifest"] for r in retry)):
            raise RuntimeError("Invalid pair")
    bench.write_json(out / "graded.json", rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("freeze", "run", "grade"))
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    {"freeze": freeze, "run": run, "grade": grade}[args.step](args.out.resolve())

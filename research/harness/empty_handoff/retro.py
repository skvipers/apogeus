"""Reconstruct genuinely empty historical first turns; compare exactly one fresh retry per model."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

import study
from study import bench, inference, issue
from summarize import resources

OLD = study.PATCHES / "run-01"
REPAIR = ("\n\nOne final repair on the same working copy. Independent verifier:\n"
          "No applicable change to the requested file was received.")


def historical_selection():
    frozen = json.loads((OLD / "freeze.json").read_bytes())
    for name, old_digest in frozen["inputs"].items():
        if bench.digest((study.PATCHES / name).read_bytes()) != old_digest:
            raise RuntimeError(f"Original benchmark has changed: {name}")
    selected = []
    for task in bench.TASKS:
        log = OLD / task["id"] / "luna.jsonl"
        for line in log.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if (r["attempt"] == 1 and r["cid"] == "luna" and r["status"] == "ok" and r["runner_ok"]
                    and not r["passed"] and not r["changed"] and not r["out_of_scope_files"] and not r["patch_file"]):
                selected.append((task, r, bench.digest(log.read_bytes())))
    if len(selected) != 3:
        raise RuntimeError("Historical selection no longer matches the frozen series")
    return selected


def original_prompt(task, first):
    p = bench.BASE_PROMPT.format(**task)
    if first["arm"] == "skill":
        p += f"\nFor this assignment read and use .claude/skills/{task['skill_id']}/SKILL.md before editing."
    return p + REPAIR


def unpack_state(task, first, work):
    bench.unpack(bench.git("archive", task["base"]).stdout, work)
    if first["arm"] == "skill":
        bench.install_skill(work, task)
    return bench.source_manifest(work)


def inputs():
    selected = historical_selection()
    files = [study.HERE / n for n in ("retro.py", "retrospective.md", "study.py", "summarize.py")]
    files.extend([study.PATCHES / "probe_delivery.py", study.PATCHES / "audit_rotation.py", OLD / "freeze.json"])
    hashes = {p.relative_to(study.HERE.parent).as_posix(): bench.digest(p.read_bytes()) for p in files}
    for task, first, log_hash in selected:
        with tempfile.TemporaryDirectory() as name:
            manifest = unpack_state(task, first, Path(name, "project"))
        hashes[task["id"]] = {"arm": first["arm"], "base": task["base"], "target": task["target"],
                              "source_log": log_hash, "worktree": study.manifest_hash(manifest),
                              "prompt_sha256": bench.digest(original_prompt(task, first).encode())}
    return hashes


def freeze(out):
    out.mkdir(parents=True, exist_ok=False)
    hashes = inputs()
    before_after = bench.qualify([task for task, _, _ in historical_selection()])
    if before_after != json.loads((OLD / "freeze.json").read_bytes())["preflight"]:
        raise RuntimeError("Historical red/green changed")
    bench.write_json(out / "freeze.json", {"inputs": hashes, "utc": study.now(), "preflight": before_after})


def observation(task, skill_id, src):
    source_lines = {s.strip() for s in src.splitlines() if len(s.strip()) >= 32}

    def call(cid, home, work, prompt, unused):
        counts = Counter()
        failures = Counter()
        original = inference._SkillRead.codex

        def watch(skill, item):
            original(skill, item)
            if item.get("type") != "command_execution":
                return
            text = str(item.get("aggregated_output") or "")
            if item.get("exit_code") != 0:
                counts["commands_failed"] += 1
                failures[issue(text) or "other"] += 1
                return
            counts["commands_ok"] += 1
            cmd = str(item.get("command", "")).lower().replace("\\", "/")
            if task["target"].split("/")[-1] in cmd and sum(line in text for line in source_lines) >= 2:
                counts["target_read"] += 1

        with patch.object(inference._SkillRead, "codex", watch):
            turn = inference.run_model(cid, work, prompt, home, bench.TIMEOUT, skill_id=skill_id)
        return turn, {"marker_read": None, "target_read": bool(counts["target_read"]),
                      "commands_ok": counts["commands_ok"], "commands_failed": counts["commands_failed"],
                      "failures": dict(failures)}
    return call


def pair(args):
    number, task, first, out, frozen = args
    dest = out / (str(number) + "-" + task["id"])
    dest.mkdir()
    bench.write_json(dest / "historical-first.json", first)
    with tempfile.TemporaryDirectory() as name:
        root = Path(name)
        work = root / "project"
        manifest = unpack_state(task, first, work)
        if study.manifest_hash(manifest) != frozen["worktree"]:
            raise RuntimeError("Reconstructed content differs")
        # Preserve the same file snapshot and the same absolute path for both fresh model calls.
        bench.initialize(work)
        bench.git("branch", "trial-baseline", "HEAD", cwd=work)
        source = (work / task["target"]).read_text(encoding="utf-8")
        arms = ("luna", "astra") if number % 2 else ("astra", "luna")
        for model in arms:
            shutil.copytree(work, root / ("copy-" + model))
        work.rename(root / "retained")
        skill = task["skill_id"] if first["arm"] == "skill" else None
        prompt = original_prompt(task, first)
        for model in arms:
            (root / ("copy-" + model)).rename(work)
            if bench.source_manifest(work) != manifest:
                raise RuntimeError("Fork differs")
            with patch.object(study, "call_model", observation(task, skill, source)):
                study.one_turn(task, model, "retry-" + model, number, work, root / ("home-" + model), dest,
                               manifest, prompt, "")
            work.rename(root / ("final-" + model))


def run(out):
    frozen = json.loads((out / "freeze.json").read_bytes())["inputs"]
    if inputs() != frozen or any(p.is_dir() for p in out.iterdir()):
        raise RuntimeError("Expected new frozen output")
    jobs = [(i, t, r, out, frozen[t["id"]]) for i, (t, r, _) in enumerate(historical_selection(), 1)]
    with ProcessPoolExecutor(max_workers=2) as pool:
        list(pool.map(pair, jobs))


def grade(out):
    frozen = json.loads((out / "freeze.json").read_bytes())
    if inputs() != frozen["inputs"]:
        raise RuntimeError("Input drift")
    cases = {t["id"]: t for t, _, _ in historical_selection()}
    firsts, pairs, rows = [], [], []
    for number, (task, first, _) in enumerate(historical_selection(), 1):
        dest = out / (str(number) + "-" + task["id"])
        if first != json.loads((dest / "historical-first.json").read_bytes()):
            raise RuntimeError("Historical first differs")
        firsts.append({**first, "capture_s": first["wall_s"]})
        pair_rows = []
        for model in ("luna", "astra"):
            r = json.loads((dest / ("retry-" + model + ".json")).read_bytes())
            expected = frozen["inputs"][task["id"]]
            if (r["prompt_sha256"] != expected["prompt_sha256"] or r["start_manifest"] != expected["worktree"]
                    or r["model"] != inference.MODELS[model] or r["case"] not in cases):
                raise RuntimeError("Unexpected branch input")
            t = time.monotonic()
            grade_result, audit = None, None
            if r["patch"] and not r["out_of_scope_files"]:
                with tempfile.TemporaryDirectory() as tmp:
                    work = Path(tmp, "grader")
                    bench.unpack(bench.git("archive", task["base"]).stdout, work)
                    bench.git("apply", "--whitespace=nowarn", "-", cwd=work, data=(dest / r["patch"]).read_bytes())
                    grade_result = bench.grade(task, work)
                    if task["id"] == "rotation":
                        env = bench.child_env()
                        env.pop("PYTHONPATH", None)
                        env.pop("PYTHONHOME", None)
                        audit_proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(study.PATCHES /
                            "audit_rotation.py"), "--child"], cwd=work, env=env, capture_output=True, timeout=30)
                        audit = json.loads(audit_proc.stdout) if not audit_proc.returncode else {"completed": False}
            r.update(gate=grade_result, rotation_audit=audit, grade_s=round(time.monotonic() - t, 3),
                     passed=bool(grade_result and all(v["ok"] for v in grade_result.values()) and r["status"] == "ok"))
            rows.append(r)
            pair_rows.append(r)
        pairs.append({"case": task["id"], "arm": first["arm"],
                      "accepted": {r["cid"]: r["passed"] for r in pair_rows},
                      "first_plus_retry": {r["cid"]: resources([firsts[-1], r]) for r in pair_rows}})
    summary = {"paired": pairs, "historic_shared_first": resources(firsts),
               "new_unique_calls": resources(rows), "historical_and_new_unique": resources(firsts + rows)}
    for model in ("luna", "astra"):
        cohort = [r for r in rows if r["cid"] == model]
        summary[model] = {"accepted": sum(r["passed"] for r in cohort), "new_retry": resources(cohort),
                          "including_shared_first": resources(firsts + cohort)}
    bench.write_json(out / "graded.json", rows)
    bench.write_json(out / "summary.json", summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("freeze", "run", "grade"))
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    {"freeze": freeze, "run": run, "grade": grade}[args.step](args.out.resolve())

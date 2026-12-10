"""Replay three historical changes in independent working directories. See protocol.md."""
from __future__ import annotations

import argparse
import concurrent.futures
import difflib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time

from case_rotation import CASE
from cases_extra import CASES


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))
from apogeus.runtime.childenv import child_env

TASKS = [CASE, *CASES]
MODELS = ("luna", "astra", "neon")
TIMEOUT = 210
REGRESSION = {
    "rotation": ["test_core.GatewayTests"],
    "postcard_theme": ["test_atmosphere"],
    "style_directness": ["test_core.AssistantTests.test_style_changes_prompt", "test_personality_preview"],
}
BASE_PROMPT = """Work in the supplied historical Python project. Implement the owner's request:

{task}

Change only {target}. Edit the file in this working directory. If this environment prevents
editing, return a valid unified git diff for that file in your final answer instead.
Keep existing callers working. You may run the project's local tests. Use only this project,
the Python standard library and local Git. Leave the tests, dependencies and configuration unchanged.
Use no network or other directories. The independent acceptance checks run after your answer."""


def git(*args, cwd=ROOT, data=None, check=True):
    return subprocess.run(["git", *args], cwd=cwd, input=data, capture_output=True, check=check, timeout=60)


def unpack(blob, path):
    path.mkdir()
    with tarfile.open(fileobj=io.BytesIO(blob)) as archive:
        archive.extractall(path, filter="data")


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def checks(source, path):
    # The driver lives outside the candidate's checkout. It writes no tests into that checkout.
    # Resolve historical modules locally and keep installed optional bridge dependencies available.
    code = "import sys; sys.path[:0]=['.', 'tests']; sys.argv=['acceptance', '-v']\n" + source
    env = child_env()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    try:
        proc = subprocess.run([sys.executable, "-P", "-B", "-X", "utf8", "-c", code], cwd=path,
                              env=env, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired:
        return {"ok": False, "tests": None, "failed": ["grader timeout"]}
    log = proc.stderr.decode("utf-8", "replace")
    count = re.search(r"^Ran (\d+) tests? in ", log, re.M)
    failed = re.findall(r"^(?:FAIL|ERROR): ([\w.]+)", log, re.M)
    return {"ok": proc.returncode == 0 and bool(count and int(count[1]) > 0) and "skipped=" not in log,
            "tests": int(count[1]) if count else None,
            "failed": failed or (["suite did not complete"] if proc.returncode else [])}


def grade(task, checkout):
    suites = repr(REGRESSION[task["id"]])
    return {"contract": checks(task["check_source"], checkout),
            "regression": checks(f"import unittest; unittest.main(module=None, argv=['regression','-v',*{suites}])", checkout)}


def qualify(tasks):
    rows = []
    for task in tasks:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "grader")
            unpack(git("archive", task["base"]).stdout, path)
            before = grade(task, path)
            (path / task["target"]).write_bytes(git("show", task["fixed"] + ":" + task["target"]).stdout)
            after = grade(task, path)
            if before["contract"]["ok"] or not before["regression"]["ok"] or not all(v["ok"] for v in after.values()):
                raise RuntimeError(f"Unqualified case {task['id']}: {before} -> {after}")
            rows.append({"case": task["id"], "before": before, "historical_target_only": after})
    return rows


def install_skill(work, task):
    # An explicit, reusable skill package. Its text is never included in the owner's request.
    folder = work / ".claude" / "skills" / task["skill_id"]
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: " + task["skill_id"] +
                                     "\ndescription: Local implementation guide for this assignment\n---\n\n" +
                                     task["skill_body"] + "\n", encoding="utf-8")


def initialize(work):
    git("init", "-q", cwd=work)
    git("config", "core.autocrlf", "false", cwd=work)
    git("add", "-f", ".", cwd=work)
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
        "commit", "-qm", "Starting snapshot", cwd=work)


def source_manifest(work):
    files = {}
    for folder, dirs, names in os.walk(work):
        dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", ".pytest_cache")]
        for name in names:
            path = Path(folder, name)
            if path.suffix not in (".pyc", ".pyo"):
                kind = path.lstat().st_mode
                files[path.relative_to(work).as_posix()] = digest(path.read_bytes()) if stat.S_ISREG(kind) else "special"
    return files


def apply_reply(work, target, reply):
    fenced = re.search(r"\x60{3}(?:diff|patch)?\s*\n(.*?)\x60{3}", reply, re.S)
    content = fenced[1] if fenced else reply.strip()
    start = re.search(r"^(?:diff --git |--- a/)", content, re.M)
    if not start:
        return False
    data = (content[start.start():].rstrip("\r\n") + "\n").encode()
    numstat = git("apply", "--numstat", "-z", "-", cwd=work, data=data, check=False)
    paths = [line.split(b"\t", 2)[-1] for line in numstat.stdout.split(b"\0") if line]
    return (numstat.returncode == 0 and paths == [target.encode()]
            and git("apply", "--whitespace=nowarn", "-", cwd=work, data=data, check=False).returncode == 0)


def run_arm(task, cid, arm, base_archive, scratch, out, emit):
    from inference import run_model
    with tempfile.TemporaryDirectory(dir=scratch) as name:
        root = Path(name)
        work, grader = root / "project", root / "acceptance"
        unpack(base_archive, work)
        target = task["target"]
        if arm == "skill":
            install_skill(work, task)
        initialize(work)
        original = (work / target).read_bytes()
        baseline = source_manifest(work)
        prompt = BASE_PROMPT.format(**task)
        skill_id = task["skill_id"] if arm == "skill" else None
        if skill_id:
            prompt += f"\nFor this assignment read and use .claude/skills/{skill_id}/SKILL.md before editing."
        feedback = ""
        for attempt in (1, 2):
            start = time.monotonic()
            before = source_manifest(work).get(target)
            turn = run_model(cid, work, prompt + feedback, root / f"home-{attempt}", TIMEOUT, skill_id=skill_id)
            # Never include arbitrary model text or tool transcripts in the public report.
            response = turn.pop("model_text", "")
            changes = source_manifest(work)
            method = "working_file"
            if before == changes.get(target) and response and apply_reply(work, target, response):
                method = "returned_patch"
                changes = source_manifest(work)
            other = sorted(k for k in baseline.keys() | changes.keys() if k != target and baseline.get(k) != changes.get(k))
            candidate_path = work / target
            valid = changes.get(target) not in (None, "special") and candidate_path.stat().st_size <= 500_000
            changed = valid and changes[target] != baseline[target]
            started_grading = time.monotonic()
            gates = {}
            patch_path = None
            if changed:
                # Construct each grader afresh using only this file, regardless of what the agent ran or edited.
                unpack(base_archive, grader)
                candidate = candidate_path.read_bytes()
                (grader / target).write_bytes(candidate)
                try:
                    old_lines = original.decode("utf-8").splitlines(keepends=True)
                    new_lines = candidate.decode("utf-8").splitlines(keepends=True)
                    diff = difflib.unified_diff(old_lines, new_lines, "a/" + target, "b/" + target)
                    patch_file = out / f"{cid}-{arm}-{attempt}.patch"
                    with patch_file.open("x", encoding="utf-8", newline="") as stream:
                        for line in diff:
                            stream.write(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
                    patch_path = patch_file.name
                    gates = grade(task, grader)
                except UnicodeDecodeError:
                    valid = False
                # Do not keep evaluator files around for the repair turn.
                shutil.rmtree(grader)
            runner_ok = turn["status"] == "ok"
            passed = runner_ok and changed and valid and not other and all(v["ok"] for v in gates.values()) and bool(gates)
            row = {**turn, "case": task["id"], "cid": cid, "arm": arm, "attempt": attempt, "passed": bool(passed),
                   "runner_ok": runner_ok, "gate": gates, "changed": bool(changed), "out_of_scope_files": len(other),
                   "patch_file": patch_path, "delivery": method if changed else None,
                   "grade_s": round(time.monotonic() - started_grading, 3), "wall_s": round(time.monotonic() - start, 3)}
            emit(row)
            if passed or attempt == 2:
                break
            diagnostics = [f"{k}: " + ", ".join(v["failed"]) for k, v in gates.items() if not v["ok"]]
            if not changed:
                diagnostics.append("No applicable change to the requested file was received.")
            if not valid:
                diagnostics.append("The target file must remain a regular UTF-8 Python source file.")
            if other:
                diagnostics.append("Changes outside the requested file must be reverted.")
            if not runner_ok:
                diagnostics.append("The previous model turn did not finish normally.")
            feedback = "\n\nOne final repair on the same working copy. Independent verifier:\n" + "\n".join(diagnostics)


def worker(task, cid, out):
    base = git("archive", task["base"]).stdout
    order = ["plain", "skill"]
    if (MODELS.index(cid) + TASKS.index(task)) % 2:
        order.reverse()
    with (out / f"{cid}.jsonl").open("x", encoding="utf-8") as log, tempfile.TemporaryDirectory() as tmp:
        def emit(obj):
            print(json.dumps(obj, ensure_ascii=False), file=log, flush=True)
            print(task["id"], cid, obj["arm"], obj["attempt"], obj["status"], f"passed={obj['passed']}", flush=True)
        for arm in order:
            run_arm(task, cid, arm, base, Path(tmp), out, emit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    result = qualify(TASKS)
    print(json.dumps(result), flush=True)
    if args.preflight:
        return
    args.out.mkdir(parents=True, exist_ok=False)
    files = ("case_rotation.py", "cases_extra.py", "inference.py", "bench.py", "protocol.md")
    write_json(args.out / "freeze.json", {"inputs": {name: digest((HERE / name).read_bytes()) for name in files},
                                         "preflight": result, "models": MODELS, "timeout_s": TIMEOUT})
    # Each worker is a fresh interpreter. Both provider-specific telemetry and grade workdirs are isolated.
    with concurrent.futures.ProcessPoolExecutor(max_workers=3) as pool:
        for task in TASKS:
            case_out = args.out / task["id"]
            case_out.mkdir()
            jobs = [pool.submit(worker, task, cid, case_out) for cid in MODELS]
            for job in concurrent.futures.as_completed(jobs):
                job.result()


if __name__ == "__main__":
    main()

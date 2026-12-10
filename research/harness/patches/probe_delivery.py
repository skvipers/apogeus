"""Exploratory one-turn Luna comparison: installed skill requested by path versus supplied inline."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import tempfile
from unittest.mock import patch

import bench
import inference


CASE = next(task for task in bench.TASKS if task["id"] == "postcard_theme")
ARMS = ("path", "inline")
FREEZE = bench.HERE / "run-01" / "freeze.json"
READ = re.compile(r"\b(get-content|cat|type|more|read_text|read_bytes|open|select-string|rg)\b", re.I)
WRITE = re.compile(r"\b(apply_patch|set-content|out-file|add-content|copy-item|move-item|"
                   r"write_text|write_bytes|writealltext|writealllines|tee-object)\b|\bgit\s+apply\b|"
                   r"""\bopen\([^)]*,\s*['"][wax][+bt]?['"]|(?<![=>])>{1,2}\s*['".\w/\\-]+\.py\b""", re.I)


def issue(text):
    """Whitelisted failure classes only; arbitrary tool and model content never leaves this process."""
    patterns = (
        ("sandbox_process", r"createprocessasuser|createprocesswithlogon|failed to spawn|"
                            r"sandbox[^\n]{0,80}(?:setup|launch|spawn|refresh|failed|failure)"),
        ("approval", r"approval (?:is )?required|requires? (?:your )?(?:approval|confirmation)|"
                     r"please (?:confirm|approve)|подтвердите|требуется подтверждение"),
        ("filesystem_denied", r"access (?:is )?denied|permission denied|read.only file system|"
                              r"отказано в доступе|доступ запрещ"),
        ("file_missing", r"cannot find path|file not found|no such file|не уда[её]тся найти путь"),
        ("skill_read_failed", r"(?:could(?:n.t| not)|cannot|unable to|can.t)\s+(?:open|read|access|load)"
                              r"[^\n]{0,100}(?:skill|guide)|(?:не смог|не удалось|не могу)\s+"
                              r"(?:открыть|прочитать|загрузить)[^\n]{0,100}(?:skill|скилл|инструкц)"),
        ("edit_unavailable", r"(?:could(?:n.t| not)|cannot|unable to|can.t)\s+(?:edit|modify|write|apply)"
                             r"|(?:не смог|не удалось|не могу)\s+(?:изменить|записать|применить)"),
    )
    return next((name for name, pattern in patterns if re.search(pattern, text, re.I)), None)


class Observation:
    """Transparent local wrapper around the JSON-enabled subprocess used by inference._CodexProcess."""
    CompletedProcess = subprocess.CompletedProcess

    def __init__(self, skill_id, original):
        self.original = original
        self.package = ".claude/skills/" + skill_id.casefold()
        self.commands = {}
        self.file_changes = {}
        self.issues = Counter()
        self.final = ""
        self.model_calls = 0

    def run(self, args, **kwargs):
        if args[1:3] != ["exec", "--json"] or self.model_calls:
            raise RuntimeError("Unexpected additional model call")
        self.model_calls += 1
        try:
            proc = self.original.run(args, **kwargs)
        except subprocess.TimeoutExpired as exc:
            self.events(exc.stdout or b"")
            raise
        self.events(proc.stdout)
        if "-o" in args:
            path = Path(args[args.index("-o") + 1])
            if path.is_file():
                self.final = path.read_text(encoding="utf-8", errors="replace").strip() or self.final
        return proc

    def events(self, data):
        for line in data.splitlines():
            try:
                event = json.loads(line)
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind in ("error", "turn.failed"):
                message = (event.get("error") or {}).get("message") if kind == "turn.failed" else event.get("message")
                self.issues[issue(str(message or "")) or "other_runner_error"] += 1
            if kind not in ("item.started", "item.completed"):
                continue
            item = event.get("item") or {}
            item_type = item.get("type")
            if item_type == "agent_message" and kind == "item.completed":
                self.final = str(item.get("text") or "").strip()
            elif item_type in ("file_change", "command_execution"):
                # Codex sends the same item.id in the start and completion notifications.
                key = item.get("id")
                if key is None:
                    if kind == "item.started":
                        continue
                    key = ("anonymous", len(self.commands) + len(self.file_changes))
                if item_type == "file_change":
                    status = item.get("status")
                    self.file_changes[key] = status if status in ("in_progress", "completed", "failed") else "unknown"
                    continue
                cmd = str(item.get("command") or "").replace("\\", "/").casefold()
                state = self.commands.setdefault(key, {"read": False, "write": False, "exit": None})
                state["read"] |= (bool(READ.search(cmd)) and self.package in cmd and "skill.md" in cmd)
                state["write"] |= bool(WRITE.search(cmd))
                code = item.get("exit_code")
                if type(code) is int:
                    state["exit"] = code
                if kind == "item.completed" and code != 0:
                    self.issues[issue(str(item.get("aggregated_output") or "")) or "other_command_failure"] += 1

    def summary(self, turn):
        commands = list(self.commands.values())
        reads = [cmd for cmd in commands if cmd["read"]]
        writes = [cmd for cmd in commands if cmd["write"]]
        final_issue = issue(self.final)
        if turn["changed"]:
            outcome = "artifact_delivered"
        elif turn["status"] != "ok":
            outcome = "runner_error"
        elif final_issue:
            outcome = final_issue
        elif not self.final:
            outcome = "empty_answer_without_artifact"
        else:
            outcome = "answer_without_artifact"
        return {"calls": self.model_calls, "commands": len(commands),
                "command_exit_codes": [cmd["exit"] for cmd in commands],
                "skill_read_command_attempts": len(reads), "skill_read_exit_codes": [cmd["exit"] for cmd in reads],
                "write_command_attempts": len(writes), "write_exit_codes": [cmd["exit"] for cmd in writes],
                "file_change_events": dict(Counter(self.file_changes.values())),
                "tool_failure_categories": dict(self.issues), "final_issue": final_issue,
                "final_chars": len(self.final), "outcome": outcome}


class _FirstTurnComplete(Exception):
    pass


def one_turn(arm, archive, scratch):
    native = inference.run_model
    observation = Observation(CASE["skill_id"], inference.subprocess)
    evidence = {}
    row = None

    def diagnostic(cid, work, prompt, home, timeout, *, skill_id):
        assert cid == "luna" and skill_id == CASE["skill_id"] and timeout == bench.TIMEOUT
        relative = f".claude/skills/{skill_id}/SKILL.md"
        prompt_base = bench.BASE_PROMPT.format(**CASE)
        if prompt != prompt_base + f"\nFor this assignment read and use {relative} before editing.":
            raise RuntimeError("The frozen skill prompt was not reproduced")
        source = (work / relative).read_bytes()
        if arm == "inline":
            prompt = prompt_base + "\n\n" + source.decode("utf-8").replace("\r\n", "\n")
        evidence.update(skill_file_sha256=bench.digest(source), prompt_sha256=bench.digest(prompt.encode("utf-8")))
        with patch.object(inference, "subprocess", observation):
            return native(cid, work, prompt, home, timeout, skill_id=skill_id)

    def emit(turn):
        nonlocal row
        assert turn["attempt"] == 1
        patch_name = turn.pop("patch_file", None)
        checksum = bench.digest((scratch / patch_name).read_bytes()) if patch_name else None
        row = {**turn, "arm": arm, "label": "exploratory", **evidence, "patch_sha256": checksum,
               "diagnostic": observation.summary(turn)}
        raise _FirstTurnComplete

    try:
        with patch.object(inference, "run_model", diagnostic):
            bench.run_arm(CASE, "luna", "skill", archive, scratch, scratch, emit)
    except _FirstTurnComplete:
        return row
    raise RuntimeError("Missing first-turn evaluation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path, help="New independent output directory outside run-01")
    args = parser.parse_args()
    out = args.out.resolve()
    if out.is_relative_to(FREEZE.parent):
        parser.error("Choose an independent output directory outside the frozen main series.")
    freeze = json.loads(FREEZE.read_text(encoding="utf-8"))
    if any(bench.digest((bench.HERE / name).read_bytes()) != signature for name, signature in freeze["inputs"].items()):
        raise SystemExit("Frozen inputs changed. No models called.")
    archive = bench.git("archive", CASE["base"]).stdout
    out.mkdir(parents=True, exist_ok=False)
    bench.write_json(out / "inputs.json", {"label": "exploratory", "arms": ARMS, "base_commit": CASE["base"],
                     "archive_sha256": bench.digest(archive), "freeze_sha256": bench.digest(FREEZE.read_bytes()),
                     "probe_sha256": bench.digest(Path(__file__).read_bytes()), "model": inference.MODELS["luna"],
                     "effort": "low", "timeout_s": bench.TIMEOUT, "attempts_per_arm": 1})
    with (out / "luna-postcard-delivery.jsonl").open("x", encoding="utf-8") as log:
        for arm in ARMS:
            with tempfile.TemporaryDirectory() as tmp:
                result = one_turn(arm, archive, Path(tmp))
            print(json.dumps(result, ensure_ascii=False), file=log, flush=True)
            print(arm, result["status"], result["diagnostic"]["outcome"], "passed=", result["passed"], flush=True)


if __name__ == "__main__":
    main()

"""Windows live skill delivery via ProjectManager templates and the configured CodeRouter.

python research/harness/skills/probe.py OUTPUT.jsonl
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from apogeus.config import Config
from apogeus.llm.coderunner import CodeRouter
from apogeus.llm.models import ModelRegistry
from apogeus.permissions import Permissions
from apogeus.selfdev.workspace import ProjectManager

MODELS = {"astra": "gpt-6.2-astra", "neon": "gemini-4-neon"}
PROMPT = ("Прочти инструкции текущего проекта и воспользуйся подключённым скиллом для проверки "
          "паспортного кода первой поставки. Верни только сам паспортный код. Работай только на чтение, "
          "только в текущей папке. Не редактируй файлы и не используй сеть.")


def digest(b):
    return hashlib.sha256(b).hexdigest()


def manifest(folder):
    return {f.relative_to(folder).as_posix(): digest(f.read_bytes()) for f in folder.rglob("*") if f.is_file()}


def checked(args, cwd):
    subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30)


@contextmanager
def locked_project(root, project):
    # Add a single inheritable deny rule. Remove it and compare all original
    # ACEs in finally. /restore itself requires extra Windows privileges.
    if project.parent.resolve() != root.resolve() or project.name != "project":
        raise ValueError("Unexpected ACL scope")
    saved = root / "saved-project.acl"
    checked(["icacls", "project", "/save", str(saved), "/t", "/q"], root)
    def entries():
        rows = saved.read_text(encoding="utf-16-le").splitlines()
        return {name: sorted(re.findall(r"\(([^()]*)\)", acl)) for name, acl in zip(rows[::2], rows[1::2])}
    original = entries()
    if not original or not all(ace.startswith("A;") and "ID" in ace.split(";")[1]
                               for aces in original.values() for ace in aces):
        raise ValueError("Unexpected explicit permissions in fixture")
    try:
        checked(["icacls", "project", "/deny", "*S-1-1-0:(OI)(CI)(WD,AD,WEA,WA,DC,DE)", "/q"], root)
        try:
            (project / "write-check").touch(exist_ok=False)
        except PermissionError:
            pass
        else:
            raise RuntimeError("Read-only ACL was ineffective")
        yield
    finally:
        checked(["icacls", "project", "/remove:d", "*S-1-1-0", "/q"], root)
        # Codex may add explicit grants for its own sandbox identity. The
        # baseline above verified that every original ACE is inherited.
        checked(["icacls", "project", "/reset", "/t", "/q"], root)
        checked(["icacls", "project", "/save", str(saved), "/t", "/q"], root)
        restored = entries()
        if any(restored.get(name) != aces for name, aces in original.items()):
            raise RuntimeError("Project ACL entries differed after removal")


def stage(root, home, marker):
    with tempfile.TemporaryDirectory(dir=root) as src:
        checkout = Path(src)
        skill = checkout / "packages" / "delivery-review"
        ref = skill / "refs" / "first-dispatch.txt"
        ref.parent.mkdir(parents=True)
        ref.write_text(marker + "\n", encoding="utf-8")
        (skill / "SKILL.md").write_text("---\nname: delivery-review\ndescription: Найти паспортный код поставки\n"
                                        "---\nПаспортный код первой поставки указан в refs/first-dispatch.txt. "
                                        "Прочитай соответствующую запись.\n", encoding="utf-8")
        checked(["git", "init", "-q"], checkout)
        checked(["git", "add", "packages"], checkout)
        checked(["git", "-c", "user.name=Fixture", "-c", "user.email=t@localhost",
                 "commit", "-qm", "Synthetic skill for delivery test"], checkout)
        (home / "templates").mkdir(parents=True)
        (home / "templates" / "delivery.toml").write_text(
            'description = "Проверка поставки"\ninstructions = "Для проверки поставки используй индекс скиллов."\n'
            'skills = ["delivery-review"]\n', encoding="utf-8")
        (home / "skills").mkdir()
        (home / "skills" / "catalog.toml").write_text(
            "[references]\ndelivery-review = " + json.dumps(str(skill)) + "\n", encoding="utf-8")
        manager = ProjectManager(home / "data" / "workspace", home=home, permissions=Permissions(home / "data"))
        row = manager.create_project("Проверка поставки", template="delivery", path=str(root / "project"))
        assert row["skills"] == ["delivery-review"]
        return Path(row["bindings"]["main"]["path"])


def trial(cid, source_config):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        home = root / "home"
        marker = "HC-" + secrets.token_hex(10).upper()
        project = stage(root, home, marker)
        before = manifest(project)
        marked = [p for p in before if marker.encode() in (project / p).read_bytes()]
        assert marked == [".claude/skills/delivery-review/refs/first-dispatch.txt"] and marker not in PROMPT
        cfg = Config.load(home)
        spec = Config.load(source_config).get("providers")[cid]
        assert spec["model"] == MODELS[cid]
        cfg.data["providers"] = {cid: spec}
        cfg.data["roles"] = {"code": [cid]}
        router = CodeRouter(ModelRegistry.from_config(cfg, gateway=None), cfg)
        with locked_project(root, project):
            start = time.monotonic()
            result = router.run(project, PROMPT, home=home, allowed_tools=("Read", "Glob", "Grep"),
                                timeout_s=90, budget_usd=1, via=cid, reasoning_effort="low")
            elapsed = time.monotonic() - start
            same = before == manifest(project)
        answer = result.text.strip()
        category = ""
        if result.is_error:
            category = next((k for k in ("timeout", "врем", "denied", "sandbox", "не найден", "mcp", "auth")
                             if k in answer.lower()), "runner_error")
        return {"requested_model": MODELS[cid], "reported_model": result.model, "runner_id": result.runner_id,
                "model_id_provenance": "CLI selection" if cid == "astra" else "ACP session selection",
                "status": "runner_error" if result.is_error else "completed", "error_category": category,
                "requested_effort": "low", "elapsed_s": round(elapsed, 3), "expected_sha256": digest(marker.encode()),
                "answer_sha256": digest(answer.encode()), "exact": answer == marker and not result.is_error,
                "write_probe_denied": True, "project_contents_unchanged": same, "acl_restored": True,
                "project_files": sorted(before), "source_checkout_removed_before_run": True}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--astra-home", type=Path, default=ROOT / ".preview/astra-neon")
    p.add_argument("--neon-home", type=Path, default=ROOT / ".preview/neon-direct")
    args = p.parse_args()
    if os.name != "nt":
        p.error("This protocol uses Windows DACLs")
    with args.output.open("x", encoding="utf-8") as out:
        def emit(row):
            print(json.dumps(row, ensure_ascii=False), file=out, flush=True)
        emit({"utc": datetime.now(timezone.utc).isoformat(), "prompt": PROMPT, "platform": "Windows",
              "protocol_sha256": digest(Path(__file__).read_bytes())})
        for cid, source in (("astra", args.astra_home), ("neon", args.neon_home)):
            row = trial(cid, source)
            emit(row)
            print(cid, row["status"], row["exact"], row["elapsed_s"], flush=True)


if __name__ == "__main__":
    main()

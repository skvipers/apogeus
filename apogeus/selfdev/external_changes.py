"""Передача зафиксированного патча в локальную очередь Omi."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from ..modsystem.manifest import Manifest

SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
REQUEST_ID = re.compile(r"[0-9a-f]{32}\Z")
MAX_BUNDLE = 32 * 1024 * 1024
MAX_MANIFEST = 32 * 1024
PROTECTED_CORE_FILES = frozenset({"tools/supervisor.py", "tools/deploy.py"})


class ProtectedEditError(ValueError):
    """A submitted change crosses the release edit policy."""


def transfer_git(repo: Path, *args, data: bytes | None = None) -> bytes:
    # An incoming bundle contains Git objects only. Transport and checkout calls
    # do not inherit external Git commands from environment or user config.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    command = ["git", "-C", str(repo), "-c", f"core.hooksPath={os.devnull}",
               "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false", "-c", "submodule.recurse=false",
               "-c", "fetch.recurseSubmodules=false", "-c", "protocol.allow=never",
               "-c", "protocol.file.allow=always", *args]
    result = subprocess.run(command, input=data, capture_output=True, env=env, timeout=90,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()[-350:]
        raise ValueError(f"git {args[0]}: {detail or 'операция не выполнена'}")
    return result.stdout


def sha(repo: Path, ref: str) -> str:
    return transfer_git(repo, "rev-parse", "--verify", "--end-of-options",
                        ref + "^{commit}").decode("ascii").strip()


def protected_edit_violations(repo: Path, changed_files: list[str]) -> list[str]:
    """Check release paths, including both names of a rename and deleted manifests."""
    violations = []
    seen_modules = set()
    paths = {path.replace("\\", "/").casefold() for path in changed_files}
    for rel in sorted(paths):
        if rel in PROTECTED_CORE_FILES:
            violations.append(f"защищённый файл ядра «{rel}» нельзя изменять")
            continue
        parts = rel.split("/")
        if len(parts) < 2 or parts[0] != "modules":
            continue
        if parts[1] in ("system", "installed"):
            tier = parts[1]
            mid = parts[2] if len(parts) > 2 else tier
            key = tuple(parts[:3])
        else:
            mid = parts[1]
            key = tuple(parts[:2])
            if key in seen_modules:
                continue
            manifest = repo / "modules" / mid / "module.toml"
            if f"modules/{mid}/module.toml" in paths:
                # The old name remains in the diff even when the candidate removed the manifest.
                tier = None
            elif manifest.is_file():
                try:
                    ordinary(repo / "modules", directory=True)
                    ordinary(manifest.parent, directory=True)
                    ordinary(manifest)
                    tier = Manifest.load(manifest, origin="release").tier
                except ValueError:
                    # A link or malformed manifest cannot make a release module editable.
                    tier = None
            else:
                continue
        if key in seen_modules:
            continue
        seen_modules.add(key)
        if tier == "system":
            violations.append(f"системный модуль «{mid}» нельзя изменять")
        elif tier == "installed":
            violations.append(f"подключаемый модуль «{mid}» нельзя менять напрямую "
                              f"(сначала переведите в самописный: /modules fork {mid})")
        else:
            violations.append(f"защищённый релизный модуль «{mid}» нельзя изменять")
    return violations


def patch_edit_violations(worktree: Path, base: str, candidate: str) -> list[str]:
    paths = transfer_git(worktree, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                         "--ignore-submodules=none", "--name-only", "-z", base, candidate, "--")
    return protected_edit_violations(worktree, os.fsdecode(paths).split("\0"))


def check_patch_policy(worktree: Path, base: str, candidate: str):
    errors = patch_edit_violations(worktree, base, candidate)
    if errors:
        raise ProtectedEditError("; ".join(errors))


def validate_manifest(raw, request_id: str) -> dict:
    if not isinstance(raw, dict) or raw.get("schema") != 1 or raw.get("id") != request_id:
        raise ValueError("неизвестный формат заявки")
    fields = {"title": 80, "summary": 2500, "agent": 40, "task": 64}
    clean = {"id": request_id}
    for key, limit in fields.items():
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(f"некорректное поле {key}")
        clean[key] = value.strip()
    if any(c in clean["title"] for c in "\r\n"):
        raise ValueError("название должно занимать одну строку")
    for key in ("base", "commit"):
        value = raw.get(key)
        if not isinstance(value, str) or not SHA.fullmatch(value):
            raise ValueError(f"{key} должен быть полным SHA коммита")
        clean[key] = value
    if clean["base"] == clean["commit"]:
        raise ValueError("в заявке нет коммитов")
    return clean


def ordinary(path: Path, *, directory=False):
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (not valid or stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"{path.name}: ожидается обычная папка или файл без ссылки")
    return info


def read_request(root: Path, request_id: str) -> tuple[dict, Path]:
    if not REQUEST_ID.fullmatch(request_id):
        raise ValueError("некорректный ID заявки")
    folder = root / request_id
    ordinary(folder, directory=True)
    manifest, bundle = folder / "request.json", folder / "change.bundle"
    if ordinary(manifest).st_size > MAX_MANIFEST or ordinary(bundle).st_size > MAX_BUNDLE:
        raise ValueError("заявка превышает размер, допустимый для очереди")
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    return validate_manifest(raw, request_id), bundle


def publish(root: Path, repo: Path, base: str, *, agent: str, task: str, title: str, summary: str) -> dict:
    if transfer_git(repo, "status", "--porcelain"):
        raise ValueError("закоммить изменения в рабочей копии перед передачей")
    base_sha, commit = sha(repo, base), sha(repo, "HEAD")
    transfer_git(repo, "merge-base", "--is-ancestor", base_sha, commit)
    request_id = uuid4().hex
    data = {"schema": 1, "id": request_id, "agent": agent, "task": task,
            "title": title, "summary": summary, "base": base_sha, "commit": commit}
    validate_manifest(data, request_id)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".submit-", dir=root) as staging:
        folder = Path(staging) / "request"
        folder.mkdir()
        bundle = folder / "change.bundle"
        transfer_git(repo, "bundle", "create", str(bundle.resolve()), "HEAD", "^" + base_sha)
        if bundle.stat().st_size > MAX_BUNDLE:
            raise ValueError("Git bundle больше 32 МБ")
        # HEAD may have moved while another process was preparing the bundle.
        if transfer_git(repo, "bundle", "list-heads", str(bundle.resolve()), "HEAD").split() != [
            commit.encode("ascii"), b"HEAD",
        ]:
            raise ValueError("HEAD изменился при упаковке")
        (folder / "request.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        folder.rename(root / request_id)
    return data


def write_receipt(folder: Path, **fields):
    ordinary(folder, directory=True)
    # Unique temp file stays invisible to readers until atomic replace.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as out:
        json.dump({"ts": round(time.time()), **fields}, out, ensure_ascii=False)
    tmp = Path(out.name)
    try:
        for attempt in range(5):
            try:
                tmp.replace(folder / "receipt.json")
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.04)
    finally:
        tmp.unlink(missing_ok=True)


def request_ids(root: Path):
    if root.is_dir():
        entries = []
        for p in root.iterdir():
            if not REQUEST_ID.fullmatch(p.name):
                continue
            try:
                entries.append((p.lstat().st_mtime_ns, p.name))
            except FileNotFoundError:
                continue  # Another process removed the entry between directory listing and stat
        return [name for _, name in sorted(entries)]
    return []


def prepare(repo: Path, prod: str, worktree: Path, request: dict, bundle: Path) -> tuple[str, str, str]:
    """Применить разницу base..commit к prod. На конфликте исходный патч остаётся в очереди."""
    keys = transfer_git(repo, "config", "--null", "--name-only", "--list").decode("utf-8", "replace").split("\0")
    if any(re.fullmatch(r"filter\..+\.(?:clean|smudge|process)|merge\..+\.driver", key) for key in keys):
        raise ValueError("в репозитории задан внешний Git-фильтр или merge-драйвер, подготовка требует чистых настроек Git")
    prod_sha = sha(repo, f"refs/tags/{prod}")
    base, commit = request["base"], request["commit"]
    if transfer_git(repo, "bundle", "list-heads", str(bundle), "HEAD").split() != [
        commit.encode("ascii"), b"HEAD",
    ]:
        raise ValueError("HEAD в пакете отличается от заявки")
    transfer_git(repo, "merge-base", "--is-ancestor", base, prod_sha)
    transfer_git(repo, "bundle", "verify", str(bundle))
    transfer_git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--", str(bundle), "HEAD")
    transfer_git(repo, "merge-base", "--is-ancestor", base, commit)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    transfer_git(repo, "worktree", "add", "--detach", str(worktree), prod_sha)
    try:
        check_patch_policy(worktree, base, commit)
        patch = transfer_git(repo, "diff", "--binary", "--no-ext-diff", "--no-textconv", base, commit)
        if not patch:
            raise ValueError("изменений между base и commit нет")
        transfer_git(worktree, "apply", "--index", "--3way", "-", data=patch)
        if not transfer_git(worktree, "diff", "--cached", "--stat"):
            raise ValueError("этот патч уже есть в рабочем релизе")
        transfer_git(worktree, "-c", "user.name=APOGEUS intake", "-c", "user.email=apogeus@localhost",
                     "commit", "--no-gpg-sign", "-qm", f"Внешний патч {commit}")
        candidate = sha(worktree, "HEAD")
        check_patch_policy(worktree, prod_sha, candidate)
        changes = transfer_git(worktree, "diff", "--stat", "--no-ext-diff", prod_sha, candidate)
        return prod_sha, candidate, changes.decode("utf-8", "replace")
    except Exception:
        transfer_git(repo, "worktree", "remove", "--force", str(worktree))
        raise

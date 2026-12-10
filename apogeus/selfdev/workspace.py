"""Модуль управления проектами (доработка №116): стабильные ID проектов и чатов,
привязки к папкам на разных машинах, эксклюзивная блокировка папки на запись,
смена модели между запусками с portable handoff, подтверждение каждого запуска
и перенос чата между машинами.

Только стандартная библиотека Python 3.11+.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable
from ..runtime.diagnostics import report_problem

from ..llm.models import DEFAULT_CAPABILITIES, SUPPORTED_KINDS, clean_connection_spec
from ..llm.model_catalog import NEON_THOUGHT_LEVELS
from ..llm.coderunner import CodexCodeRunner
from ..llm.provider_installer import catalog_options, managed_info
from ..llm.providers import ProviderError
from ..permissions import Action, Level, Outcome, Permissions, Risk
from ..runtime.jsonstore import JsonStore
from ..runtime.proc import NO_WINDOW
from .patch_evidence import normalize_patch, run_patch
from .project_templates import ProjectTemplates, publish_new_directory, recover_template_projects, staged_identity

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
THREAD_STATUSES = ("active", "running", "waiting_decision", "settled", "archived")
MACHINE_STATUSES = ("online", "offline", "unknown")
MAX_MESSAGES_PER_THREAD = 200
MAX_RUNS_PER_THREAD = 50
PRESENCE_TTL_S = 90.0
DEFAULT_THREAD_EFFORTS = ("low", "medium", "high", "xhigh")


class WorkspaceError(ValueError):
    """Базовая ошибка модуля управления проектами."""

    code = "workspace_error"


class MachineOfflineError(WorkspaceError):
    """Целевая машина недоступна — задача в очередь не ставится."""

    code = "machine_offline"

    def __init__(self, machine_id: str, machine: dict, message: str = ""):
        self.machine_id = machine_id
        self.machine = dict(machine)
        super().__init__(
            message or f"Машина «{machine_id}» сейчас недоступна ({machine.get('status', 'offline')}). "
            f"Задача в очередь не поставлена. Перепроверить: /pm machine check {machine_id}"
        )


class FolderBusyError(WorkspaceError):
    """Рабочая папка занята другим активным запуском с правом записи."""

    code = "folder_busy"

    def __init__(self, lock: dict, message: str = ""):
        self.lock = dict(lock)
        super().__init__(
            message or f"Папка «{lock.get('folder_path')}» на машине «{lock.get('machine_id')}» сейчас занята "
            f"чатом {lock.get('thread_id')} («{lock.get('thread_title')}», проект {lock.get('project_id')}). "
            f"Дождись завершения и повтори запуск."
        )


class AmbiguousTargetError(WorkspaceError):
    """Нельзя однозначно определить проект или чат — требуется уточнение владельца."""

    code = "ambiguous_target"

    def __init__(self, kind: str, candidates: list[dict], message: str = ""):
        self.kind = kind
        self.candidates = list(candidates)
        names = ", ".join(f"{c.get('id')} ({c.get('label')})" for c in self.candidates[:6])
        super().__init__(
            message or f"Неоднозначный выбор ({kind}): подходят {names}. Уточни конкретный проект или чат."
        )


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def normalize_folder(path: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    norm = os.path.normpath(raw).replace("\\", "/")
    if len(norm) > 1 and norm.endswith("/") and not norm.endswith(":/"):
        norm = norm.rstrip("/")
    return norm.lower() if (os.name == "nt" or re.match(r"^[a-zA-Z]:/", norm)) else norm


def lock_key(machine_id: str, folder_path: str) -> str:
    return f"{machine_id.strip().lower()}::{normalize_folder(folder_path)}"


def binding_paths(binding: dict) -> list[str]:
    return [binding["path"], *binding.get("additional_paths", [])] if binding.get("path") else []


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s[:28] or "project"


def _git(cwd: Path, *args: str, timeout: int = 12) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(cwd), *args],
            capture_output=True,
            timeout=timeout,
            creationflags=NO_WINDOW,
        )
        out = proc.stdout.decode("utf-8", "replace")
        return proc.returncode, out if "-z" in args else out.rstrip("\r\n")
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def _git_status(folder: Path) -> list[str] | None:
    # Porcelain -z yields repository-relative names, including spaces, quotes and Unicode.
    rc, entries = _git(folder, "status", "--porcelain=v1", "--no-renames", "--untracked-files=all", "-z", "--", ".")
    return None if rc else [entry for entry in entries.split("\0") if entry]


def git_inspect_dir(path: Path | str) -> dict:
    """Безопасная инспекция локальной папки и её git-состояния (ветка, незакоммиченные правки)."""
    p = Path(path)
    if not path or not p.is_dir():
        return {"exists": False, "is_git": False, "branch": "", "dirty_count": 0, "dirty_files": [], "head": ""}
    rc, branch = _git(p, "branch", "--show-current")
    rc_top, _ = _git(p, "rev-parse", "--is-inside-work-tree")
    if rc_top != 0:
        return {"exists": True, "is_git": False, "branch": "", "dirty_count": 0, "dirty_files": [], "head": ""}
    dirty_lines = _git_status(p)
    dirty_files = [entry[3:] for entry in (dirty_lines or [])[:40]]
    _, head = _git(p, "rev-parse", "--short=8", "HEAD")
    return {
        "exists": True,
        "is_git": True,
        "branch": branch or "(detached)",
        "dirty_count": len(dirty_lines) if dirty_lines is not None else None,
        "dirty_files": dirty_files,
        "head": head,
    }


def _default_state() -> dict:
    hostname = socket.gethostname()
    return {
        "version": 1,
        "machines": {
            "main": {
                "id": "main",
                "label": f"Основной ПК ({hostname})" if hostname else "Основной ПК",
                "kind": "local",
                "status": "online",
                "status_detail": f"эта машина ({hostname})" if hostname else "эта машина",
                "hostname": hostname,
                "host": "",
                "latency_ms": 0,
                "checked_at": utc_now(),
            }
        },
        "projects": {},
        "threads": {},
        "locks": {},
    }


def _parse_host_port(raw_host: str) -> tuple[str, int | None]:
    h = str(raw_host or "").strip()
    if not h:
        return "", None
    if "://" in h:
        parsed = urllib.parse.urlparse(h)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return host, port
    if h.startswith("[") and "]" in h:
        end = h.find("]")
        host = h[1:end]
        rest = h[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, None
    if h.count(":") == 1:
        host, p = h.split(":", 1)
        if p.isdigit():
            return host.strip(), int(p)
    return h, None


def probe_remote_machine(raw_host: str, *, timeout: float = 1.8) -> tuple[str, str, int | None]:
    """Автоматическая проверка доступности удалённой машины (TCP/URL или ping).

    Возвращает (status, detail, latency_ms).
    """
    host, explicit_port = _parse_host_port(raw_host)
    if not host:
        return "unknown", "адрес не указан", None

    if explicit_port is not None:
        t0 = time.monotonic()
        try:
            with socket.create_connection((host, explicit_port), timeout=timeout):
                ms = max(1, int((time.monotonic() - t0) * 1000))
                return "online", f"TCP :{explicit_port} · {ms} мс", ms
        except OSError:
            return "offline", f"порт {explicit_port} не отвечает", None

    for port in (22, 8765, 445, 3389):
        t0 = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=min(0.6, timeout)):
                ms = max(1, int((time.monotonic() - t0) * 1000))
                return "online", f"TCP :{port} · {ms} мс", ms
        except OSError:
            continue

    # Fallback to system ping (1 packet, short timeout)
    t0 = time.monotonic()
    cmd = ["ping", "-n", "1", "-w", str(int(timeout * 1000)), host] if os.name == "nt" else ["ping", "-c", "1", "-W", "2", host]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 2.0, creationflags=NO_WINDOW)
        if proc.returncode == 0:
            ms = max(1, int((time.monotonic() - t0) * 1000))
            return "online", f"ping · {ms} мс", ms
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "offline", "не отвечает", None


def git_snapshot(folder: Path) -> tuple[str, dict] | None:
    state = {}
    rc, root = _git(folder, "rev-parse", "--show-toplevel")
    if rc:
        return None
    entries = _git_status(folder)
    if entries is None:
        return None
    for entry in entries:
        name = entry[3:]
        try:
            info = (Path(root) / name).lstat()
            state[name] = (entry[:2], info.st_size, info.st_mtime_ns)
        except OSError:
            state[name] = "deleted"
    _, head = _git(folder, "rev-parse", "--verify", "--quiet", "HEAD")
    return head, state


def changed_since(folder: Path, before: tuple[str, dict] | None) -> list[str]:
    if before is None:
        return []
    after = git_snapshot(folder)
    if after is None:
        return []
    old_head, old_files = before
    head, files = after
    changed = {name for name in old_files.keys() | files.keys() if old_files.get(name) != files.get(name)}
    if head and head != old_head:
        if old_head:
            _, names = _git(folder, "diff", "--no-relative", "--no-renames", "--name-only", "-z", old_head, head, "--", ".")
        else:
            _, names = _git(folder, "ls-tree", "-r", "--full-name", "--name-only", "-z", head, "--", ".")
        changed.update(name for name in names.split("\0") if name)
    return sorted(changed)[:60]


def _fingerprint(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(str(p or "").encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def execute_project_task(router, folder, prompt, *, patch, home, allowed_tools, budget_usd,
                         via=None, reasoning_effort="", stop=None, review=False):
    """Run on the machine that owns the folder. A diagnostic uses the same connection."""
    before = git_snapshot(folder)
    deadline = time.monotonic() + 900
    results = []

    def invoke(message):
        connection = via
        timeout, budget = 900, budget_usd
        if results:
            connection = results[0].runner_id or via
            timeout = min(60, int(deadline - time.monotonic()))
            budget = min(0.20, budget_usd - results[0].cost_usd)
            if not connection or timeout <= 0 or budget <= 0 or (stop and stop.is_set()):
                raise RuntimeError("Диагностика недоступна для этого запуска.")
        result = router.run(folder, message, home=home, via=connection,
                            allowed_tools=allowed_tools, timeout_s=timeout, budget_usd=budget,
                            **({"reasoning_effort": reasoning_effort} if reasoning_effort else {}),
                            **({"review": True} if review and patch is None else {}), **({"stop": stop} if stop else {}))
        results.append(result)
        return result

    if patch is None:
        result = invoke(prompt)
        report = {"text": result.text, "failed": result.is_error}
    else:
        report = run_patch(folder, patch, prompt, invoke)
    files = changed_since(folder, before)
    if patch and report.get("target_changed") is True and patch["path"] not in files:
        files = [patch["path"], *files][:60]
    return dict(report, changed_files=files, runner_id=(results[0].runner_id if results else "") or via or "",
                cost_usd=sum(r.cost_usd for r in results))


_PATCH_RESULTS = {
    "changed": "Файл изменён.",
    "already_satisfied": "Указанный текст уже присутствовал. Файл не изменился.",
    "no_result": "Запрошенная правка отсутствует.",
    "access_error": "Не удалось проверить доступ к файлу.",
    "check_failed": "Файл не прошёл заданную проверку.",
    "runner_error": "Исполнитель не завершил задачу.",
}


def _ordinary_result(text, files, checks):
    if text.strip():
        return "answer"
    if files:
        return "files_changed"
    return "checks" if checks else "no_result"


def _patch_report(patch, result):
    kind = result.get("result_kind")
    changed = result.get("target_changed")
    reason = result.get("reason")
    has_reason = isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", reason)
    valid = (isinstance(kind, str) and kind in _PATCH_RESULTS and isinstance(changed, bool)
             and isinstance(result.get("failed"), bool)
             and (not result["failed"] or has_reason)
             and result["failed"] == (kind not in ("changed", "already_satisfied"))
             and (kind != "changed" or changed)
             and (kind != "already_satisfied" or (not changed and patch.get("contains"))))
    if not valid:
        return {"result_kind": "runner_error", "reason": "missing_evidence"}, (
            f"{patch['path']} · Исполнитель не передал результат проверки файла.")
    fields = {"result_kind": kind, "target_changed": changed}
    if has_reason:
        fields["reason"] = reason
    note = f"{patch['path']} · {_PATCH_RESULTS[kind]}"
    access = result.get("access")
    if isinstance(access, dict) and access.get("scope") == "separate_diagnostic_run":
        saved = {"scope": access["scope"]}
        labels = {"target_read": "чтение файла", "skill_read": "чтение скилла",
                  "adjacent_write": "запись рядом с файлом"}
        statuses = {"verified": "подтверждено", "denied": "отказ", "reported_denied": "сообщён отказ",
                    "unknown": "не подтверждено", "not_applicable": "не применимо"}
        for key in (*labels, "runner_status"):
            value = access.get(key)
            if isinstance(value, str) and re.fullmatch(r"[a-z_]{1,32}", value):
                saved[key] = value
        denials = access.get("reported_denials")
        if isinstance(denials, list):
            reported = [key for key in labels if key in denials]
            if reported:
                saved["reported_denials"] = reported
        fields["access"] = saved
        details = [label + " — " + statuses.get(saved.get(key), "не подтверждено") for key, label in labels.items()
                   if key != "skill_read" or patch.get("skill")]
        note += " Диагностика в отдельной сессии: " + ", ".join(details) + "."
    return fields, note


class ProjectManager:
    """Хранилище и оркестратор проектов, чатов, машин, блокировок и подтверждаемых запусков."""

    def __init__(
        self,
        data_dir: Path,
        *,
        permissions: Permissions,
        models=None,
        code_router=None,
        home: Path | None = None,
        project_root: Path | None = None,
        server_device_id: str = "",
        notify: Callable[[str], None] | None = None,
        on_error: Callable[[str, str], None] | None = None,
        machine_probe: Callable[[dict], str] | None = None,
        runner_fn: Callable[[dict, dict, str, str], dict] | None = None,
        known_projects_fn: Callable[[], list[dict]] | None = None,
    ):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.store = JsonStore(self.dir / "state.json", _default_state())
        self.permissions = permissions
        self.models = models
        self.code_router = code_router
        self.home = Path(home) if home is not None else self.dir.parent
        self.project_root = project_root or self.home.parent / (self.home.name + "-work") / "projects"
        self.server_device_id = server_device_id
        self.templates = ProjectTemplates(self.home, Path(__file__).resolve().parents[2])
        self.notify = notify or (lambda _text: None)
        self.on_error = on_error
        self.machine_probe = machine_probe
        self.runner_fn = runner_fn
        self.known_projects_fn = known_projects_fn
        self._lock = threading.RLock()
        self._stops: dict[str, threading.Event] = {}
        self._recover_interrupted()

    def _load(self) -> dict:
        st = self.store.load()
        if not isinstance(st, dict):
            st = _default_state()
        st.setdefault("version", 1)
        machines = st.setdefault("machines", {})
        if "main" not in machines:
            machines["main"] = _default_state()["machines"]["main"]
        st.setdefault("projects", {})
        st.setdefault("threads", {})
        st.setdefault("locks", {})
        return st

    def _save(self, st: dict) -> None:
        self.store.save(st)

    def _recover_interrupted(self) -> None:
        """После перезапуска процесса старые in-memory запуски уже не активны — снимаем зависшие блокировки."""
        with self._lock:
            st = self._load()
            changed = recover_template_projects(st["projects"])
            jobs = st.get("executor_jobs", {})
            if any(lk["run_id"] not in jobs for lk in st["locks"].values()):
                st["locks"] = {k: lk for k, lk in st["locks"].items() if lk["run_id"] in jobs}
                changed = True
            for thr in st["threads"].values():
                if any(r["run_id"] in jobs for r in thr.get("runs", [])):
                    continue
                if thr.get("status") == "running":
                    thr["status"] = "active"
                    changed = True
                for r in thr.get("runs") or ():
                    if r.get("status") == "running":
                        r["status"] = "interrupted"
                        r["finished_at"] = utc_now()
                        changed = True
            if changed:
                self._save(st)

    # --- machines ---
    def _machine_view(
        self,
        m: dict,
        *,
        viewer_device_id: str = "",
        viewer_hostname: str = "",
        now_ts: float | None = None,
    ) -> dict:
        out = dict(m)
        now = time.time() if now_ts is None else now_ts
        is_server = out.get("id") == "main" or out.get("kind") == "local"
        hostname = socket.gethostname() if is_server else str(out.get("hostname") or "")
        out["is_server"] = is_server
        out["hostname"] = hostname

        if viewer_device_id or viewer_hostname:
            out["is_current"] = bool(viewer_device_id and out.get("device_id") == viewer_device_id)
        else:
            out["is_current"] = is_server

        if is_server:
            out["kind"] = "local"
            out["status"] = "online"
            out["status_detail"] = f"сервер Apogeus ({hostname})" if hostname else "сервер Apogeus"
            out["latency_ms"] = 0
        else:
            last_seen = float(out.get("last_seen_ts") or 0.0)
            if last_seen > 0:
                age = max(0.0, now - last_seen)
                if age <= PRESENCE_TTL_S:
                    out["status"] = "online"
                    os_tag = f" · {out['os']}" if out.get("os") else ""
                    out["status_detail"] = (
                        f"приложение активно{os_tag}"
                        if age < 20
                        else f"в сети {int(age)} с назад{os_tag}"
                    )
                else:
                    # If there has been no fresh successful network probe after client disconnect, mark offline
                    checked_ts = float(out.get("probed_ts") or 0.0)
                    if checked_ts <= last_seen or out.get("status") != "online":
                        out["status"] = "offline"
                        mins = max(1, int(age // 60))
                        out["status_detail"] = (
                            f"было в сети {mins} мин назад"
                            if mins < 120
                            else f"было в сети {mins // 60} ч назад"
                        )
            out.setdefault("status_detail", "")
            out.setdefault("latency_ms", None)
        return out

    def list_machines(self, *, viewer_device_id: str = "", viewer_hostname: str = "") -> list[dict]:
        with self._lock:
            st = self._load()
            now = time.time()
            ordered = sorted(
                (
                    self._machine_view(
                        m, viewer_device_id=viewer_device_id, viewer_hostname=viewer_hostname, now_ts=now
                    )
                    for m in st["machines"].values()
                ),
                key=lambda x: (0 if x["is_current"] else (1 if x["is_server"] else 2), x["id"]),
            )
            return ordered

    def announce_machine(
        self,
        *,
        device_id: str = "",
        hostname: str = "",
        os_name: str = "",
        label: str = "",
    ) -> tuple[dict, bool]:
        """Авторегистрация и heartbeat десктопного клиента (ПК/ноутбук).

        Возвращает (machine_view, changed), где changed=True, если машина новая или сменила статус.
        """
        clean_host = " ".join(str(hostname or "").split()).strip()[:120]
        if not isinstance(device_id, str) or not device_id.strip():
            raise WorkspaceError("Для регистрации машины нужен подтверждённый device_id.")
        clean_os = str(os_name or "").strip().lower()[:32]
        server_host = socket.gethostname()
        now = time.time()
        with self._lock:
            st = self._load()
            machines = st["machines"]
            target = next((m for m in machines.values() if m.get("device_id") == device_id), None)
            if target is None and device_id == self.server_device_id and not machines["main"].get("device_id"):
                target = machines["main"]

            if target is not None and target["id"] == "main":
                changed = not target.get("device_id") or target.get("hostname") != server_host
                target.update(device_id=device_id, hostname=server_host, os=clean_os or target.get("os", ""),
                              last_seen_ts=now, checked_at=utc_now())
                self._save(st)
                return self._machine_view(target, viewer_device_id=device_id, now_ts=now), changed

            changed = False
            if target is None:
                base_id = slugify(clean_host or device_id)
                if len(base_id) < 2 or base_id == "main":
                    base_id = f"pc-{uuid.uuid4().hex[:4]}"
                mid = base_id
                suffix = 2
                while mid in machines:
                    mid = f"{base_id[:40]}-{suffix}"
                    suffix += 1
                target = {
                    "id": mid,
                    "label": str(label or clean_host or mid).strip()[:80],
                    "kind": "remote",
                    "status": "online",
                    "status_detail": f"приложение активно ({clean_os})" if clean_os else "приложение активно",
                    "hostname": clean_host,
                    "device_id": device_id,
                    "os": clean_os,
                    "host": "",
                    "latency_ms": None,
                    "last_seen_ts": now,
                    "checked_at": utc_now(),
                }
                machines[mid] = target
                changed = True
            else:
                prev_view = self._machine_view(target, now_ts=now)
                if prev_view.get("status") != "online":
                    changed = True
                if clean_host and clean_host != target.get("hostname"):
                    if target.get("label") == str(target.get("hostname") or "")[:80]:
                        target["label"] = clean_host[:80]
                    target["hostname"] = clean_host
                    changed = True
                if clean_os:
                    target["os"] = clean_os
                target["status"] = "online"
                target["last_seen_ts"] = now
                target["checked_at"] = utc_now()

            self._save(st)
            return self._machine_view(target, viewer_device_id=device_id, now_ts=now), changed

    def inspect_project(self, tid: str, op: str, relative: str, ticket: str = "") -> dict:
        if op not in ("list", "read", "diff") or len(relative) > 1024:
            raise WorkspaceError("Неизвестный запрос к проекту.")
        with self._lock:
            st = self._load()
            thr = st["threads"].get(tid)
            if thr is None:
                raise WorkspaceError("Чат не найден.")
            mid, folder = thr["machine_id"], thr["folder_path"]
            if not folder:
                raise WorkspaceError("Привяжите папку в настройках проекта.")
            if mid != "main":
                queries = st.setdefault("inspections", {})
                if ticket:
                    req = queries.get(ticket)
                    if not req or req.get("thread_id") != tid:
                        raise WorkspaceError("Запрос просмотра истёк.")
                    return req.get("result") or {"ticket": ticket}
                mach = st["machines"][mid]
                if time.time() - mach.get("executor_seen", 0) > PRESENCE_TTL_S:
                    raise WorkspaceError("Исполнитель недоступен.")
                now = time.time()
                queries = {k:v for k,v in queries.items() if now - v["created"] < (600 if "action" in v else 120)}
                if len(queries) >= 64:
                    raise WorkspaceError("Слишком много запросов просмотра.")
                rid = "view_" + uuid.uuid4().hex
                queries[rid] = dict(run_id=rid, machine=mid, device_id=mach["device_id"], project_id=thr["project_id"],
                                    thread_id=tid, folder=folder, op=op, relative=relative, created=now)
                st["inspections"] = queries
                self._save(st)
                return {"ticket": rid}
        root = Path(folder).resolve(strict=True)
        if Path(relative).is_absolute() or any(part.startswith(".") or ":" in part for part in relative.replace(chr(92), "/").split("/")):
            raise WorkspaceError("Недоступный путь.")
        target = (root / relative).resolve(strict=True)
        if (not target.is_relative_to(root) or target.is_relative_to((self.home / "secrets").resolve())
                or target.name.lower().endswith(".env")):
            raise WorkspaceError("Путь вне проекта.")
        if op == "list":
            return {"entries": [{"name": f.name, "dir": f.is_dir()} for f in
                    sorted((f for f in target.iterdir() if not f.name.startswith(".") and not f.is_symlink()),
                           key=lambda f: (not f.is_dir(), f.name.lower()))[:400]]}
        if op == "read":
            if not target.is_file() or target.stat().st_size > 256000:
                raise WorkspaceError("Файл слишком большой или недоступен.")
            return {"text": target.read_text(encoding="utf-8-sig")}
        if op == "diff":
            import shutil
            from ..runtime.childenv import child_env
            git = shutil.which("git")
            if not git:
                raise WorkspaceError("Git недоступен.")
            args = [git, "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root)]
            def show(cmd):
                proc = subprocess.run(args + cmd, capture_output=True, timeout=15, creationflags=NO_WINDOW,
                                      env=child_env(python=False, bytecode=True))
                return (proc.stdout or proc.stderr)[:64000].decode("utf-8", "replace")
            return {"text": show(["status", "--short", "--branch"]) + show(["diff", "--no-ext-diff", "--no-textconv"])
                    + show(["diff", "--cached", "--no-ext-diff", "--no-textconv"])}
        raise WorkspaceError("Неизвестная операция.")

    @staticmethod
    def _ready_connections(machine: dict) -> list[str]:
        ready = {row["kind"] for row in machine.get("provider_catalog", []) if row["status"] == "ready"}
        return [cid for cid, spec in machine.get("project_connections", {}).items()
                if "code_agent" in DEFAULT_CAPABILITIES.get(spec["kind"], ())
                and (machine.get("catalog_protocol") == 3 or not (set(spec) - {"id", "model", "kind"}))
                and (spec["kind"] in ready or (machine.get("catalog_protocol") == 3 and spec.get("path")))]

    def project_connection(self, machine: str, payload: dict) -> list[dict]:
        cid = payload.get("id")
        if not isinstance(cid, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", cid):
            raise WorkspaceError("Некорректный ID подключения.")
        with self._lock:
            st = self._load()
            m = st["machines"].get(machine)
            if not m or machine == "main":
                raise WorkspaceError("Неизвестная машина.")
            if not m.get("catalog_protocol"):
                raise WorkspaceError("Обновите приложение на машине проекта и выполните поиск.")
            connections = m.setdefault("project_connections", {})
            if payload.get("delete"):
                connections.pop(cid, None)
            else:
                try:
                    spec = clean_connection_spec(payload)
                except (ValueError, TypeError) as exc:
                    raise WorkspaceError(str(exc)) from exc
                if m.get("catalog_protocol") != 3 and (spec["kind"] not in ("codex", "claude_code")
                        or set(spec) - {"kind", "model"}):
                    raise WorkspaceError("Для этих настроек обновите приложение на машине проекта.")
                if payload.get("create") and cid in connections:
                    raise WorkspaceError("Это имя подключения уже занято. Выберите другое.")
                connections[cid] = dict(spec, id=cid, model=spec.get("model", ""))
            m["executor_models"] = self._ready_connections(m)
            self._save(st)
            return [self._machine_view(v) for v in st["machines"].values()]

    def machine_model_action(self, machine: str, op: str, target: str, ticket: str = "", request_key: str = "") -> dict:
        if op not in ("test", "install", "auth"):
            raise WorkspaceError("Неизвестная операция с моделями.")
        with self._lock:
            st = self._load()
            m = st["machines"].get(machine, {})
            if m.get("catalog_protocol") != 3 or self._machine_view(m)["status"] != "online":
                raise WorkspaceError("Откройте обновлённое приложение на выбранном ПК.")
            jobs = st.setdefault("inspections", {})
            if ticket:
                job = jobs.get(ticket, {})
                if (job.get("machine"), job.get("action"), job.get("target"), job.get("device_id")) != (
                        machine, op, target, m["device_id"]):
                    raise WorkspaceError("Запрос к исполнителю истёк.")
                return job.get("result") or {"ticket": ticket}
            spec = m.get("project_connections", {}).get(target)
            if (op == "test" and not spec) or (op != "test" and target not in SUPPORTED_KINDS):
                raise WorkspaceError("Подключение или провайдер не найден.")
            rid = "model_" + (_fingerprint(machine, m["device_id"], op, target, request_key)
                              if request_key else uuid.uuid4().hex)
            if rid in jobs:
                return jobs[rid].get("result") or {"ticket": rid}
            if len(jobs) >= 64:
                raise WorkspaceError("Слишком много запросов.")
            jobs[rid] = dict(run_id=rid, machine=machine, device_id=m["device_id"], action=op, target=target,
                             connection=spec if op == "test" else None, created=time.time())
            self._save(st)
            return {"ticket": rid}

    def executor_catalog(self, machine: str = "") -> list[dict]:
        with self._lock:
            st = self._load()
            if machine:
                m = st["machines"].get(machine)
                if not m or machine == "main":
                    raise WorkspaceError("Неизвестный удалённый исполнитель.")
                m["scan_requested"] = uuid.uuid4().hex
                self._save(st)
            return [self._machine_view(m) for m in st["machines"].values()]

    def executor_exchange(self, device: str, machine: str, ready: bool, result: dict | None, catalog=None,
                          scanned="", protocol=1, *, patch_contract=False) -> dict:
        """Authenticated desktop heartbeat, replayable job delivery and result acknowledgement."""
        with self._lock:
            st = self._load()
            m = st["machines"].get(machine, {})
            if not device or machine == "main" or m.get("device_id") != device:
                raise WorkspaceError("Исполнитель не привязан к этому устройству.")
            if not isinstance(patch_contract, bool):
                raise WorkspaceError("Некорректная возможность patch_contract.")
            inspections = st.get("inspections", {})
            expired = [k for k, v in inspections.items() if time.time() - v["created"] >= (600 if "action" in v else 120)]
            for k in expired:
                del inspections[k]
            scan = m.get("scan_requested", "")
            previous = m.get("executor_models")
            changed = result or expired or time.time()-m.get("executor_seen", 0) > 20
            if m.get("patch_contract", False) != patch_contract:
                m["patch_contract"] = patch_contract
                changed = True
            if protocol == 1 and m.pop("catalog_protocol", None):
                changed = True
            if protocol == 2 and m.get("catalog_protocol") == 3:
                m["catalog_protocol"] = 1
                m["provider_catalog"] = [p for p in m.get("provider_catalog", []) if p["kind"] in ("claude_code", "codex")]
                changed = True
            if catalog is not None:
                if not isinstance(catalog, list) or len(catalog) > (len(SUPPORTED_KINDS) if protocol == 3 else 2):
                    raise WorkspaceError("Некорректный каталог.")
                clean = []
                for item in catalog:
                    if not isinstance(item, dict) or item.get("kind") not in (SUPPORTED_KINDS if protocol == 3 else ("codex", "claude_code")):
                        raise WorkspaceError("Неизвестный провайдер.")
                    models = item.get("suggested_models", [])
                    if item.get("status") not in ("ready", "installed", "needs_key", "needs_auth", "missing", "error") or not isinstance(models, list):
                        raise WorkspaceError("Некорректный статус проверки.")
                    clean.append(dict(kind=item["kind"], status=item["status"], detail=str(item.get("detail", ""))[:400],
                                      suggested_models=[x[:128] for x in models[:100] if isinstance(x,str)]))
                    if protocol == 3:
                        for field in ("label", "hint", "default_model", "default_url", "managed_version"):
                            clean[-1][field] = str(item.get(field) or "")[:512]
                        for field in ("installable", "managed_installed", "auth_supported"):
                            clean[-1][field] = item.get(field) is True
                        models = item.get("models", [])
                        if isinstance(models, list):
                            clean[-1]["models"] = [
                                {"id": str(row["id"])[:128], "options": [
                                    {"id": opt["id"], "values": [v[:80] for v in opt["values"][:40] if isinstance(v, str)],
                                     **({"default": opt["default"][:80]} if isinstance(opt.get("default"), str)
                                        and opt["default"] in opt["values"][:40] else {})}
                                    for opt in catalog_options(item["kind"], row.get("options", [])) if isinstance(opt, dict)
                                    and opt.get("id") in ("reasoning_effort", "thought_level", "thinking", "mode")
                                    and isinstance(opt.get("values"), list)]}
                                for row in models[:100] if isinstance(row, dict) and row.get("id")
                                and isinstance(row.get("options", []), list)]
                        detected = item.get("detected_models", [])
                        clean[-1]["detected_models"] = [s[:128] for s in detected[:100] if isinstance(s, str)] if isinstance(detected, list) else []
                changed = True
                m.update(provider_catalog=clean, catalog_protocol=3 if protocol == 3 else 1, catalog_checked=time.time())
                if "project_connections" not in m:
                    m["project_connections"] = {"codex":dict(id="codex", kind="codex", model="")} if ready or "codex" in (previous or []) else {}
                if scanned and scanned == scan:
                    m["scan_completed"] = m.pop("scan_requested")
                    scan = ""
            if m.get("catalog_protocol"):
                models = self._ready_connections(m)
            else:
                models = ["codex"] if ready else []
            m.update(executor_models=models, executor_seen=time.time(), last_seen_ts=time.time(), status="online")
            changed = changed or previous != models
            jobs = st.setdefault("executor_jobs", {})
            if result:
                rid = str(result.get("run_id") or "")
                view = st.get("inspections", {}).get(rid)
                if view:
                    if view["device_id"] != device or view["machine"] != machine:
                        raise WorkspaceError("Запрос другого устройства.")
                    view["result"] = {k:v for k,v in result.items() if k in ("entries","text","failed")}
                job = jobs.get(rid)
                if job:
                    if job["device_id"] != device or job["machine"] != machine:
                        raise WorkspaceError("Запуск принадлежит другому устройству.")
                    thr = st["threads"][job["thread_id"]]
                    run = next(r for r in thr["runs"] if r["run_id"] == rid)
                    txt = str(result.get("text") or "")[:32000]
                    files = result.get("changed_files")
                    run["changed_files"] = [str(f)[:512] for f in files[:60]] if isinstance(files, list) else []
                    checks = result.get("command_results")
                    run["command_results"] = [c[:500] for c in checks[-20:] if isinstance(c, str)] if isinstance(checks, list) else []
                    error = bool(result.get("failed"))
                    if "patch" in job:
                        fields, note = _patch_report(job["patch"], result if patch_contract else {})
                        run.update(fields)
                        error = fields["result_kind"] not in ("changed", "already_satisfied")
                        txt = "\n\n".join(filter(None, (note, txt)))[:32000]
                        target = job["patch"]["path"]
                        if fields.get("target_changed") is True and target not in run["changed_files"]:
                            run["changed_files"] = [target, *run["changed_files"][:59]]
                    else:
                        run["result_kind"] = ("runner_error" if error else
                                              _ordinary_result(txt, run["changed_files"], run["command_results"]))
                        if run["result_kind"] == "no_result":
                            error, txt = True, "Исполнитель не вернул ответ, изменения или результаты проверок."
                        elif error and not txt.strip():
                            txt = "Ошибка исполнителя."
                    run.update(status="failed" if error else "completed", finished_at=utc_now(),
                               summary=txt[:1500], error=txt[:500] if error else "")
                    thr.update(status="active", updated_at=utc_now())
                    thr["messages"].append(dict(id="msg_"+rid, role="assistant", text=txt,
                                                source={"kind": "system" if error or not txt.strip() else "agent"},
                                                origin=machine, model_id=run["model_id"], ts=utc_now()))
                    thr["messages"] = thr["messages"][-MAX_MESSAGES_PER_THREAD:]
                    st["locks"].pop(lock_key(machine, job["folder"]), None)
                    del jobs[rid]
            if changed:
                self._save(st)
            view = next((v for v in st.get("inspections", {}).values() if v["machine"] == machine
                         and v["device_id"] == device and "result" not in v and (protocol == 3 or "action" not in v) and time.time()-v["created"] < (600 if "action" in v else 120)), None)
            job = next((j for j in jobs.values() if j["machine"] == machine and j["device_id"] == device
                        and ("patch" not in j or patch_contract)), None)
            if job and protocol != 3 and job.get("requires_protocol") == 3:
                job = None
            if job and protocol == 1 and (job.get("provider", "codex") != "codex" or job.get("model")):
                job = None  # Older desktops cannot honour this connection.
            return {"scan": bool(scan), "scan_id": scan, "job": job, "inspection": view, "ack": result.get("run_id") if result else None}

    def upsert_machine(
        self,
        machine_id: str,
        *,
        label: str = "",
        kind: str = "remote",
        status: str | None = None,
        host: str = "",
        auto_probe: bool = True,
    ) -> dict:
        raw_id = str(machine_id or "").strip().lower()
        clean_label = str(label or "").strip()[:80]
        if not raw_id and clean_label:
            raw_id = slugify(clean_label)
        mid = raw_id
        if not ID_RE.match(mid):
            raise WorkspaceError("ID машины: латиница, цифры, - и _, от 2 до 48 символов (например laptop, vps).")
        is_current = mid == "main"
        eff_kind = "local" if is_current else "remote"
        clean_host = "" if is_current else str(host or "").strip()[:160]
        if status is not None and status not in MACHINE_STATUSES:
            raise WorkspaceError(f"Статус машины: {', '.join(MACHINE_STATUSES)}.")

        if is_current:
            hostname = socket.gethostname()
            eff_status = "online"
            detail = f"эта машина ({hostname})" if hostname else "эта машина"
            latency_ms: int | None = 0
        elif status is not None:
            eff_status = status
            detail = ""
            latency_ms = None
        elif auto_probe:
            if self.machine_probe is not None:
                try:
                    probed = str(self.machine_probe({"id": mid, "kind": eff_kind, "host": clean_host}) or "").strip().lower()
                except Exception:
                    probed = "offline"
                eff_status = probed if probed in MACHINE_STATUSES else "offline"
                detail = "проверено" if eff_status == "online" else "не отвечает"
                latency_ms = None
            else:
                eff_status, detail, latency_ms = probe_remote_machine(clean_host)
        else:
            eff_status = "unknown"
            detail = "ещё не проверялась"
            latency_ms = None

        with self._lock:
            st = self._load()
            prev = st["machines"].get(mid) or {}
            entry = {
                **prev,
                "id": mid,
                "label": clean_label or str(prev.get("label") or mid),
                "kind": eff_kind,
                "status": eff_status,
                "status_detail": detail,
                "hostname": socket.gethostname() if is_current else str(prev.get("hostname") or ""),
                "host": clean_host if (host or not prev) else str(prev.get("host", "")),
                "latency_ms": latency_ms,
                "checked_at": utc_now(),
            }
            st["machines"][mid] = entry
            self._save(st)
            return self._machine_view(entry)

    def delete_machine(self, machine_id: str, *, force: bool = False) -> dict:
        """Удалить удалённую машину. Текущую машину (main) или занятую активным запуском удалить нельзя."""
        mid = str(machine_id or "").strip().lower()
        with self._lock:
            st = self._load()
            m = st["machines"].get(mid)
            if m is None:
                raise WorkspaceError(f"Машина «{mid}» не найдена.")
            if mid == "main" or m.get("kind") == "local":
                raise WorkspaceError("Нельзя удалить текущую машину (main), на которой запущен Apogeus.")
            active_locks = [lk for lk in st["locks"].values() if lk.get("machine_id") == mid]
            if active_locks:
                raise WorkspaceError(
                    f"Нельзя удалить машину «{mid}»: прямо сейчас выполняется чат {active_locks[0].get('thread_id')}."
                )
            attached_threads = [
                t for t in st["threads"].values()
                if t.get("machine_id") == mid and t.get("status") != "archived"
            ]
            if attached_threads and not force:
                ids = ", ".join(t["id"] for t in attached_threads[:4])
                raise WorkspaceError(
                    f"К машине «{mid}» привязаны чаты ({len(attached_threads)}: {ids}). "
                    f"Перенеси их на другую машину или подтверди удаление с очисткой."
                )
            for t in attached_threads:
                t["status"] = "archived"
                t["updated_at"] = utc_now()
            for proj in st["projects"].values():
                (proj.get("bindings") or {}).pop(mid, None)
                if proj.get("default_machine") == mid:
                    proj["default_machine"] = "main"
            removed = st["machines"].pop(mid)
            self._save(st)
            return {"deleted": mid, "archived_threads": len(attached_threads), "label": removed.get("label", mid)}

    def set_machine_status(self, machine_id: str, status: str) -> dict:
        mid = str(machine_id or "").strip().lower()
        if status not in MACHINE_STATUSES:
            raise WorkspaceError(f"Статус машины: {', '.join(MACHINE_STATUSES)}.")
        with self._lock:
            st = self._load()
            m = st["machines"].get(mid)
            if m is None:
                raise WorkspaceError(f"Машина «{mid}» не найдена.")
            if mid == "main" or m.get("kind") == "local":
                return self._machine_view(m)
            m["status"] = status
            m["checked_at"] = utc_now()
            self._save(st)
            return self._machine_view(m)

    def check_machine(self, machine_id: str) -> dict:
        """Автоматически перепроверить доступность машины (задачи в очередь не ставятся)."""
        mid = str(machine_id or "").strip().lower()
        with self._lock:
            st = self._load()
            m = st["machines"].get(mid)
            if m is None:
                raise WorkspaceError(f"Машина «{mid}» не найдена.")
            snapshot_m = dict(m)

        is_current = mid == "main" or snapshot_m.get("kind") == "local"
        if is_current:
            hostname = socket.gethostname()
            new_status = "online"
            detail = f"эта машина ({hostname})" if hostname else "эта машина"
            latency_ms: int | None = 0
        elif self.machine_probe is not None:
            try:
                probed = str(self.machine_probe(snapshot_m) or "").strip().lower()
            except Exception:
                probed = "offline"
            new_status = probed if probed in MACHINE_STATUSES else "offline"
            detail = "проверено" if new_status == "online" else "не отвечает"
            latency_ms = None
        else:
            new_status, detail, latency_ms = probe_remote_machine(snapshot_m.get("host", ""))

        with self._lock:
            st = self._load()
            m = st["machines"].get(mid)
            if m is None:
                raise WorkspaceError(f"Машина «{mid}» не найдена.")
            m["status"] = new_status
            m["status_detail"] = detail
            m["latency_ms"] = latency_ms
            m["probed_ts"] = time.time()
            if is_current:
                m["hostname"] = socket.gethostname()
            m["checked_at"] = utc_now()
            self._save(st)
            return self._machine_view(m)

    # --- projects ---
    def server_project_folders(self) -> list[dict]:
        """Папки проектов на сервере для локальных потребителей."""
        with self._lock:
            folders = []
            for project in self._load()["projects"].values():
                path = project.get("bindings", {}).get("main", {}).get("path")
                if path:
                    folders.append({"name": project["name"], "path": path})
            return folders

    def list_projects(self) -> list[dict]:
        with self._lock:
            st = self._load()
            return [self._project_view(st, p) for p in st["projects"].values()]

    def _project_view(self, st: dict, p: dict) -> dict:
        out = dict(p)
        out["bindings"] = {k: dict(v) for k, v in (p.get("bindings") or {}).items()}
        out["open_decisions"] = [dict(d) for d in (p.get("open_decisions") or [])]
        threads = [t for t in st["threads"].values() if t.get("project_id") == p["id"]]
        out["thread_count"] = len(threads)
        out["active_threads"] = sum(1 for t in threads if t.get("status") in ("active", "running", "waiting_decision"))
        return out

    def create_project(
        self,
        name: str,
        *,
        path: str = "",
        machine_id: str = "main",
        goal: str = "",
        project_id: str = "",
        default_machine: str = "",
        template: str = "",
    ) -> dict:
        clean_name = " ".join(str(name or "").split()).strip()
        if not clean_name:
            raise WorkspaceError("Укажи название проекта.")
        mid = str(machine_id or "main").strip().lower()
        def_m = str(default_machine or mid).strip().lower()
        if template and mid != "main":
            raise WorkspaceError("Создание папки по шаблону доступно на машине main.")
        with self._lock:
            st = self._load()
            if def_m not in st["machines"]:
                raise WorkspaceError(f"Машина по умолчанию «{def_m}» не зарегистрирована.")
            if project_id:
                pid = str(project_id).strip().lower()
                if not ID_RE.match(pid):
                    raise WorkspaceError("ID проекта: латиница, цифры, - и _, от 2 до 48 символов.")
                if pid in st["projects"]:
                    raise WorkspaceError(f"Проект «{pid}» уже существует.")
            else:
                pid = f"prj_{slugify(clean_name)}_{uuid.uuid4().hex[:4]}"
                while pid in st["projects"]:
                    pid = f"prj_{slugify(clean_name)}_{uuid.uuid4().hex[:6]}"

            # Auto-fill path from the projects module if not provided explicitly
            resolved_path = str(path or "").strip()
            if template:
                # Resolve only the parent: a dangling link at the destination is occupied.
                dest = Path(resolved_path).expanduser() if resolved_path else self.project_root / pid
                dest = dest.parent.resolve() / dest.name
                resolved_path = str(dest)
            elif mid == "main" and not resolved_path and self.known_projects_fn is not None:
                try:
                    known = self.known_projects_fn() or []
                except Exception:
                    known = []
                low = clean_name.lower()
                exact = [r for r in known if str(r.get("name", "")).lower() == low]
                if len(exact) == 1 and exact[0].get("path"):
                    resolved_path = str(exact[0]["path"])

            bindings: dict[str, dict] = {}
            if resolved_path:
                if mid not in st["machines"]:
                    raise WorkspaceError(f"Машина «{mid}» не найдена.")
                bindings[mid] = {
                    "machine_id": mid,
                    "path": resolved_path,
                    "updated_at": utc_now(),
                }
            now = utc_now()
            proj = {
                "id": pid,
                "name": clean_name[:120],
                "goal": str(goal or "").strip()[:500],
                "default_machine": def_m,
                "bindings": bindings,
                "open_decisions": [],
                "next_step": None,
                "created_at": now,
                "updated_at": now,
            }
            st["projects"][pid] = proj
            if template:
                try:
                    with self.templates.stage(template, dest, clean_name) as (stage, skills):
                        proj.update(template=template, skills=skills, template_stage=staged_identity(stage))
                        # Commit metadata under the manager lock before publishing. Nothing ever
                        # rolls back by removing a public folder another process might now use.
                        self._save(st)
                        try:
                            publish_new_directory(stage, dest)
                        except BaseException:
                            del st["projects"][pid]
                            self._save(st)
                            raise
                        del proj["template_stage"]
                        try:
                            self._save(st)
                        except OSError:
                            # The durable registration and final folder both exist. On restart
                            # inode/device identify this publication and clear its staging marker.
                            pass
                except (OSError, ValueError) as exc:
                    raise WorkspaceError(f"Не удалось создать проект из шаблона: {exc}") from exc
            else:
                self._save(st)
            return self._project_view(st, proj)

    def bind_folder(self, project_ref: str, machine_id: str, folder_path: str, *, remove: bool = False,
                    expected_path: str | None = None, append: bool = False) -> dict:
        mid = str(machine_id or "").strip().lower()
        fpath = str(folder_path or "").strip()
        if not remove and not fpath:
            raise WorkspaceError("Укажи путь к папке проекта.")
        with self._lock:
            st = self._load()
            proj = self._resolve_project_locked(st, project_ref)
            if mid not in st["machines"]:
                raise WorkspaceError(f"Машина «{mid}» не найдена. Сначала добавь её: /pm machine add {mid}")
            bindings = proj.setdefault("bindings", {})
            binding = bindings.get(mid, {})
            paths = binding_paths(binding)
            now = utc_now()
            if append:
                machine = self._machine_view(st["machines"][mid])
                if machine["status"] != "online":
                    raise MachineOfflineError(mid, machine)
                if paths:
                    if fpath not in paths:
                        binding.setdefault("additional_paths", []).append(fpath)
                        binding["updated_at"] = proj["updated_at"] = now
                        self._save(st)
                    return self._project_view(st, proj)
            old_path = expected_path if expected_path is not None else binding.get("path", "")
            if old_path not in (paths or [""]):
                raise WorkspaceError("Папка уже изменилась. Обновите проект и повторите.")
            if remove and not old_path:
                raise WorkspaceError("Эта привязка уже удалена.")
            if not remove and fpath != old_path and fpath in paths:
                raise WorkspaceError("Эта папка уже привязана к проекту.")
            affected = [t for t in st["threads"].values() if t["project_id"] == proj["id"]
                        and t["machine_id"] == mid and t["folder_path"] == old_path]
            if any(t["status"] == "running" for t in affected) or any(
                    lock["project_id"] == proj["id"] and lock["machine_id"] == mid and lock["folder_path"] == old_path
                    for lock in st["locks"].values()):
                raise WorkspaceError("Дождитесь завершения запуска в этой папке.")
            if remove:
                paths.remove(old_path)
                fpath = ""
            elif paths:
                paths[paths.index(old_path)] = fpath
            else:
                paths.append(fpath)
            if paths:
                bindings[mid] = dict(machine_id=mid, path=paths[0], updated_at=now)
                if len(paths) > 1:
                    bindings[mid]["additional_paths"] = paths[1:]
            else:
                del bindings[mid]
            if proj.get("default_machine") not in bindings:
                proj["default_machine"] = next(iter(bindings), "")
            for thread in affected:
                thread.update(folder_path=fpath, updated_at=now)
            for rid, view in list(st.get("inspections", {}).items()):
                if view.get("project_id") == proj["id"] and view["machine"] == mid:
                    del st["inspections"][rid]
            proj["updated_at"] = now
            self._save(st)
            return self._project_view(st, proj)

    def update_project_notes(
        self,
        project_ref: str,
        *,
        goal: str | None = None,
        next_step: str | None = None,
        add_decision: str | None = None,
        resolve_decision: str | None = None,
        thread_id: str = "",
    ) -> dict:
        with self._lock:
            st = self._load()
            proj = self._resolve_project_locked(st, project_ref)
            tid = str(thread_id or "").strip()
            if tid and tid not in st["threads"]:
                raise WorkspaceError(f"Чат «{tid}» не найден.")
            if goal is not None:
                proj["goal"] = str(goal).strip()[:500]
            if next_step is not None:
                txt = str(next_step).strip()[:400]
                proj["next_step"] = {"text": txt, "thread_id": tid, "updated_at": utc_now()} if txt else None
            if add_decision is not None and str(add_decision).strip():
                dec = {
                    "id": f"dec_{uuid.uuid4().hex[:6]}",
                    "text": str(add_decision).strip()[:300],
                    "thread_id": tid,
                    "created_at": utc_now(),
                    "resolved": False,
                }
                proj.setdefault("open_decisions", []).append(dec)
                if tid and tid in st["threads"]:
                    st["threads"][tid]["open_decision"] = dec["text"]
                    if st["threads"][tid]["status"] == "active":
                        st["threads"][tid]["status"] = "waiting_decision"
            if resolve_decision is not None and str(resolve_decision).strip():
                needle = str(resolve_decision).strip().lower()
                for d in proj.get("open_decisions") or []:
                    if d.get("id", "").lower() == needle or needle in str(d.get("text", "")).lower():
                        d["resolved"] = True
                        dtid = d.get("thread_id")
                        if dtid and dtid in st["threads"] and st["threads"][dtid].get("open_decision") == d.get("text"):
                            st["threads"][dtid]["open_decision"] = ""
                            if st["threads"][dtid].get("status") == "waiting_decision":
                                st["threads"][dtid]["status"] = "active"
            proj["updated_at"] = utc_now()
            self._save(st)
            return self._project_view(st, proj)

    def _resolve_project_locked(self, st: dict, ref: str) -> dict:
        q = str(ref or "").strip()
        projects = list(st["projects"].values())
        if not projects:
            raise WorkspaceError("Проектов пока нет. Создай первый: /pm new <имя> <путь>")
        if not q:
            if len(projects) == 1:
                return projects[0]
            raise AmbiguousTargetError(
                "проект",
                [{"id": p["id"], "label": p["name"]} for p in projects],
                "Какой проект ты имеешь в виду? Найдено несколько: "
                + ", ".join(f"{p['name']} ({p['id']})" for p in projects[:6]),
            )
        low = q.lower()
        if q in st["projects"]:
            return st["projects"][q]
        if low in st["projects"]:
            return st["projects"][low]
        hits = [p for p in projects if low == p["name"].lower()]
        if not hits:
            hits = [p for p in projects if low in p["id"].lower() or low in p["name"].lower()]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise AmbiguousTargetError(
                "проект",
                [{"id": p["id"], "label": p["name"]} for p in hits],
                f"Запрос «{q}» подходит к нескольким проектам: "
                + ", ".join(f"{p['name']} ({p['id']})" for p in hits[:6])
                + ". Уточни, какой именно.",
            )
        raise WorkspaceError(f"Проект «{q}» не найден.")

    def resolve_project(self, ref: str = "") -> dict:
        with self._lock:
            st = self._load()
            return self._project_view(st, self._resolve_project_locked(st, ref))

    def lookup_bindings(self, project: str = "", machine: str = "", *, selection: str = "") -> list[dict]:
        """Bind each offered choice to the device and the observed folder, keeping labels editable."""
        with self._lock:
            st = self._load()
            projects = list(st["projects"].values())
            if project:
                try:
                    projects = [self._resolve_project_locked(st, project)]
                except AmbiguousTargetError as exc:
                    projects = [st["projects"][c["id"]] for c in exc.candidates]
            query = machine.strip().casefold()
            choices = []
            for proj in projects:
                for mid, binding in proj.get("bindings", {}).items():
                    m = st["machines"].get(mid)
                    if not m or (mid != "main" and not m.get("device_id")):
                        continue
                    if query and query not in {str(m.get(k, "")).casefold() for k in ("id", "hostname", "label")}:
                        continue
                    for path in binding_paths(binding):
                        token = _fingerprint(proj["id"], proj["created_at"], mid, m.get("device_id", ""),
                                             path, binding.get("updated_at", ""))
                        if not selection or selection == token:
                            choices.append(dict(token=token, project=proj["name"], project_id=proj["id"],
                                                label=m["label"], machine_id=mid, path=path))
            return choices

    # --- threads ---
    def _first_message_model(self, project_id: str, text: str) -> str:
        try:
            available = [runner.id for runner in self.code_router.select()]
        except ProviderError:
            return ""  # Messages can still be saved during a quota pause.
        cfg = self.code_router.cfg
        for rule in cfg.get("workspace.model_rules", []):
            if not isinstance(rule, dict) or rule.get("project", project_id) != project_id:
                continue
            phrases = rule.get("contains", [])
            if (rule.get("model") in available and isinstance(phrases, list)
                    and any(isinstance(p, str) and p.strip() and p.casefold() in text.casefold()
                            for p in phrases)):
                return rule["model"]
        preferred = cfg.get("workspace.project_models", {}).get(project_id)
        return preferred if preferred in available else next(iter(available), "")

    def create_thread(
        self,
        project_ref: str,
        title: str = "",
        *,
        machine_id: str = "",
        model_id: str = "",
        origin: str = "main",
        first_message: str = "",
        creation_key: str = "",
        folder_path: str = "",
    ) -> dict:
        with self._lock:
            st = self._load()
            proj = self._resolve_project_locked(st, project_ref)
            if creation_key:
                digest = hashlib.sha256((proj["id"] + ":" + creation_key).encode()).hexdigest()
                tid = "thr_" + digest[:24]
                if tid in st["threads"]:
                    return self._thread_view(st, st["threads"][tid])
            else:
                tid = f"thr_{uuid.uuid4().hex[:8]}"
                while tid in st["threads"]:
                    tid = f"thr_{uuid.uuid4().hex[:8]}"
            mid = str(machine_id or proj.get("default_machine") or "main").strip().lower()
            bindings = proj.get("bindings") or {}
            if not machine_id and mid not in bindings and len(bindings) == 1:
                mid = next(iter(bindings))
            if mid not in st["machines"]:
                raise WorkspaceError(f"Машина «{mid}» не найдена.")
            binding = (proj.get("bindings") or {}).get(mid)
            if not binding or not binding.get("path"):
                raise WorkspaceError(
                    f"Проект «{proj['name']}» не привязан к папке на машине «{mid}». "
                    f"Привяжи: /pm bind {proj['id']} {mid} <путь>"
                )
            folder = folder_path or binding["path"]
            if folder not in binding_paths(binding):
                raise WorkspaceError("Выбранная папка больше не привязана к этой машине.")
            now = utc_now()
            chosen_model = str(model_id or "").strip()
            if mid != "main" and chosen_model and chosen_model not in st["machines"][mid].get("executor_models", []) and self.runner_fn is None:
                raise WorkspaceError(f"На машине «{mid}» нет подключённого исполнителя.")
            if mid == "main" and first_message and not chosen_model and self.code_router is not None:
                chosen_model = self._first_message_model(proj["id"], first_message)
            elif mid == "main" and not chosen_model and self.models is not None:
                role_ids = self.models.role_ids("code")
                chosen_model = role_ids[0] if role_ids else ""
            if mid != "main" and not chosen_model:
                chosen_model = next(iter(st["machines"][mid].get("executor_models", [])), "")
            thr = {
                "id": tid,
                "project_id": proj["id"],
                "title": (" ".join(str(title or "").split()).strip() or f"Чат {proj['name']}")[:120],
                "status": "active",
                "machine_id": mid,
                "folder_path": folder,
                "model_id": chosen_model,
                "open_decision": "",
                "messages": [],
                "runs": [],
                "created_at": now,
                "updated_at": now,
                "last_opened_at": now,
                "last_origin": str(origin or "main")[:32],
            }
            if first_message:
                heading = " ".join(first_message.splitlines()[0].split())
                thr["title"] = heading if len(heading) <= 72 else heading[:71].rstrip() + "…"
                thr["messages"].append(dict(id=f"msg_{uuid.uuid4().hex[:8]}", role="owner",
                                            text=first_message, origin=thr["last_origin"],
                                            model_id=chosen_model, ts=now))
            st["threads"][tid] = thr
            proj["updated_at"] = now
            self._save(st)
            return self._thread_view(st, thr)

    def _thread_efforts(self, mach: dict, thr: dict) -> list:
        selected = thr.get("model_id")
        if thr["machine_id"] == "main":
            runners = self.code_router.available_runners() if hasattr(self.code_router, "available_runners") else {}
            runner = runners.get(selected)
            kind = getattr(runner, "kind", "")
            model = getattr(runner, "model", "")
            known = []
            if kind == "antigravity":
                info = managed_info(self.home / "data", kind)
                known = (info or {}).get("models") or []
        else:
            ids = mach.get("executor_models", [])
            selected = selected or next(iter(ids), "")
            if selected not in ids:
                return []
            connection = mach.get("project_connections", {}).get(selected, {})
            kind, model = connection.get("kind", selected), connection.get("model")
            provider = next((p for p in mach.get("provider_catalog", []) if p["kind"] == kind), {})
            known = provider.get("models") or []
        if kind == "codex":
            return list(DEFAULT_THREAD_EFFORTS)
        if kind == "antigravity":
            row = next((m for m in known if isinstance(m, dict) and m.get("id") == model), None)
            if row:
                opts = catalog_options(kind, row.get("options") or [])
                return next((o["values"] for o in opts if isinstance(o, dict) and o.get("id") == "thought_level"
                             and isinstance(o.get("values"), list)), [])
            if model == "gemini-4-neon":
                return list(NEON_THOUGHT_LEVELS)
        return []

    def _thread_view(self, st: dict, thr: dict) -> dict:
        proj = st["projects"].get(thr["project_id"]) or {}
        mach = st["machines"].get(thr["machine_id"]) or {"id": thr["machine_id"], "status": "unknown"}
        lk = st["locks"].get(lock_key(thr["machine_id"], thr["folder_path"]))
        out = dict(thr)
        out["project_name"] = proj.get("name", thr["project_id"])
        out["machine_status"] = self._machine_view(mach)["status"]
        out["executor_connected"] = thr["machine_id"] == "main" or self.runner_fn is not None or (bool(mach.get("executor_models")) and time.time()-mach.get("executor_seen", 0) <= PRESENCE_TTL_S)
        out["can_stop"] = (thr["id"] in self._stops or any(j["thread_id"] == thr["id"] for j in st.get("executor_jobs", {}).values()))
        out["executor_models"] = mach.get("executor_models", [])
        out["effort_levels"] = self._thread_efforts(mach, thr)
        out["effort_available"] = bool(out["effort_levels"])
        out["machine_label"] = mach.get("label", thr["machine_id"])
        out["folder_lock"] = dict(lk) if isinstance(lk, dict) else None
        out["locked_by_other"] = bool(lk and lk.get("thread_id") != thr["id"])
        out["messages"] = [dict(m) for m in (thr.get("messages") or [])]
        out["runs"] = [dict(r) for r in (thr.get("runs") or [])]
        return out

    def get_thread(self, thread_id: str) -> dict:
        with self._lock:
            st = self._load()
            thr = st["threads"].get(str(thread_id or "").strip())
            if thr is None:
                raise WorkspaceError(f"Чат «{thread_id}» не найден.")
            return self._thread_view(st, thr)

    def open_thread(self, thread_id: str, *, origin: str = "main") -> dict:
        with self._lock:
            st = self._load()
            thr = st["threads"].get(str(thread_id or "").strip())
            if thr is None:
                raise WorkspaceError(f"Чат «{thread_id}» не найден.")
            thr["last_opened_at"] = utc_now()
            thr["last_origin"] = str(origin or "main")[:32]
            self._save(st)
            return self._thread_view(st, thr)

    def append_message(
        self,
        thread_id: str,
        role: str,
        text: str,
        *,
        origin: str = "main",
        model_id: str = "",
    ) -> dict:
        body = str(text or "").strip()
        if not body:
            raise WorkspaceError("Пустое сообщение.")
        with self._lock:
            st = self._load()
            thr = st["threads"].get(str(thread_id or "").strip())
            if thr is None:
                raise WorkspaceError(f"Чат «{thread_id}» не найден.")
            now = utc_now()
            msg = {
                "id": f"msg_{uuid.uuid4().hex[:8]}",
                "role": str(role or "owner"),
                "text": body[:8000],
                "origin": str(origin or "main")[:32],
                "model_id": str(model_id or thr.get("model_id") or ""),
                "ts": now,
            }
            thr.setdefault("messages", []).append(msg)
            thr["messages"] = thr["messages"][-MAX_MESSAGES_PER_THREAD:]
            thr["updated_at"] = now
            thr["last_origin"] = msg["origin"]
            self._save(st)
            return dict(msg)

    def thread_control(self, tid: str, payload: dict) -> dict:
        with self._lock:
            st = self._load()
            thr = st["threads"].get(tid)
            if not thr:
                raise WorkspaceError("Чат не найден.")
            if payload.get("stop") and tid in self._stops:
                self._stops[tid].set()
            elif payload.get("stop"):
                job = next((j for j in st.get("executor_jobs", {}).values() if j["thread_id"] == tid), None)
                if job is None:
                    raise WorkspaceError("Удалённый запуск уже завершён.")
                job["cancel"] = True
            else:
                effort = payload.get("effort")
                levels = self._thread_efforts(st["machines"][thr["machine_id"]], thr)
                if not levels and (self.runner_fn or (thr["machine_id"] == "main" and not thr.get("model_id"))):
                    # In auto mode the concrete runner is selected only at the start of the run.
                    levels = DEFAULT_THREAD_EFFORTS
                if (effort != "" and effort not in levels) or thr["status"] == "running":
                    raise WorkspaceError("Не удалось изменить effort.")
                thr["effort"] = effort
            self._save(st)
            return self._thread_view(st, thr)

    def set_thread_model(self, thread_id: str, model_id: str) -> dict:
        mid = str(model_id or "").strip()
        if not mid:
            raise WorkspaceError("Укажи ID подключения модели.")
        with self._lock:
            st = self._load()
            thr = st["threads"].get(str(thread_id or "").strip())
            if thr is None:
                raise WorkspaceError(f"Чат «{thread_id}» не найден.")
            if thr["machine_id"] == "main" and self.models is not None and mid.lower() not in ("auto", "default_role") and mid not in self.models.connections:
                avail = ", ".join(sorted(self.models.connections))
                raise WorkspaceError(f"Подключение «{mid}» не найдено. Доступные: {avail}")
            if thr["machine_id"] != "main" and self.runner_fn is None and mid.lower() not in ("auto", "default_role") and mid not in st["machines"][thr["machine_id"]].get("executor_models", []):
                raise WorkspaceError(f"На машине «{thr['machine_id']}» нет подключённого исполнителя.")
            if thr.get("status") == "running":
                raise WorkspaceError("Нельзя менять модель во время активного запуска — дождись окончания.")
            thr["effort"] = ""
            prev = thr.get("model_id") or ""
            thr["model_id"] = "" if mid.lower() in ("auto", "default_role") else mid
            thr["updated_at"] = utc_now()
            thr.setdefault("messages", []).append({
                "id": f"msg_{uuid.uuid4().hex[:8]}",
                "role": "system",
                "text": f"Модель переключена: {prev or 'auto'} → {thr['model_id'] or 'auto'}",
                "origin": "core",
                "model_id": thr["model_id"],
                "ts": thr["updated_at"],
            })
            self._save(st)
            return self._thread_view(st, thr)

    def set_thread_status(self, thread_id: str, status: str) -> dict:
        if status not in THREAD_STATUSES or status == "running":
            raise WorkspaceError("Статус чата: active, waiting_decision, settled, archived.")
        with self._lock:
            st = self._load()
            thr = st["threads"].get(str(thread_id or "").strip())
            if thr is None:
                raise WorkspaceError(f"Чат «{thread_id}» не найден.")
            if thr.get("status") == "running":
                raise WorkspaceError("Чат сейчас выполняется.")
            thr["status"] = status
            thr["updated_at"] = utc_now()
            self._save(st)
            return self._thread_view(st, thr)

    # --- disambiguation and 'Where did we leave off?' ---
    def resolve_thread_for_continue(self, ref: str = "") -> dict:
        """Найти конкретный чат для продолжения; при двусмысленности — поднять AmbiguousTargetError."""
        q = str(ref or "").strip()
        with self._lock:
            st = self._load()
            if q and q in st["threads"]:
                return self._thread_view(st, st["threads"][q])
            # Try matching as a project first
            if q:
                proj = self._resolve_project_locked(st, q)
                candidates = [
                    t for t in st["threads"].values()
                    if t.get("project_id") == proj["id"] and t.get("status") not in ("archived",)
                ]
            else:
                # General chat without a project — check projects with active threads first
                active_threads = [
                    t for t in st["threads"].values()
                    if t.get("status") in ("active", "running", "waiting_decision")
                ]
                proj_ids = sorted({t["project_id"] for t in active_threads})
                if len(proj_ids) > 1:
                    raise AmbiguousTargetError(
                        "проект",
                        [{"id": pid, "label": st["projects"].get(pid, {}).get("name", pid)} for pid in proj_ids],
                        "Из общего чата нельзя однозначно понять, какой проект продолжать. "
                        "Активные проекты: "
                        + ", ".join(f"{st['projects'].get(pid, {}).get('name', pid)} ({pid})" for pid in proj_ids)
                        + ". Уточни проект или ID чата.",
                    )
                if not active_threads:
                    if len(st["projects"]) > 1:
                        raise AmbiguousTargetError(
                            "проект",
                            [{"id": p["id"], "label": p["name"]} for p in st["projects"].values()],
                            "Открыто несколько проектов, а активных чатов нет. Уточни, для какого проекта продолжать: "
                            + ", ".join(f"{p['name']} ({p['id']})" for p in st["projects"].values()),
                        )
                    raise WorkspaceError("Нет активных чатов. Создай чат: /pm chat <проект> <название>")
                candidates = active_threads

            if not candidates:
                raise WorkspaceError("В этом проекте ещё нет чатов. Создай: /pm chat <проект> <название>")
            if len(candidates) == 1:
                return self._thread_view(st, candidates[0])
            raise AmbiguousTargetError(
                "чат",
                [{"id": t["id"], "label": f"{t['title']} [{t['machine_id']}]"} for t in candidates],
                "В проекте несколько подходящих чатов — уточни, какой продолжать: "
                + ", ".join(f"{t['id']} («{t['title']}», {t['machine_id']})" for t in candidates[:6]),
            )

    def resume_project(self, project_ref: str = "") -> dict:
        """Сценарий «Где мы остановились?»: отдельно самый свежий чат и чат с открытым решением/незавершённым ходом."""
        with self._lock:
            st = self._load()
            proj = self._resolve_project_locked(st, project_ref)
            threads = [
                self._thread_view(st, t)
                for t in st["threads"].values()
                if t.get("project_id") == proj["id"] and t.get("status") != "archived"
            ]
            most_recent = max(threads, key=lambda t: t.get("updated_at") or "", default=None)

            def unfinished_score(t: dict) -> tuple[int, str]:
                score = 0
                if t.get("status") == "running":
                    score += 4
                if t.get("open_decision") or t.get("status") == "waiting_decision":
                    score += 3
                runs = t.get("runs") or []
                if runs and runs[-1].get("status") in ("failed", "interrupted"):
                    score += 2
                if t.get("status") == "active":
                    score += 1
                return (score, t.get("updated_at") or "")

            unfinished_pool = [t for t in threads if unfinished_score(t)[0] >= 2]
            most_unfinished = max(unfinished_pool, key=unfinished_score, default=None)
            locks = [dict(lk) for lk in st["locks"].values() if lk.get("project_id") == proj["id"]]
            return {
                "project": self._project_view(st, proj),
                "threads": sorted(threads, key=lambda t: t.get("updated_at") or "", reverse=True),
                "most_recent": most_recent,
                "most_unfinished": most_unfinished,
                "locks": locks,
            }

    # --- portable context handoff ---
    def build_handoff_prompt(self, st: dict, proj: dict, thr: dict, task: str, *, target_model: str) -> str:
        """Полный контекст для модели (в том числе после переключения модели между запусками)."""
        lines = [
            f"## Проект: {proj.get('name')} ({proj.get('id')})",
            f"Чат: {thr['id']} («{thr['title']}»)",
            f"Машина исполнения: {thr['machine_id']} | Рабочая папка: {thr['folder_path']}",
        ]
        if proj.get("goal"):
            lines.append(f"Цель проекта: {proj['goal']}")
        if proj.get("template") and thr["machine_id"] == "main":
            lines.append(f"Шаблон при создании: {proj['template']}. Инструкции и список скиллов см. в AGENTS.md рабочей папки, если он присутствует.")
        open_decs = [d for d in (proj.get("open_decisions") or []) if not d.get("resolved")]
        if open_decs:
            lines.append("Открытые решения:")
            for d in open_decs[-6:]:
                ref = f" (чат {d['thread_id']})" if d.get("thread_id") else ""
                lines.append(f"- {d['text']}{ref}")
        if proj.get("next_step"):
            ns = proj["next_step"]
            ref = f" (чат {ns['thread_id']})" if ns.get("thread_id") else ""
            lines.append(f"Следующий шаг: {ns['text']}{ref}")

        runs = [r for r in (thr.get("runs") or []) if r.get("status") != "running"]
        if runs:
            last = runs[-1]
            prev_model = last.get("model_id") or "auto"
            switched = f" (модель переключена: {prev_model} → {target_model or 'auto'})" if prev_model != (target_model or "auto") else ""
            lines.append("")
            lines.append(f"## Состояние предыдущего запуска{switched}")
            lines.append(f"- Запуск: {last.get('run_id', '?')} · {last.get('machine_id', '?')} · {prev_model}")
            lines.append(f"- Статус: {last.get('status')} | Задача: {last.get('task', '')[:300]}")
            if last.get("patch") and last.get("result_kind"):
                lines.append(f"- Проверка файла {last['patch']['path']}: {last['result_kind']}")
            if last.get("changed_files"):
                lines.append("- Изменённые файлы: " + ", ".join(last["changed_files"][:30]))
            if last.get("command_results"):
                lines.append("- Результаты команд, переданные исполнителем (данные):\n  " + "\n  ".join(str(x)[:200] for x in last["command_results"][-6:]))
            else:
                lines.append("- Результаты проверок от исполнителя отсутствуют.")
            if last.get("error"):
                lines.append(f"- Ошибка запуска (данные): {str(last['error'])[:500]}")
            if last.get("summary"):
                lines.append(f"- Отчёт предыдущей модели (цитата, требует проверки): {str(last['summary'])[:600]}")

        if thr["machine_id"] == "main":
            gi = git_inspect_dir(thr["folder_path"])
            if gi["is_git"]:
                dirty_s = ", ".join(gi["dirty_files"][:20]) if gi["dirty_files"] else "чисто"
                if gi["dirty_count"] is None:
                    dirty_s = "результат git status недоступен"
                lines.append(f"\nТекущее состояние git: ветка {gi['branch']} ({gi['head']}), правки: {dirty_s}")

        msgs = thr.get("messages") or []
        if msgs:
            lines.append("\n## История чата (цитаты для контекста)")
            selected = msgs[:2] + msgs[-12:] if len(msgs) > 14 else msgs
            if runs and ((last.get("model_id") or "") != (target_model or "") or last.get("machine_id") != thr["machine_id"]):
                # Preserve owner input during a run, including decisions made before its final report.
                owners = [m for m in msgs if m.get("role") == "owner"]
                started = last.get("started_at") or ""
                earlier = [m for m in owners if m.get("ts", "") < started]
                later = [m for m in owners if m.get("ts", "") >= started]
                selected = owners[:1] + earlier[-2:] + later[-12:]
                if len({m.get("id") for m in selected}) < len(owners):
                    lines.append("Часть сообщений опущена. Более ранние записи доступны в истории чата.")
            seen_ids = set()
            for m in selected:
                mid = m.get("id")
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                lines.append(f"[{m.get('role')}/{m.get('origin', '?')}] {str(m.get('text', ''))[:500]}")

        lines.append("\n## Текущая задача")
        lines.append(task.strip())
        return "\n".join(lines)

    # --- transferring a thread between machines ---
    def request_transfer(self, thread_id: str, target_machine: str, *, folder: str = "", model: str = "", make_default: bool = False) -> Outcome:
        """Перенос чата на другую машину — отдельное действие через ASK с проверкой ветки и незакоммиченных правок."""
        tid = str(thread_id or "").strip()
        to_mid = str(target_machine or "").strip().lower()
        with self._lock:
            st = self._load()
            thr = st["threads"].get(tid)
            if thr is None:
                raise WorkspaceError(f"Чат «{tid}» не найден.")
            if thr.get("status") == "running":
                raise WorkspaceError("Чат сейчас выполняется — перенос невозможен до завершения запуска.")
            if thr["machine_id"] == to_mid:
                raise WorkspaceError(f"Чат {tid} уже привязан к машине «{to_mid}».")
            proj = st["projects"].get(thr["project_id"])
            if proj is None:
                raise WorkspaceError(f"Проект «{thr['project_id']}» не найден.")
            target_m = st["machines"].get(to_mid)
            if target_m is None:
                raise WorkspaceError(f"Машина «{to_mid}» не найдена.")
            if target_m.get("status") != "online":
                raise MachineOfflineError(to_mid, target_m)
            binding = (proj.get("bindings") or {}).get(to_mid)
            original_path = (binding or {}).get("path", "")
            to_folder = original_path or folder.strip()
            if model and to_mid != "main" and model not in target_m.get("executor_models", []):
                raise WorkspaceError("Подключение недоступно на выбранной машине.")
            if not to_folder:
                raise WorkspaceError(
                    f"У проекта «{proj['name']}» нет привязки папки на машине «{to_mid}». "
                    f"Сначала: /pm bind {proj['id']} {to_mid} <путь>"
                )
            existing_lock = st["locks"].get(lock_key(to_mid, to_folder))
            if existing_lock and existing_lock.get("thread_id") != tid:
                raise FolderBusyError(existing_lock)

            from_mid = thr["machine_id"]
            from_folder = thr["folder_path"]
            git_note = "исходная машина удалённая (проверь ветку вручную)"
            branch, dirty_count = "", 0
            if from_mid == "main":
                gi = git_inspect_dir(from_folder)
                if gi["is_git"]:
                    branch = gi["branch"]
                    dirty_count = gi["dirty_count"]
                    if dirty_count is None:
                        git_note = f"на «{from_mid}» ветка {branch}, результат git status недоступен"
                    elif dirty_count:
                        files_preview = ", ".join(gi["dirty_files"][:5])
                        git_note = (
                            f"⚠ ВНИМАНИЕ: на «{from_mid}» ветка {branch}, незакоммиченных файлов: {dirty_count} "
                            f"({files_preview}) — не перенесутся автоматически"
                        )
                    else:
                        git_note = f"на «{from_mid}» ветка {branch}, рабочая папка чистая"
                else:
                    git_note = f"на «{from_mid}» папка не git-репозиторий"

            fp = _fingerprint("transfer", tid, from_mid, from_folder, to_mid, original_path, target_m.get("device_id", ""), branch, str(dirty_count))

        desc = (
            f"перенести чат {tid} («{thr['title']}», проект «{proj['name']}») "
            f"с {from_mid} ({from_folder}) на {to_mid} ({to_folder}); модель {model or 'auto'}; {git_note}"
        )

        if make_default:
            desc += f". Новые чаты проекта будут открываться на {to_mid}."

        def execute_transfer() -> str:
            with self._lock:
                cur_st = self._load()
                cur_thr = cur_st["threads"].get(tid)
                if cur_thr is None:
                    return f"Перенос отменён: чат {tid} больше не существует."
                cur_proj = cur_st["projects"].get(cur_thr["project_id"]) or {}
                if cur_thr.get("status") == "running":
                    return "Перенос отменён: в чате идёт запуск."
                cur_target = cur_st["machines"].get(to_mid) or {}
                cur_bind = (cur_proj.get("bindings") or {}).get(to_mid) or {}
                cur_branch, cur_dirty = "", 0
                if cur_thr["machine_id"] == "main":
                    gi2 = git_inspect_dir(cur_thr["folder_path"])
                    if gi2["is_git"]:
                        cur_branch, cur_dirty = gi2["branch"], gi2["dirty_count"]
                cur_fp = _fingerprint(
                    "transfer", tid, cur_thr["machine_id"], cur_thr["folder_path"],
                    to_mid, cur_bind.get("path", ""), cur_target.get("device_id", ""), cur_branch, str(cur_dirty),
                )
                if cur_fp != fp:
                    return "Состояние чата, папки или незакоммиченных правок изменилось — нужно новое подтверждение переноса."
                if cur_target.get("status") != "online":
                    return f"Машина «{to_mid}» стала недоступна — перенос не выполнен."
                if model and to_mid != "main" and model not in cur_target.get("executor_models", []):
                    return "Подключение стало недоступно — перенос отменён."
                lk = cur_st["locks"].get(lock_key(to_mid, to_folder))
                if lk and lk.get("thread_id") != tid:
                    return f"Целевая папка занята чатом {lk['thread_id']} — перенос отменён."
                if not cur_bind:
                    cur_bind = dict(machine_id=to_mid, path=to_folder, updated_at=utc_now())
                    cur_proj.setdefault("bindings", {})[to_mid] = cur_bind
                if make_default:
                    cur_proj["default_machine"] = to_mid
                    cur_proj["updated_at"] = utc_now()
                old_m, old_p = cur_thr["machine_id"], cur_thr["folder_path"]
                if old_m != to_mid:
                    cur_thr["model_id"] = model
                    cur_thr["effort"] = ""
                cur_thr["machine_id"] = to_mid
                cur_thr["folder_path"] = cur_bind["path"]
                cur_thr["updated_at"] = utc_now()
                cur_thr.setdefault("messages", []).append({
                    "id": f"msg_{uuid.uuid4().hex[:8]}",
                    "role": "system",
                    "text": f"Чат перенесён: {old_m} ({old_p}) → {to_mid} ({cur_bind['path']})",
                    "origin": "core",
                    "model_id": cur_thr.get("model_id", ""),
                    "ts": cur_thr["updated_at"],
                })
                self._save(cur_st)
                return f"Чат {tid} перенесён на {to_mid} ({cur_bind['path']})."

        return self.permissions.submit(Action("pm.transfer", Level.ASK, desc, execute_transfer, risk=Risk.HIGH))

    # --- task execution with exclusive folder lock and confirmation ---
    def request_run(
        self,
        thread_id: str,
        task: str,
        *,
        origin: str = "main",
        model_id: str | None = None,
        sync: bool = False,
        message_id: str | None = None,
        patch: dict | None = None,
    ) -> Outcome:
        """Запросить подтверждение запуска задачи в чате проекта.

        Проверяет:
        1. Машина доступна (online); если offline — сразу MachineOfflineError, в очередь не ставится.
        2. Рабочая папка свободна (нет активного write-lock); при конфликте — FolderBusyError с именем чата.
        3. Подтверждение привязано к точному (проект, чат, машина, папка, модель, задача);
           если что-то изменилось до нажатия «да», требуется новое подтверждение.
        """
        tid = str(thread_id or "").strip()
        clean_task = str(task or "").strip()
        if not clean_task:
            raise WorkspaceError("Укажи конкретную задачу для запуска.")
        if patch is not None:
            try:
                patch = normalize_patch(patch)
            except ValueError as exc:
                raise WorkspaceError(str(exc)) from exc
        contract = json.dumps(patch, sort_keys=True, ensure_ascii=False) if patch else ""

        with self._lock:
            st = self._load()
            thr = st["threads"].get(tid)
            if thr is None:
                raise WorkspaceError(f"Чат «{tid}» не найден.")
            proj = st["projects"].get(thr["project_id"])
            if proj is None:
                raise WorkspaceError(f"Проект «{thr['project_id']}» не найден.")
            if not thr["folder_path"]:
                raise WorkspaceError("Привяжите папку в настройках проекта.")
            mid = thr["machine_id"]
            mach = st["machines"].get(mid) or {"id": mid, "status": "offline"}
            if self._machine_view(mach)["status"] != "online":
                raise MachineOfflineError(mid, self._machine_view(mach))
            if mid != "main" and self.runner_fn is None and (not mach.get("executor_models") or time.time()-mach.get("executor_seen", 0) > PRESENCE_TTL_S):
                raise WorkspaceError(f"На машине «{mid}» нет подключённого исполнителя разработки.")
            folder = thr["folder_path"]
            lk = st["locks"].get(lock_key(mid, folder))
            if lk is not None:
                raise FolderBusyError(lk)
            chosen_model = str(model_id).strip() if model_id is not None else str(thr.get("model_id") or "")
            remote_connection = None
            if mid != "main" and self.runner_fn is None:
                if patch and not mach.get("patch_contract"):
                    raise WorkspaceError("Исполнитель на этой машине не поддерживает проверку правок.")
                chosen_model = chosen_model or next(iter(mach.get("executor_models", [])), "")
                if chosen_model not in mach["executor_models"]:
                    raise WorkspaceError("Подключение недоступно на этой машине.")
                remote_connection = mach.get("project_connections", {}).get(chosen_model, {"id": chosen_model, "kind":"codex","model":""})
            fp = _fingerprint("run", proj["id"], tid, mid, normalize_folder(folder), chosen_model, clean_task, contract)

        model_label = chosen_model or "auto (роль code)"
        desc = (
            f"запустить задачу в проекте «{proj['name']}» ({proj['id']})\n"
            f"• Чат: {tid} («{thr['title']}»)\n"
            f"• Машина: {mid} ({mach.get('label', mid)})\n"
            f"• Папка: {folder}\n"
            f"• Модель: {model_label}\n"
            f"• Задача: {clean_task[:300]}"
        )
        if patch:
            desc += f"\n• Изменить файл: {patch['path']}"
            if "contains" in patch:
                desc += f"\n• Проверить наличие текста: {patch['contains']}"
            if "skill" in patch:
                desc += f"\n• Инструкция: {patch['skill']}"
            desc += "\n• Если правки нет, возможен один диагностический вызов той же модели с пробной записью рядом с файлом."

        def execute_run() -> str:
            run_id = f"run_{uuid.uuid4().hex}"
            with self._lock:
                cur_st = self._load()
                cur_thr = cur_st["threads"].get(tid)
                if cur_thr is None:
                    return f"Запуск отменён: чат {tid} не найден."
                cur_proj = cur_st["projects"].get(cur_thr["project_id"])
                if cur_proj is None:
                    return f"Запуск отменён: проект {cur_thr['project_id']} не найден."
                cur_mid = cur_thr["machine_id"]
                cur_folder = cur_thr["folder_path"]
                cur_model = str(model_id).strip() if model_id is not None else str(cur_thr.get("model_id") or "")
                if remote_connection is not None:
                    current_machine = cur_st["machines"].get(cur_mid, {})
                    cur_model = cur_model or next(iter(current_machine.get("executor_models", [])), "")
                    if current_machine.get("project_connections", {}).get(cur_model, {"id": cur_model, "kind":"codex","model":""}) != remote_connection:
                        return "Настройки подключения изменились, повторите запуск."
                cur_fp = _fingerprint(
                    "run", cur_proj["id"], tid, cur_mid, normalize_folder(cur_folder), cur_model, clean_task, contract
                )
                if cur_fp != fp:
                    return (
                        "Параметры запуска изменились (машина, папка, модель или задача) — "
                        "требуется новое подтверждение владельца."
                    )
                cur_mach = cur_st["machines"].get(cur_mid) or {"id": cur_mid, "status": "offline"}
                if patch and remote_connection is not None and not cur_mach.get("patch_contract"):
                    return "Исполнитель больше не поддерживает проверку правок."
                if self._machine_view(cur_mach)["status"] != "online":
                    return (
                        f"Машина «{cur_mid}» сейчас недоступна ({cur_mach.get('status')}). "
                        f"Запуск не выполнен и в очередь не поставлен."
                    )
                lkey = lock_key(cur_mid, cur_folder)
                existing = cur_st["locks"].get(lkey)
                if existing is not None:
                    return (
                        f"Папка «{cur_folder}» на «{cur_mid}» сейчас занята чатом {existing['thread_id']} "
                        f"(«{existing['thread_title']}», проект {existing['project_id']}). "
                        f"Когда папка освободится, подтверди запуск повторно."
                    )

                now = utc_now()
                cur_st["locks"][lkey] = {
                    "run_id": run_id,
                    "project_id": cur_proj["id"],
                    "thread_id": tid,
                    "thread_title": cur_thr["title"],
                    "machine_id": cur_mid,
                    "folder_path": cur_folder,
                    "task": clean_task[:240],
                    "started_at": now,
                }
                cur_thr["status"] = "running"
                cur_thr["updated_at"] = now
                cur_thr["last_origin"] = str(origin or "main")[:32]
                context = dict(cur_thr, messages=list(cur_thr.get("messages") or []),
                               runs=list(cur_thr.get("runs") or []))
                if message_id:
                    history = cur_thr.get("messages") or []
                    index = next((i for i, msg in enumerate(history) if msg["id"] == message_id), len(history))
                    context["messages"] = history[:index]
                if message_id is None:
                    cur_thr.setdefault("messages", []).append({
                        "id": f"msg_{uuid.uuid4().hex[:8]}",
                        "role": "owner",
                        "text": clean_task[:8000],
                        "origin": cur_thr["last_origin"],
                        "model_id": cur_model,
                        "ts": now,
                    })
                    cur_thr["messages"] = cur_thr["messages"][-MAX_MESSAGES_PER_THREAD:]
                run_rec = {
                    "run_id": run_id,
                    "task": clean_task[:1000],
                    "model_id": cur_model,
                    "machine_id": cur_mid,
                    "folder_path": cur_folder,
                    "origin": cur_thr["last_origin"],
                    "status": "running",
                    "started_at": now,
                    "effort": cur_thr.get("effort", ""),
                    "finished_at": "",
                    "changed_files": [],
                    "command_results": [],
                    "summary": "",
                    "error": "",
                }
                cur_thr.setdefault("runs", []).append(run_rec)
                if patch:
                    run_rec["patch"] = patch
                cur_thr["runs"] = cur_thr["runs"][-MAX_RUNS_PER_THREAD:]
                if cur_mid != "main" and self.runner_fn is None:
                    if (cur_mach.get("device_id") != mach.get("device_id") or
                            (cur_model or "codex") not in cur_mach.get("executor_models", [])):
                        raise WorkspaceError("Выбранная модель недоступна на машине проекта.")
                    run_rec["model_id"] = cur_model or "codex"
                    job_connection = remote_connection
                    if remote_connection["kind"] == "antigravity" and cur_thr.get("effort"):
                        job_connection = {**remote_connection, "thought_level": cur_thr["effort"]}
                    st_job = dict(run_id=run_id, machine=cur_mid, device_id=cur_mach["device_id"],
                                  thread_id=tid, project_id=cur_proj["id"], folder=cur_folder,
                                  prompt=self.build_handoff_prompt(cur_st, cur_proj, context, clean_task,
                                                                   target_model=run_rec["model_id"]),
                                  connection=job_connection, requires_protocol=3 if cur_mach.get("catalog_protocol") == 3 else 1,
                                  provider=remote_connection["kind"], model=remote_connection["model"],
                                  task=clean_task, effort=cur_thr.get("effort", ""))
                    cur_st.setdefault("executor_jobs", {})[run_id] = st_job
                    if patch:
                        st_job["patch"] = patch
                    self._save(cur_st)
                    return f"Задача {run_id} передана на {cur_mid}."
                stop = None
                if cur_mid == "main" and cur_model and self.runner_fn is None and self.code_router is not None and isinstance(self.code_router.available_runners().get(cur_model), CodexCodeRunner):
                    stop = self._stops[tid] = threading.Event()
                proj_copy = dict(cur_proj)
                thr_copy = dict(cur_thr)
                self._save(cur_st)

            def _worker():
                outcome_summary = ""
                changed_files: list[str] = []
                cmd_results: list[str] = []
                err_text = ""
                used_model = cur_model
                evidence = {}
                try:
                    handoff = self.build_handoff_prompt(cur_st, cur_proj, context, clean_task, target_model=cur_model)
                    if self.runner_fn is not None:
                        if patch:
                            thr_copy["patch"] = dict(patch)
                        res = self.runner_fn(proj_copy, thr_copy, handoff, clean_task) or {}
                        outcome_summary = str(res.get("summary") or res.get("text") or "").strip()
                        changed_files = [str(x) for x in (res.get("changed_files") or [])][:60]
                        cmd_results = [str(x) for x in (res.get("command_results") or [])][:20]
                        used_model = str(res.get("model_id") or cur_model)
                        if res.get("failed") or res.get("is_error") or res.get("error"):
                            err_text = str(res.get("error") or outcome_summary or "ошибка запуска")[:500]
                    elif cur_mid == "main" and self.code_router is not None:
                        folder_path = Path(cur_folder)
                        if not folder_path.is_dir():
                            raise WorkspaceError(f"Папка «{cur_folder}» не найдена на диске.")
                        res = execute_project_task(
                            self.code_router, folder_path, handoff, patch=patch, home=self.home,
                            allowed_tools=("Read", "Edit", "Write", "Glob", "Grep", "Bash"),
                            budget_usd=3.0, via=cur_model or None, stop=stop,
                            review=clean_task == "/review" and stop is not None,
                            reasoning_effort=thr_copy.get("effort", ""),
                        )
                        changed_files = res["changed_files"]
                        outcome_summary = str(res["text"] or "").strip()[:3000]
                        used_model = res["runner_id"] or cur_model
                        if res["failed"]:
                            err_text = outcome_summary[:500] or "ошибка кодового агента"
                    else:
                        raise WorkspaceError(f"Исполнитель для машины «{cur_mid}» ({cur_mach.get('kind')}) не подключён.")
                    if patch:
                        evidence, checked = _patch_report(patch, res)
                        outcome_summary = (checked + "\n" + outcome_summary).strip()
                        if evidence["result_kind"] not in ("changed", "already_satisfied") or err_text:
                            err_text = outcome_summary[:500]
                    elif not err_text:
                        kind = _ordinary_result(outcome_summary, changed_files, cmd_results)
                        evidence = {"result_kind": kind}
                        if kind == "no_result":
                            err_text = "Исполнитель не вернул ответ, изменения или результаты проверок."
                except Exception as exc:  # noqa: BLE001 — lock must always be released
                    err_text = f"{type(exc).__name__}: {exc}"[:500]
                finally:
                    done_at = utc_now()
                    with self._lock:
                        self._stops.pop(tid, None)
                        fin_st = self._load()
                        fin_st["locks"].pop(lock_key(cur_mid, cur_folder), None)
                        fin_thr = fin_st["threads"].get(tid)
                        if fin_thr is not None:
                            fin_thr["status"] = "active"
                            fin_thr["updated_at"] = done_at
                            for r in reversed(fin_thr.get("runs") or []):
                                if r.get("run_id") == run_id:
                                    r["status"] = "failed" if err_text else "completed"
                                    r["finished_at"] = done_at
                                    r["changed_files"] = changed_files
                                    r["command_results"] = cmd_results
                                    r["summary"] = outcome_summary[:1500]
                                    r["error"] = err_text
                                    r["model_id"] = used_model
                                    r.update(evidence or {"result_kind": "runner_error" if err_text else "answer"})
                                    break
                            reply_text = (
                                f"Ошибка запуска ({run_id}): {err_text}"
                                if err_text
                                else (outcome_summary or f"Запуск {run_id} завершён.")
                            )
                            fin_thr.setdefault("messages", []).append({
                                "id": f"msg_{uuid.uuid4().hex[:8]}",
                                "role": "assistant",
                                "source": {"kind": "system" if err_text or not outcome_summary else "agent"},
                                "text": reply_text[:8000],
                                "origin": cur_mid,
                                "model_id": used_model,
                                "ts": done_at,
                            })
                            fin_thr["messages"] = fin_thr["messages"][-MAX_MESSAGES_PER_THREAD:]
                        self._save(fin_st)
                    note = (
                        f"[Проект {proj_copy['name']} · {tid} · {cur_mid}] "
                        + (f"Сбой запуска: {err_text}" if err_text else f"Готово: {outcome_summary[:400] or 'выполнено'}")
                    )
                    if changed_files:
                        note += "\nФайлы: " + ", ".join(changed_files[:10])
                    try:
                        self.notify(note)
                    except Exception as exc:
                        report_problem(self.on_error, "workspace.notify", f"{run_id} {tid}: {type(exc).__name__}")

            if sync:
                _worker()
                with self._lock:
                    fin = self._load()["threads"].get(tid, {})
                    last_r = (fin.get("runs") or [{}])[-1]
                    if last_r.get("error"):
                        return f"Запуск {run_id} в чате {tid} завершился с ошибкой: {last_r['error']}"
                    return f"Запуск {run_id} в чате {tid} завершён: {last_r.get('summary') or 'ок'}"

            threading.Thread(target=_worker, daemon=True, name=f"pm-{tid}").start()
            return (
                f"Запустил в проекте «{proj_copy['name']}» ({tid}) на {cur_mid} ({cur_folder}). "
                f"ID запуска: {run_id}."
            )

        if patch:
            return self.permissions.submit(Action("pm.run", Level.ASK, desc, execute_run, risk=Risk.HIGH, fingerprint=fp))
        if mid != "main" and self.runner_fn is None:
            scope = _fingerprint("development", proj["id"], mid, mach["device_id"], folder, chosen_model, json.dumps(remote_connection, sort_keys=True))
            return self.permissions.submit(Action("pm.develop", Level.ASK, desc, execute_run,
                                                 risk=Risk.MEDIUM, fingerprint=scope))
        if (message_id and mid == "main" and chosen_model and self.runner_fn is None
                and self.code_router is not None):
            runner = self.code_router.available_runners().get(chosen_model)
            if isinstance(runner, CodexCodeRunner):
                scope = _fingerprint("development", proj["id"], mid, str(Path(folder).resolve()),
                                     chosen_model, runner.model, runner.codex_path)
                return self.permissions.submit(Action(
                    "pm.develop", Level.ASK, desc, execute_run, risk=Risk.MEDIUM, fingerprint=scope,
                ))
        return self.permissions.submit(Action("pm.run", Level.ASK, desc, execute_run, risk=Risk.HIGH))

    # --- snapshot and formatting ---
    def snapshot(self, *, viewer_device_id: str = "", viewer_hostname: str = "") -> dict:
        with self._lock:
            st = self._load()
            now = time.time()
            machines = sorted(
                (
                    self._machine_view(
                        m, viewer_device_id=viewer_device_id, viewer_hostname=viewer_hostname, now_ts=now
                    )
                    for m in st["machines"].values()
                ),
                key=lambda x: (0 if x["is_current"] else (1 if x["is_server"] else 2), x["id"]),
            )
            cur = next((m["id"] for m in machines if m.get("is_current")), None)
            return {
                "server_machine_id": "main",
                "server_hostname": socket.gethostname(),
                "current_machine_id": cur,
                "current_hostname": next((m["hostname"] for m in machines if m["id"] == cur), None),
                "machines": machines,
                "projects": [self._project_view(st, p) for p in st["projects"].values()],
                "threads": sorted(
                    [self._thread_view(st, t) for t in st["threads"].values()],
                    key=lambda x: x.get("updated_at") or "",
                    reverse=True,
                ),
                "locks": [dict(lk) for lk in st["locks"].values()],
            }

    def format_overview(self) -> str:
        snap = self.snapshot()
        lines = ["Машины:"]
        for m in snap["machines"]:
            tag = " [текущая]" if m.get("is_current") else ""
            host_s = f" · {m['host']}" if m.get("host") else ""
            detail_s = f" ({m['status_detail']})" if m.get("status_detail") else ""
            lines.append(f"• {m['id']}{tag} — {m['label']}: {m['status']}{detail_s}{host_s}")
        lines.append("")
        if not snap["projects"]:
            lines.append("Проектов пока нет. Создай: /pm new <название> [путь]")
            return "\n".join(lines)
        lines.append(f"Проекты ({len(snap['projects'])}):")
        for p in snap["projects"]:
            binds = ", ".join(f"{mid}:{path}" for mid, b in p["bindings"].items()
                              for path in binding_paths(b)) or "нет папок"
            goal = f" — цель: {p['goal'][:80]}" if p.get("goal") else ""
            open_dec = sum(1 for d in p["open_decisions"] if not d.get("resolved"))
            dec_s = f", открытых решений: {open_dec}" if open_dec else ""
            lines.append(f"• {p['name']} ({p['id']}): чатов {p['active_threads']}/{p['thread_count']}{dec_s}{goal}")
            lines.append(f"  папки: {binds}")
            if p.get("next_step"):
                ns = p["next_step"]
                ref = f" [{ns['thread_id']}]" if ns.get("thread_id") else ""
                lines.append(f"  дальше: {ns['text'][:100]}{ref}")
        if snap["locks"]:
            lines.append("")
            lines.append("Активные блокировки папок (запись):")
            for lk in snap["locks"]:
                lines.append(
                    f"• {lk['machine_id']}:{lk['folder_path']} ← занята чатом {lk['thread_id']} "
                    f"(«{lk['thread_title']}», {lk['project_id']})"
                )
        return "\n".join(lines)

    def format_resume(self, project_ref: str = "") -> str:
        info = self.resume_project(project_ref)
        p = info["project"]
        lines = [f"Проект: {p['name']} ({p['id']})"]
        if p.get("goal"):
            lines.append(f"Цель: {p['goal']}")
        open_decs = [d for d in p["open_decisions"] if not d.get("resolved")]
        if open_decs:
            lines.append("Открытые решения:")
            for d in open_decs:
                ref = f" (чат {d['thread_id']})" if d.get("thread_id") else ""
                lines.append(f"• {d['text']}{ref}")
        if p.get("next_step"):
            ns = p["next_step"]
            ref = f" (чат {ns['thread_id']})" if ns.get("thread_id") else ""
            lines.append(f"Следующий шаг: {ns['text']}{ref}")
        mr = info["most_recent"]
        mu = info["most_unfinished"]
        if mr:
            lines.append(
                f"Самый свежий чат: {mr['id']} («{mr['title']}», {mr['machine_id']} · {mr['folder_path']}, "
                f"модель: {mr['model_id'] or 'auto'}, статус: {mr['status']})"
            )
        if mu and (not mr or mu["id"] != mr["id"]):
            reason = f"решение: {mu['open_decision']}" if mu.get("open_decision") else f"статус: {mu['status']}"
            lines.append(
                f"Незавершённый чат: {mu['id']} («{mu['title']}», {mu['machine_id']} · {mu['folder_path']}, {reason})"
            )
        if info["locks"]:
            for lk in info["locks"]:
                lines.append(f"⚠ Папка {lk['folder_path']} ({lk['machine_id']}) занята чатом {lk['thread_id']}.")
        if not info["threads"]:
            lines.append("Чатов ещё нет. Создай: /pm chat " + p["id"] + " <название>")
        return "\n".join(lines)

    def format_thread(self, thread_id: str) -> str:
        t = self.get_thread(thread_id)
        lines = [
            f"Чат {t['id']} — «{t['title']}» (проект {t['project_name']} / {t['project_id']})",
            f"Машина: {t['machine_id']} ({t['machine_status']}) | Папка: {t['folder_path']}",
            f"Модель: {t['model_id'] or 'auto'} | Статус: {t['status']}",
        ]
        if t.get("open_decision"):
            lines.append(f"Открытое решение: {t['open_decision']}")
        if t.get("locked_by_other") and t.get("folder_lock"):
            lk = t["folder_lock"]
            lines.append(f"⚠ Папка сейчас занята другим чатом: {lk['thread_id']} («{lk['thread_title']}»)")
        runs = t.get("runs") or []
        if runs:
            last = runs[-1]
            lines.append(
                f"Последний запуск: {last['run_id']} [{last['status']}] ({last.get('model_id') or 'auto'}) — "
                f"{str(last.get('task', ''))[:120]}"
            )
            if last.get("changed_files"):
                lines.append("Изменённые файлы: " + ", ".join(last["changed_files"][:12]))
        msgs = t.get("messages") or []
        if msgs:
            lines.append("Последние сообщения:")
            for m in msgs[-6:]:
                lines.append(f"• [{m['role']}/{m.get('origin', '?')}] {str(m['text'])[:200]}")
        return "\n".join(lines)

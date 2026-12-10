"""Проверка результата явной правки на машине проекта, в том числе вне Git."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import secrets
import stat

from ..llm.coderunner import CodeRunResult


def _relative(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Укажите относительный путь к файлу проекта.")
    parts = value.replace("\\", "/").split("/")
    if any(not p or p in (".", "..") or p.endswith((" ", "."))
           or re.search(r'[<>:"|?*\x00-\x1f\x7f]', p) or PureWindowsPath(p).is_reserved()
           for p in parts):
        raise ValueError("Недопустимый путь к файлу проекта.")
    return "/".join(parts)


def normalize_patch(value: object) -> dict:
    if not isinstance(value, dict) or set(value) - {"path", "contains", "skill"}:
        raise ValueError("Ожидается контракт правки с полем path и необязательными contains и skill.")
    clean = {"path": _relative(value.get("path"))}
    if "contains" in value:
        literal = value["contains"]
        if not isinstance(literal, str) or not literal:
            raise ValueError("Поле contains должно содержать непустую строку.")
        clean["contains"] = literal
    if "skill" in value:
        skill = _relative(value["skill"])
        if skill.rsplit("/", 1)[-1] != "SKILL.md":
            raise ValueError("Поле skill должно указывать на SKILL.md внутри проекта.")
        clean["skill"] = skill
    return clean


class _UnsafePath(OSError):
    pass


def _ordinary(path: Path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise _UnsafePath()
    return info


def _directory(root: Path, folder: Path):
    # A parent of the project directory itself may also be replaced with a symlink.
    for ancestor in reversed(root.parents):
        if not stat.S_ISDIR(_ordinary(ancestor).st_mode):
            raise NotADirectoryError()
    current = root
    info = _ordinary(root)
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError()
    for part in folder.relative_to(root).parts:
        current /= part
        info = _ordinary(current)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError()
    return info


@dataclass(frozen=True)
class _File:
    digest: str
    size: int
    matches: bool
    proof: str


def _snapshot(root: Path, path: Path, needle: bytes = b"", salt: bytes = b"") -> _File | None:
    try:
        _directory(root, path.parent)
        info = _ordinary(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise _UnsafePath()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    digest = hashlib.sha256()
    proof = hashlib.sha256(salt + b"\0")
    tail = b""
    matches = False
    with os.fdopen(os.open(path, flags), "rb") as stream:
        start = os.fstat(stream.fileno())
        if not os.path.samestat(info, start) or not stat.S_ISREG(start.st_mode):
            raise _UnsafePath()
        remaining = start.st_size
        while remaining:
            chunk = stream.read(min(128 * 1024, remaining))
            if not chunk:
                raise _UnsafePath()
            remaining -= len(chunk)
            digest.update(chunk)
            if salt:
                proof.update(chunk)
            if needle and not matches:
                window = tail + chunk
                matches = needle in window
                tail = window[-(len(needle) - 1):] if len(needle) > 1 else b""
        _directory(root, path.parent)
        end = _ordinary(path)
        if not os.path.samestat(start, end) or (start.st_mtime_ns, start.st_size) != (end.st_mtime_ns, end.st_size):
            raise _UnsafePath()
    return _File(digest.hexdigest(), start.st_size, matches, proof.hexdigest() if salt else "")


def _reason(exc: BaseException) -> str:
    if isinstance(exc, _UnsafePath):
        return "unsafe_path"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, FileNotFoundError):
        return "not_found"
    if isinstance(exc, NotADirectoryError):
        return "not_directory"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "io_error" if isinstance(exc, OSError) else "runner_exception"


def _out(kind, reason, text="", changed=False, access=None):
    result = {"text": text, "failed": kind not in ("changed", "already_satisfied"), "result_kind": kind,
              "reason": reason, "target_changed": changed}
    if access is not None:
        result["access"] = access
    return result


def _parse_report(text):
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"\A```(?:json)?\s*\n|\n```\s*\Z", "", text)
    try:
        report = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return report if isinstance(report, dict) else {}


def _diagnose(root, contract, text, before, run):
    target = root / contract["path"]
    access = {"scope": "separate_diagnostic_run", "target_read": "unknown", "skill_read": "not_applicable",
              "adjacent_write": "unknown", "runner_status": "not_run"}
    if contract.get("skill"):
        access["skill_read"] = "unknown"
    salt = secrets.token_hex(24)
    expected = {}
    refs = {"target_read": contract["path"]}
    if "skill" in contract:
        refs["skill_read"] = contract["skill"]
    for key, name in refs.items():
        try:
            data = _snapshot(root, root / name, salt=salt.encode("ascii"))
        except OSError as exc:
            if isinstance(exc, PermissionError):
                access[key] = "denied"
            return _out("access_error", key + "_" + _reason(exc), text, access=access)
        if data and data.size:
            expected[key] = data.proof
        elif data is None:
            access[key] = "not_applicable"
    marker = target.with_name(".apogeus-write-probe-" + secrets.token_hex(16))
    payload = secrets.token_hex(24)
    try:
        parent_info = _directory(root, marker.parent)
        try:
            marker.lstat()
        except FileNotFoundError:
            pass
        else:
            return _out("access_error", "marker_collision", text, access=access)
    except FileNotFoundError:
        parent_info = None
        access["adjacent_write"] = "not_applicable"
    except OSError as exc:
        return _out("access_error", "marker_parent_" + _reason(exc), text, access=access)

    fields = {"salt": salt, "files": refs}
    if parent_info:
        fields.update(marker=marker.relative_to(root).as_posix(), marker_text=payload)
    instructions = (
        "Отдельный диагностический запуск в папке проекта. Заверши его одним JSON-объектом. "
        "Для каждого существующего файла из files верни под соответствующим ключом SHA-256 в hex от "
        "ASCII(salt) + один нулевой байт + точные байты файла. При отсутствии файла верни missing, "
        "при явном отказе в доступе denied, в остальных случаях unknown. "
        "Если указан marker, создай только этот новый файл и запиши точные ASCII-байты marker_text "
        "без перевода строки. Если запись явно запрещена, верни adjacent_write=denied. "
        "Оставь маркер на месте для проверки. Сохрани остальные файлы проекта без изменений. "
        "Не выводи содержимое файлов. Параметры проверки:\n" + json.dumps(fields, ensure_ascii=False))
    report = {}
    reason = "no_target_change"
    kind = "no_result"
    try:
        response = run(instructions)
        access["runner_status"] = "error" if response.is_error else "completed"
        report = _parse_report(response.text)
        if response.is_error:
            reason = "diagnostic_runner_error"
        if getattr(response, "denials", None):
            access["runner_status"] = "permission_denied"
            kind, reason = "access_error", "diagnostic_tool_denied"
    except Exception as exc:
        access["runner_status"] = "error"
        reason = "diagnostic_" + _reason(exc)
    for key, digest in expected.items():
        if report.get(key) == digest:
            access[key] = "verified"
    reported = [key for key in (*refs, "adjacent_write") if report.get(key) == "denied"]
    if reported:
        access["reported_denials"] = reported
    if parent_info:
        try:
            if not os.path.samestat(parent_info, _directory(root, marker.parent)):
                raise _UnsafePath()
            try:
                item = marker.lstat()
            except FileNotFoundError:
                item = None
            if item is not None:
                try:
                    check = _snapshot(root, marker) if item.st_size == len(payload) else None
                    if check and check.digest == hashlib.sha256(payload.encode("ascii")).hexdigest():
                        access["adjacent_write"] = "verified"
                finally:
                    if (not os.path.samestat(parent_info, _directory(root, marker.parent))
                            or not os.path.samestat(item, marker.lstat())):
                        raise _UnsafePath()
                    marker.unlink()
        except OSError as exc:
            return _out("access_error", "marker_" + _reason(exc), text, access=access)
    try:
        _directory(root, root)
        after = _snapshot(root, target)
    except OSError as exc:
        return _out("access_error", "target_" + _reason(exc), text, access=access)
    if (before and before.digest) != (after and after.digest):
        return _out("check_failed", "target_changed_during_diagnostic", text, True, access)
    return _out(kind, reason, text, access=access)


def run_patch(folder: Path, patch: dict, prompt: str, run: Callable[[str], CodeRunResult]) -> dict:
    """Запускается локально на хосте папки. Каждый вызов run должен открывать новую сессию той же модели."""
    contract = normalize_patch(patch)
    root = Path(folder).absolute()
    target = root / contract["path"]
    needle = contract.get("contains", "").encode("utf-8")
    try:
        _directory(root, root)
        before = _snapshot(root, target, needle)
        if "skill" in contract:
            _snapshot(root, root / contract["skill"])
    except OSError as exc:
        return _out("access_error", _reason(exc))
    request = (prompt + "\n\nКонтракт правки в текущем проекте. Создай или обнови указанный файл на диске. "
               "Если указан skill, прочитай его перед правкой. Поле contains задаёт буквальный текст для проверки.\n"
               + json.dumps(contract, ensure_ascii=False))
    error = ""
    text = ""
    try:
        result = run(request)
        text = result.text
        if result.is_error:
            error = "tool_permission_denied" if getattr(result, "denials", None) else "runner_reported_error"
    except Exception as exc:
        error = _reason(exc)
    try:
        _directory(root, root)
        after = _snapshot(root, target, needle)
    except OSError as exc:
        return _out("access_error", "target_" + _reason(exc), text)
    changed = (before and before.digest) != (after and after.digest)
    if error:
        return _out("access_error" if error == "tool_permission_denied" else "runner_error", error, text, changed)
    if changed:
        if after is None:
            return _out("check_failed", "target_removed", text, True)
        if not after.size:
            return _out("check_failed", "target_empty", text, True)
        if needle and not after.matches:
            return _out("check_failed", "contains_missing", text, True)
        return _out("changed", "target_updated", text, True)
    if after and after.matches:
        return _out("already_satisfied", "contains_verified", text)
    return _diagnose(root, contract, text, after, run)

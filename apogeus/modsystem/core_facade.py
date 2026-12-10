"""Read-only фасад системных данных ядра для системных модулей (permissions.core)."""
from __future__ import annotations

import json
from pathlib import Path

from .manifest import Manifest
from ..runtime.diagnostics import report_problem


class CoreFacade:
    """Read-only фасад к системным данным ядра. Доступен только system-модулям по permissions.core."""

    def __init__(self, manifest: Manifest, data_dir: Path, on_error=None):
        self._manifest = manifest
        self._scopes = frozenset(manifest.core_permissions)
        self._data_dir = data_dir
        self._on_error = on_error

    def _require(self, scope: str):
        if self._manifest.tier != "system" or scope not in self._scopes:
            raise PermissionError(
                f"модуль «{self._manifest.id}» не имеет права permissions.core = ['{scope}']"
            )

    def _read_json(self, rel: str, default, expected=None):
        try:
            data = json.loads((self._data_dir / rel).read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return default
        except (OSError, ValueError, RecursionError) as exc:
            detail = type(exc).__name__
            if isinstance(exc, json.JSONDecodeError):
                detail += f", строка {exc.lineno}"
            elif isinstance(exc, UnicodeDecodeError):
                number = 1 + exc.object.count(b"\n", 0, exc.start)
                detail += f", строка {number}"
        else:
            if isinstance(data, expected or type(default)):
                return data
            detail = "неожиданный тип JSON"
        report_problem(self._on_error, "core.read", f"{rel}: {detail}")
        return default

    def _read_jsonl(self, rel: str, limit: int = 0) -> list[dict]:
        p = self._data_dir / rel
        rows: list[dict] = []
        try:
            lines = p.read_bytes().splitlines()
        except FileNotFoundError:
            return []
        except OSError as exc:
            report_problem(self._on_error, "core.read", f"{rel}: {type(exc).__name__}")
            return []
        start = max(0, len(lines) - limit) if limit > 0 else 0
        bad = 0
        examples = []
        for i in range(start, len(lines)):
            line = lines[i]
            if not line.strip():
                continue
            try:
                obj = json.loads(line.decode("utf-8-sig" if i == 0 else "utf-8"))
            except (ValueError, RecursionError) as exc:
                reason = type(exc).__name__
            else:
                if isinstance(obj, dict):
                    rows.append(obj)
                    continue
                reason = "ожидался объект JSON"
            bad += 1
            if len(examples) < 3:
                examples.append(f"строка {i + 1}: {reason}")
        if bad:
            report_problem(self._on_error, "core.read", f"{rel}: пропущено записей: {bad}; " + ", ".join(examples))
        return rows

    def read_history(self, limit: int = 0) -> list[dict]:
        self._require("history")
        return self._read_jsonl("state/history.jsonl", limit=limit)

    def read_proposals(self) -> list[dict]:
        self._require("proposals")
        return self._read_json("state/proposals.json", [])

    def read_failures(self, limit: int = 0) -> list[dict]:
        self._require("failures")
        return self._read_jsonl("state/failures.jsonl", limit=limit)

    def read_errors(self, limit: int = 200) -> list[str]:
        self._require("errors")
        p = self._data_dir / "logs" / "errors.log"
        if not p.is_file():
            return []
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        return lines[-limit:] if limit > 0 else lines

    def read_errors_text(self) -> str:
        self._require("errors")
        p = self._data_dir / "logs" / "errors.log"
        if not p.is_file():
            return ""
        try:
            return p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def read_model_usage(self, since_ts: float = 0.0) -> list[dict]:
        self._require("model_usage")
        rows = self._read_jsonl("logs/model.jsonl")
        if since_ts > 0:
            return [r for r in rows if float(r.get("ts") or 0) >= since_ts]
        return rows

    def read_agent_runs(self) -> list[dict]:
        self._require("agent_runs")
        return self._read_json("state/agent_runs.json", [])

    def read_feedback(self) -> str:
        self._require("feedback")
        p = self._data_dir / "personality" / "feedback.md"
        if not p.is_file():
            return ""
        try:
            return p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def read_usage(self) -> dict:
        self._require("usage")
        return self._read_json("state/usage.json", {})

    def read_followups(self) -> list[dict]:
        self._require("followups")
        data = self._read_json("state/followups.json", {}, (dict, list))
        if isinstance(data, dict):
            items = data.get("items", [])
            return items if isinstance(items, list) else []
        return data if isinstance(data, list) else []

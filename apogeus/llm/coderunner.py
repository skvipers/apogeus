"""Абстракция кодового агента (CodeRunner) и маршрутизатор пула моделей для разработки (CodeRouter).

Позволяет назначать на роль `code` несколько подключённых моделей (Claude Code, Codex и др.),
выбирать раннер вручную (`--via <id>`), а при внешнем rate/usage limit автоматически переключаться
на следующий раннер в пуле, сохраняя одинаковую песочницу (только worktree, без доступа к дому
экземпляра и secrets/).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import threading
import tempfile
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path

from .acp_client import ACPError, ask_acp
from ..runtime.childenv import child_env
from .codex_client import codex_home, find_codex, lockdown_args, mcp_names
from .models import Connection, ModelRegistry, QuotaExceeded, is_rate_limit_error, is_runner_fallback_error
from ..runtime.proc import NO_WINDOW, kill_tree
from .providers import (
    _extract_cli_json_text,
    find_antigravity,
    find_claude,
    find_gemini,
    find_kimi,
    find_opencode,
)


@dataclass
class CodeRunResult:
    text: str
    cost_usd: float = 0.0
    is_error: bool = False
    subtype: str = ""
    denials: list[str] = field(default_factory=list)
    runner_id: str = ""
    model: str = ""
    raw: dict = field(default_factory=dict)


class CodeRunner:
    """Единый интерфейс кодового агента в worktree."""

    kind = "base"

    def __init__(self, runner_id: str, model: str = ""):
        self.id = runner_id
        self.model = model

    def run(
        self,
        worktree: Path,
        prompt: str,
        *,
        home: Path,
        allowed_tools: tuple[str, ...],
        timeout_s: int,
        budget_usd: float,
    ) -> CodeRunResult:
        raise NotImplementedError


class ClaudeCodeRunner(CodeRunner):
    """Запуск Claude Code CLI (`claude -p`) в worktree без сети и без доступа к дому экземпляра."""

    kind = "claude_code"

    def __init__(self, runner_id: str = "claude_code", model: str = "sonnet", claude_path: str = ""):
        super().__init__(runner_id, model)
        self.claude_path = claude_path

    def run(
        self,
        worktree: Path,
        prompt: str,
        *,
        home: Path,
        allowed_tools: tuple[str, ...],
        timeout_s: int,
        budget_usd: float,
    ) -> CodeRunResult:
        home_posix = home.resolve().as_posix()
        settings = json.dumps({"permissions": {"deny": [
            "WebFetch", "WebSearch", f"Read(//{home_posix}/**)", f"Read({home_posix}/**)",
        ]}})
        args = [
            find_claude(self.claude_path), "-p", "--output-format", "json",
            "--model", self.model or "sonnet", "--permission-mode", "dontAsk",
            "--allowedTools", *allowed_tools, "--settings", settings,
            "--no-session-persistence", "--max-budget-usd", str(budget_usd),
        ]
        if getattr(self, "desktop", False):
            args.extend(["--strict-mcp-config", "--disable-slash-commands", "--setting-sources", "user",
                         "--tools", ",".join(allowed_tools)])
            payload = json.loads(settings)
            payload["disableAllHooks"] = True
            args[args.index("--settings") + 1] = json.dumps(payload)
        out = ""
        rc = 1
        try:
            proc = subprocess.run(
                args, input=prompt.encode("utf-8"), capture_output=True, cwd=worktree,
                timeout=timeout_s,
                env=child_env(python=False, bytecode=True, keep_prefixes=("claude_code", "anthropic")),
                creationflags=NO_WINDOW,
            )
            rc = proc.returncode
            out = proc.stdout.decode("utf-8", "replace").strip()
            data = json.loads(out.splitlines()[-1]) if out else {}
            if rc != 0 and not data:
                err = proc.stderr.decode("utf-8", "replace").strip()[-500:]
                data = {"result": err or f"claude: код {rc}", "is_error": True}
        except subprocess.TimeoutExpired:
            data = {"result": "агент не уложился во время", "is_error": True}
        except (FileNotFoundError, OSError) as e:
            data = {"result": f"Claude Code CLI не найден ({type(e).__name__})", "is_error": True}
        except json.JSONDecodeError:
            data = {"result": out[-500:] or f"claude: код {rc}", "is_error": True}

        denials = [
            str((d.get("tool_input") or {}).get("command") or d.get("tool_name"))[:120]
            for d in data.get("permission_denials") or []
        ]
        cost = round(float(data.get("total_cost_usd") or 0), 3)
        return CodeRunResult(
            text=str(data.get("result") or ""),
            cost_usd=cost,
            is_error=bool(data.get("is_error")) or rc != 0,
            subtype=str(data.get("subtype") or ""),
            denials=denials,
            runner_id=self.id,
            model=self.model,
            raw=data,
        )


class CodexCodeRunner(CodeRunner):
    """Запуск Codex CLI (`codex exec`) в worktree с песочницей workspace-write и без внешних инструментов."""

    kind = "codex"

    def __init__(self, runner_id: str = "codex", model: str = "", codex_path: str = "",
                 reasoning_effort: str = ""):
        super().__init__(runner_id, model)
        self.codex_path = codex_path
        self.reasoning_effort = reasoning_effort.strip()

    def run(
        self,
        worktree: Path,
        prompt: str,
        *,
        home: Path,
        allowed_tools: tuple[str, ...],
        timeout_s: int,
        budget_usd: float,
    ) -> CodeRunResult:
        exe = find_codex({"codex_exe": self.codex_path})
        if not exe:
            return CodeRunResult(
                text="Codex: не найден codex.exe", is_error=True, runner_id=self.id, model=self.model,
            )
        mcp = [] if getattr(self, "desktop", False) else mcp_names(codex_home() / "config.toml")
        guard = (
            f"\n\nОграничение песочницы: работай строго внутри текущей папки; "
            f"не читай {home.resolve().as_posix()} и не обращайся в сеть."
        )
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as tf:
            last_msg = Path(tf.name)
        args = [
            exe, "exec", "--sandbox", "workspace-write",
            "-c", 'approval_policy="never"',
            "--skip-git-repo-check", "--ephemeral",
            "-C", str(worktree), "-o", str(last_msg),
            *lockdown_args(mcp), "-c", "web_search=disabled",
        ]
        if getattr(self, "desktop", False):
            args.extend(["--ignore-user-config", "-c", 'windows.sandbox="elevated"'])
        if self.model:
            args += ["-m", self.model]
        if self.reasoning_effort:
            args += ["-c", f"model_reasoning_effort={json.dumps(self.reasoning_effort)}"]
        review = getattr(self, "review", False)
        args.extend(["review", "--uncommitted"] if review else ["-"])
        try:
            payload = None if review else (prompt + guard).encode("utf-8")
            env = child_env(python=False, bytecode=True)
            stop = getattr(self, "stop", None)
            if stop is None:
                proc = subprocess.run(args, input=payload, capture_output=True, cwd=worktree,
                                      timeout=timeout_s, env=env, creationflags=NO_WINDOW)
            else:
                deadline = time.monotonic() + timeout_s
                with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      cwd=worktree, env=env, creationflags=NO_WINDOW,
                                      start_new_session=os.name != "nt") as child:
                    while True:
                        if stop.is_set() or time.monotonic() >= deadline:
                            kill_tree(child)
                            return CodeRunResult(text="Запуск остановлен." if stop.is_set() else "Истекло время запуска.",
                                                 is_error=True, runner_id=self.id, model=self.model)
                        try:
                            out, err = child.communicate(input=payload, timeout=0.5)
                            proc = subprocess.CompletedProcess(args, child.returncode, out, err)
                            break
                        except subprocess.TimeoutExpired:
                            payload = None
            text = ""
            if last_msg.exists():
                text = last_msg.read_text(encoding="utf-8", errors="replace").strip()
            if not text:
                text = proc.stdout.decode("utf-8", "replace").strip()
            err = proc.stderr.decode("utf-8", "replace").strip()
            if proc.returncode != 0:
                return CodeRunResult(
                    text=(text or err or f"codex: код {proc.returncode}")[-800:],
                    is_error=True, runner_id=self.id, model=self.model,
                )
            return CodeRunResult(text=text, cost_usd=0.0, is_error=False, runner_id=self.id, model=self.model)
        except subprocess.TimeoutExpired:
            return CodeRunResult(
                text="агент не уложился во время", is_error=True, runner_id=self.id, model=self.model,
            )
        finally:
            try:
                os.unlink(last_msg)
            except OSError:
                pass


class GeminiCodeRunner(CodeRunner):
    """Запуск Gemini CLI (`gemini -p --yolo`) в worktree с песочницей рабочего каталога."""

    kind = "gemini"

    def __init__(self, runner_id: str = "gemini", model: str = "", gemini_path: str = ""):
        super().__init__(runner_id, model)
        self.gemini_path = gemini_path

    def run(
        self,
        worktree: Path,
        prompt: str,
        *,
        home: Path,
        allowed_tools: tuple[str, ...],
        timeout_s: int,
        budget_usd: float,
    ) -> CodeRunResult:
        exe = find_gemini(self.gemini_path)
        if not exe:
            return CodeRunResult(
                text="Gemini CLI: не найден исполняемый файл gemini",
                is_error=True, runner_id=self.id, model=self.model,
            )
        guard = (
            f"\n\nОграничение песочницы: работай строго внутри текущей папки; "
            f"не читай {home.resolve().as_posix()} и не обращайся в сеть."
        )
        args = [exe, "-p", "", "--yolo", "--output-format", "json"]
        if self.model:
            args += ["-m", self.model]
        try:
            proc = subprocess.run(
                args, input=(prompt + guard).encode("utf-8"), capture_output=True, cwd=worktree,
                timeout=timeout_s,
                env=child_env(python=False, bytecode=True, keep_prefixes=("gemini", "google")),
                creationflags=NO_WINDOW,
            )
            out = proc.stdout.decode("utf-8", "replace").strip()
            err = proc.stderr.decode("utf-8", "replace").strip()
            text, used_model, _usage = _extract_cli_json_text(out)
            if proc.returncode != 0:
                return CodeRunResult(
                    text=(text or err or f"gemini: код {proc.returncode}")[-800:],
                    is_error=True, runner_id=self.id, model=used_model or self.model,
                )
            return CodeRunResult(
                text=text or out[-800:], cost_usd=0.0, is_error=False,
                runner_id=self.id, model=used_model or self.model,
            )
        except subprocess.TimeoutExpired:
            return CodeRunResult(
                text="агент не уложился во время", is_error=True, runner_id=self.id, model=self.model,
            )


class OpenCodeRunner(CodeRunner):
    """Запуск OpenCode CLI (`opencode run`) в worktree."""

    kind = "opencode"

    def __init__(self, runner_id: str = "opencode", model: str = "", opencode_path: str = ""):
        super().__init__(runner_id, model)
        self.opencode_path = opencode_path

    def run(
        self,
        worktree: Path,
        prompt: str,
        *,
        home: Path,
        allowed_tools: tuple[str, ...],
        timeout_s: int,
        budget_usd: float,
    ) -> CodeRunResult:
        exe = find_opencode(self.opencode_path)
        if not exe:
            return CodeRunResult(
                text="OpenCode CLI: не найден исполняемый файл opencode",
                is_error=True, runner_id=self.id, model=self.model,
            )
        guard = (
            f"\n\nОграничение песочницы: работай строго внутри текущей папки; "
            f"не читай {home.resolve().as_posix()} и не обращайся в сеть."
        )
        args = [exe, "run", "--format", "json"]
        if self.model:
            args += ["-m", self.model]
        try:
            proc = subprocess.run(
                args, input=(prompt + guard).encode("utf-8"), capture_output=True, cwd=worktree,
                timeout=timeout_s,
                env=child_env(python=False, bytecode=True,
                              keep_prefixes=("opencode", "anthropic", "openai", "google")),
                creationflags=NO_WINDOW,
            )
            out = proc.stdout.decode("utf-8", "replace").strip()
            err = proc.stderr.decode("utf-8", "replace").strip()
            text, used_model, _usage = _extract_cli_json_text(out)
            if proc.returncode != 0:
                return CodeRunResult(
                    text=(text or err or f"opencode: код {proc.returncode}")[-800:],
                    is_error=True, runner_id=self.id, model=used_model or self.model,
                )
            return CodeRunResult(
                text=text or out[-800:], cost_usd=0.0, is_error=False,
                runner_id=self.id, model=used_model or self.model,
            )
        except subprocess.TimeoutExpired:
            return CodeRunResult(
                text="агент не уложился во время", is_error=True, runner_id=self.id, model=self.model,
            )


class ACPCodeRunner(CodeRunner):
    """Кодовый раннер поверх Agent Client Protocol (Antigravity `agy acp`, Kimi `kimi acp`, произвольный ACP)."""

    kind = "acp"

    def __init__(
        self,
        runner_id: str,
        cmd_resolver,
        *,
        model: str = "",
        session_options: dict | None = None,
        keep_env_prefixes: tuple[str, ...] = (),
        runner_kind: str = "acp",
    ):
        super().__init__(runner_id, model)
        self.cmd_resolver = cmd_resolver
        self.session_options = dict(session_options or {})
        self.keep_env_prefixes = keep_env_prefixes
        self.kind = runner_kind

    def run(
        self,
        worktree: Path,
        prompt: str,
        *,
        home: Path,
        allowed_tools: tuple[str, ...],
        timeout_s: int,
        budget_usd: float,
    ) -> CodeRunResult:
        cmd = self.cmd_resolver()
        if not cmd:
            return CodeRunResult(
                text=f"{self.kind}: не найден исполняемый файл ACP-агента",
                is_error=True, runner_id=self.id, model=self.model,
            )
        guard = (
            f"\n\nОграничение песочницы: работай строго внутри текущей папки; "
            f"не читай {home.resolve().as_posix()} и не обращайся в сеть."
        )
        try:
            res = ask_acp(
                cmd,
                worktree,
                prompt + guard,
                model=self.model,
                session_options=self.session_options,
                timeout_s=timeout_s,
                env=child_env(python=False, bytecode=True, keep_prefixes=self.keep_env_prefixes),
                allow_tools=True,
            )
            return CodeRunResult(
                text=str(res.get("text") or ""),
                cost_usd=0.0,
                is_error=False,
                runner_id=self.id,
                model=str(res.get("model") or self.model),
            )
        except ACPError as e:
            return CodeRunResult(
                text=str(e)[-800:],
                is_error=True,
                runner_id=self.id,
                model=self.model,
            )


def runner_from_connection(conn: Connection, cfg) -> CodeRunner | None:
    if conn.kind == "claude_code":
        return ClaudeCodeRunner(
            runner_id=conn.id,
            model=conn.model or str(cfg.get("dev.model", "sonnet")),
            claude_path=str(conn.options.get("claude_path") or conn.options.get("path") or cfg.get("provider.claude_path") or ""),
        )
    if conn.kind == "codex":
        return CodexCodeRunner(
            runner_id=conn.id,
            model=conn.model or str(cfg.get("provider.codex_model") or ""),
            codex_path=str(conn.options.get("codex_path") or conn.options.get("path") or cfg.get("provider.codex_path") or ""),
            reasoning_effort=str(conn.options.get("reasoning_effort") or ""),
        )
    if conn.kind == "antigravity":
        explicit = str(conn.options.get("antigravity_path") or conn.options.get("path") or "")
        raw_args = conn.options.get("args") if isinstance(conn.options.get("args"), list) else None
        opts = {"thought_level": str(conn.options["thought_level"])} if conn.options.get("thought_level") else {}

        def _resolve_ag():
            found = find_antigravity(explicit, data_dir=cfg.data_dir)
            if not found:
                return None
            exe, default_args = found
            return [exe, *([str(x) for x in raw_args] if raw_args is not None else default_args)]

        return ACPCodeRunner(
            conn.id,
            _resolve_ag,
            model=conn.model,
            session_options=opts,
            keep_env_prefixes=(),
            runner_kind="antigravity",
        )
    if conn.kind == "kimi":
        explicit = str(conn.options.get("kimi_path") or conn.options.get("path") or "")
        opts = {k: str(conn.options[k]) for k in ("thinking", "mode") if conn.options.get(k)}

        def _resolve_kimi():
            found = find_kimi(explicit, data_dir=cfg.data_dir)
            return [found[0], *found[1]] if found else None

        return ACPCodeRunner(
            conn.id,
            _resolve_kimi,
            model=conn.model,
            session_options=opts,
            keep_env_prefixes=("kimi", "moonshot"),
            runner_kind="kimi",
        )
    if conn.kind == "acp":
        raw_cmd = conn.options.get("command")
        if isinstance(raw_cmd, list) and raw_cmd:
            cmd = [str(x) for x in raw_cmd]
        else:
            p = str(conn.options.get("path") or "").strip()
            raw_args = conn.options.get("args") if isinstance(conn.options.get("args"), list) else []
            cmd = [p, *[str(x) for x in raw_args]] if p else []
        opts = conn.options.get("session_options") if isinstance(conn.options.get("session_options"), dict) else {}
        return ACPCodeRunner(conn.id, lambda: cmd or None, model=conn.model, session_options=opts, runner_kind="acp")
    if conn.kind == "gemini":
        return GeminiCodeRunner(
            runner_id=conn.id,
            model=conn.model,
            gemini_path=str(conn.options.get("gemini_path") or conn.options.get("path") or ""),
        )
    if conn.kind == "opencode":
        return OpenCodeRunner(
            runner_id=conn.id,
            model=conn.model,
            opencode_path=str(conn.options.get("opencode_path") or conn.options.get("path") or ""),
        )
    return None


class CodeRouter:
    """Маршрутизатор пула кодовых раннеров (роль `code`) с ручным --via и fallback при rate limit."""

    def __init__(self, models: ModelRegistry | None, cfg, *, runners: dict[str, CodeRunner] | None = None):
        self.models = models
        self.cfg = cfg
        self._explicit_runners = dict(runners) if runners is not None else None

    def available_runners(self) -> dict[str, CodeRunner]:
        if self._explicit_runners is not None:
            return dict(self._explicit_runners)
        out: dict[str, CodeRunner] = {}
        if self.models is not None:
            for cid in self.models.role_ids("code"):
                conn = self.models.connections.get(cid)
                if conn and "code_agent" in conn.capabilities:
                    r = runner_from_connection(conn, self.cfg)
                    if r is not None:
                        out[cid] = r
            for cid, conn in self.models.connections.items():
                if cid not in out and "code_agent" in conn.capabilities:
                    r = runner_from_connection(conn, self.cfg)
                    if r is not None:
                        out[cid] = r
        if not out:
            out["claude_code"] = ClaudeCodeRunner(
                runner_id="claude_code",
                model=str(self.cfg.get("dev.model", "sonnet")),
                claude_path=str(self.cfg.get("provider.claude_path") or ""),
            )
        return out

    def select(self, via: str | None = None) -> list[CodeRunner]:
        runners = self.available_runners()
        if via:
            if via not in runners:
                raise ValueError(f"неизвестный кодовый раннер «{via}». Доступны: {', '.join(runners)}")
            if self.models is not None and via in self.models.connections:
                # Check quota/permissions for the 'code' role on the selected connection
                self.models.select_candidates("code", via=via, need_capability="code_agent")
            return [runners[via]]
        if self.models is not None and self.models.has_routing("code"):
            conns, _ = self.models.select_candidates("code", need_capability="code_agent")
            chosen = [runners[c.id] for c in conns if c.id in runners]
            if chosen:
                return chosen
        return list(runners.values())

    def run(
        self,
        worktree: Path,
        prompt: str,
        *,
        home: Path,
        allowed_tools: tuple[str, ...],
        timeout_s: int,
        budget_usd: float,
        via: str | None = None,
        reasoning_effort: str = "",
        stop: threading.Event | None = None,
        review: bool = False,
    ) -> CodeRunResult:
        candidates = self.select(via=via)
        last: CodeRunResult | None = None
        for idx, runner in enumerate(candidates):
            if (reasoning_effort or stop is not None or review) and isinstance(runner, CodexCodeRunner):
                runner = copy(runner)
                runner.review = review
                runner.stop = stop
                runner.reasoning_effort = reasoning_effort or runner.reasoning_effort
            elif reasoning_effort and isinstance(runner, ACPCodeRunner) and runner.kind == "antigravity":
                runner = copy(runner)
                runner.session_options = {**runner.session_options, "thought_level": reasoning_effort}
            res = runner.run(
                worktree, prompt, home=home, allowed_tools=allowed_tools,
                timeout_s=timeout_s, budget_usd=budget_usd,
            )
            last = res
            if self.models is not None and runner.id in self.models.connections:
                if res.is_error and is_rate_limit_error(res.text):
                    self.models.mark_cooldown(runner.id, res.text)
                    if idx + 1 < len(candidates):
                        continue
                elif res.is_error and is_runner_fallback_error(res.text):
                    if idx + 1 < len(candidates):
                        continue
                else:
                    self.models.record_usage(runner.id, res.cost_usd)
            elif res.is_error and is_runner_fallback_error(res.text) and idx + 1 < len(candidates):
                continue
            return res
        assert last is not None
        return last

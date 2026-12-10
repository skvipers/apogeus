"""Провайдеры модели (ARCHITECTURE §9, §13.1).

- ClaudeCodeProvider — Claude Code CLI в headless-режиме под входом владельца экземпляра.
  Без инструментов: в диалоге модель только думает и отвечает, действия делает код.
- OllamaProvider — локальная модель для рутины и private-данных.
- EchoProvider — для тестов и dev без расходов.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .acp_client import ACPError, ask_acp
from ..runtime.childenv import child_env
from .codex_client import CodexError, ask_codex, codex_home, find_codex, mcp_names
from ..gateway import GatewayError
from .provider_installer import resolve_managed_command


class ProviderError(Exception):
    pass


class ProviderExcluded(ProviderError):
    """All available providers are excluded by this operation."""


@dataclass
class Completion:
    text: str
    provider: str
    duration_ms: int = 0
    cost_usd: float | None = None
    cost_source: str | None = None
    model: str | None = None
    usage: dict | None = None
    connection_id: str = ""


class Provider:
    name = "base"
    web = None

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        """images — [(mime, bytes)]: картинки владельца к этому запросу (провайдер без зрения их игнорирует)."""
        raise NotImplementedError


def stdin_with_images(prompt: str, images: list) -> bytes:
    """Вход claude -p --input-format stream-json: одно сообщение пользователя, картинки base64 + текст."""
    content = [{"type": "image", "source": {"type": "base64", "media_type": mime,
                                            "data": base64.b64encode(data).decode("ascii")}}
               for mime, data in images]
    content.append({"type": "text", "text": prompt})
    line = {"type": "user", "message": {"role": "user", "content": content}}
    return (json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8")


def parse_result(out: str) -> dict:
    """Итоговый объект из вывода claude: один json или поток (событие на строку) — берём последнее type=result."""
    data: dict = {}
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue  # Intentional: skip non-JSON stream lines; missing result raises ProviderError below
        if isinstance(obj, dict) and (obj.get("type") == "result" or "result" in obj):
            data = obj
    return data


class EchoProvider(Provider):
    """Детерминированный ответ: последняя строка запроса. Для тестов."""
    name = "echo"

    def __init__(self, reply: str | None = None):
        self.reply = reply
        self.calls: list[tuple[str, str]] = []
        self.last_images: list = []

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        self.last_images = list(images or [])
        self.calls.append((system, prompt))
        text = self.reply if self.reply is not None else "echo: " + prompt.strip().splitlines()[-1]
        return Completion(text=text, provider=self.name, cost_usd=0.0, cost_source="local")


def find_claude(explicit: str = "") -> str:
    if explicit:
        return explicit
    found = shutil.which("claude")
    if found:
        return found
    # Claude Code bundled inside VSCode extension: path changes with version — pick the newest
    ext = Path.home() / ".vscode" / "extensions"
    candidates = sorted(ext.glob("anthropic.claude-code-*/resources/native-binary/claude*.exe"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    if candidates:
        return str(candidates[0])
    raise ProviderError("claude не найден: укажите provider.claude_path в config/apogeus.toml")


class ClaudeCodeProvider(Provider):
    name = "claude_code"

    def __init__(self, model: str = "sonnet", claude_path: str = "", timeout_s: int = 180,
                 workdir: Path | None = None):
        self.model = model
        self.claude_path = claude_path
        self.timeout_s = timeout_s
        # Empty working directory so CLI does not pick up another project's CLAUDE.md or settings
        self.workdir = workdir

    def web(self, query: str) -> tuple[str, float | None]:
        from ..runtime.selfview import claude_web

        workdir = self.workdir or Path(tempfile.gettempdir()) / "apogeus-claude"
        return claude_web(find_claude(self.claude_path), self.model, workdir.parent / "claude-web", query)

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        exe = find_claude(self.claude_path)
        workdir = self.workdir or Path(tempfile.gettempdir()) / "apogeus-claude"
        workdir.mkdir(parents=True, exist_ok=True)
        # Pass system prompt via file: Windows command lines are capped at ~32K characters
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False,
                                         dir=workdir) as f:
            f.write(system)
            sys_file = f.name
        args = [exe, "-p", "--system-prompt-file", sys_file, "--tools", "",
                "--no-session-persistence", "--output-format", "json", "--model", self.model]
        stdin = prompt.encode("utf-8")
        if images:  # Pass images as message blocks; tools remain disabled
            # input-format stream-json requires output-format stream-json (which requires --verbose)
            args[args.index("json")] = "stream-json"
            args += ["--verbose", "--input-format", "stream-json"]
            stdin = stdin_with_images(prompt, images)
        t0 = time.monotonic()
        try:
            proc = subprocess.run(args, input=stdin, capture_output=True,
                                  cwd=workdir, timeout=self.timeout_s,
                                  env=child_env(python=False, bytecode=True,
                                                keep_prefixes=("claude_code", "anthropic")),
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise ProviderError(f"claude не ответил за {self.timeout_s} с") from None
        finally:
            try:
                os.unlink(sys_file)
            except OSError:
                pass  # Intentional: temp prompt file already removed or locked — run result does not depend on it
        out = proc.stdout.decode("utf-8", "replace").strip()
        data = parse_result(out)
        if proc.returncode != 0 or data.get("is_error") or "result" not in data:
            err = proc.stderr.decode("utf-8", "replace").strip()[-500:]
            detail = data.get("result") or err or out[-500:]
            raise ProviderError(f"claude: код {proc.returncode}: {detail}")
        cost = data.get("total_cost_usd")
        models = list(data.get("modelUsage") or {})
        return Completion(text=data["result"], provider=self.name,
                          duration_ms=int((time.monotonic() - t0) * 1000),
                          cost_usd=float(cost) if cost is not None else None,
                          cost_source="estimated" if cost is not None else None,
                          model=models[0] if len(models) == 1 else None,
                          usage=data.get("usage"))


class CodexProvider(Provider):
    name = "codex"

    def __init__(self, model: str, executable: str, timeout_s: int, workdir: Path,
                 reasoning_effort: str = ""):
        self.model = model
        self.executable = executable
        self.timeout_s = timeout_s
        self.workdir = workdir
        self.reasoning_effort = reasoning_effort.strip()

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        return self._complete(system, prompt, images or (), search=False, timeout=self.timeout_s)

    def complete_stream(self, system, prompt, *, on_delta, images=None) -> Completion:
        return self._complete(system, prompt, images or (), search=False, timeout=self.timeout_s, on_delta=on_delta)

    def web(self, query: str) -> tuple[str, float | None]:
        from ..runtime.selfview import WEB_SYSTEM, WEB_TIMEOUT_S

        answer = self._complete(WEB_SYSTEM, query, (), search=True, timeout=WEB_TIMEOUT_S)
        return answer.text, answer.cost_usd

    def _complete(self, system, prompt, images, *, search, timeout, on_delta=None) -> Completion:
        t0 = time.monotonic()
        try:
            exe = find_codex({"codex_exe": self.executable})
            if exe is None:
                raise ProviderError("Codex: не найден codex.exe")
            self.workdir.mkdir(parents=True, exist_ok=True)
            extra = ["-c", "web_search=" + ("live" if search else "disabled")]
            if self.model:
                extra += ["-c", "model=" + json.dumps(self.model)]
            if self.reasoning_effort:
                extra += ["-c", "model_reasoning_effort=" + json.dumps(self.reasoning_effort)]
            urls = [f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
                    for mime, data in images]
            result = ask_codex(exe, self.workdir, prompt, None,
                               mcp_names(codex_home() / "config.toml"),
                               timeout, child_env(python=False),
                               system=system, images=urls, extra_args=extra, **({"on_delta": on_delta} if on_delta else {}))
        except (CodexError, KeyError, OSError) as e:
            raise ProviderError(f"Codex: {e}") from e
        text = result["text"].strip()
        if not text:
            raise ProviderError("Codex: пустой ответ")
        return Completion(text=text, provider=self.name,
                          duration_ms=int((time.monotonic() - t0) * 1000),
                          model=result.get("model"), usage=result.get("usage"))


class OpenAIProvider(Provider):
    name = "openai"

    def __init__(self, gateway, model: str, timeout_s: int):
        self.gateway = gateway
        self.model = model
        self.timeout_s = timeout_s

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        content = [{"type": "input_text", "text": prompt}]
        for mime, data in images or ():
            encoded = base64.b64encode(data).decode("ascii")
            content.append({"type": "input_image", "image_url": f"data:{mime};base64,{encoded}"})
        return self._respond(system, content)

    def web(self, query: str) -> tuple[str, float | None]:
        from ..runtime.selfview import WEB_SYSTEM, WEB_TIMEOUT_S

        answer = self._respond(WEB_SYSTEM, [{"type": "input_text", "text": query}],
                               timeout=WEB_TIMEOUT_S, tools=[{"type": "web_search"}],
                               max_tool_calls=1, max_output_tokens=2048)
        return answer.text, answer.cost_usd

    def _respond(self, system: str, content: list, *, timeout=None, **options) -> Completion:
        if not self.gateway.has_secret("OPENAI_API_KEY"):
            raise ProviderError("OpenAI: нет секрета OPENAI_API_KEY")
        t0 = time.monotonic()
        try:
            status, body = self.gateway.request(
                "provider.openai", "POST", "https://api.openai.com/v1/responses",
                headers={"Authorization": "Bearer {secret:OPENAI_API_KEY}"},
                timeout=self.timeout_s if timeout is None else timeout,
                json_body={"model": self.model, "instructions": system, "store": False,
                           "input": [{"role": "user", "content": content}], **options})
        except GatewayError as e:
            raise ProviderError(f"OpenAI: {e}") from e
        if status != 200:
            raise ProviderError(f"OpenAI: HTTP {status}")
        try:
            response = json.loads(body)
            if response.get("status") != "completed":
                raise ProviderError("OpenAI: выполнение запроса не завершилось")
            parts = [part for item in response["output"] if item["type"] == "message"
                     for part in item["content"]]
            answer = "\n".join(part["text"] if part["type"] == "output_text" else part["refusal"]
                               for part in parts if part["type"] in ("output_text", "refusal")).strip()
            if options.get("tools") and answer:
                urls = dict.fromkeys(annotation["url"] for part in parts
                                     for annotation in part.get("annotations", ())
                                     if annotation["type"] == "url_citation")
                if urls:
                    answer += "\n\n" + "\n".join(urls)
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise ProviderError("OpenAI: неверный формат ответа") from e
        if not answer:
            raise ProviderError("OpenAI: пустой ответ")
        return Completion(text=answer, provider=self.name,
                          duration_ms=int((time.monotonic() - t0) * 1000),
                          model=response.get("model"), usage=response.get("usage"))


class OllamaProvider(Provider):
    name = "ollama"

    def __init__(self, gateway, url: str = "http://localhost:11434", model: str = "qwen3:8b",
                 timeout_s: int = 300):
        self.gateway = gateway
        self.url = url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        t0 = time.monotonic()  # Local model has no vision support: do not pass images
        status, body = self.gateway.request(
            "provider.ollama", "POST", self.url + "/api/chat", timeout=self.timeout_s,
            json_body={"model": self.model, "stream": False, "think": False,
                       "messages": [{"role": "system", "content": system},
                                    {"role": "user", "content": prompt}]})
        if status != 200:
            raise ProviderError(f"ollama: HTTP {status}")
        text = json.loads(body)["message"]["content"]
        return Completion(text=text.strip(), provider=self.name,
                          duration_ms=int((time.monotonic() - t0) * 1000),
                          cost_usd=0.0, cost_source="local", model=self.model)


def _find_cli(name: str, explicit: str = "", extra_paths: tuple[Path, ...] = ()) -> str | None:
    if explicit:
        return explicit if Path(explicit).exists() or shutil.which(explicit) else None
    found = shutil.which(name)
    if found:
        return found
    for cand in extra_paths:
        if cand.is_file():
            return str(cand)
    return None


def find_gemini(explicit: str = "", *, data_dir: Path | None = None) -> str | None:
    if not explicit:
        managed = resolve_managed_command(data_dir, "gemini")
        if managed:
            return managed[0]
    appdata = Path(os.environ.get("APPDATA", ""))
    extras = (
        appdata / "npm" / "gemini.cmd",
        appdata / "npm" / "gemini.exe",
        Path.home() / ".local" / "bin" / "gemini",
    )
    return _find_cli("gemini", explicit, extras)


def find_opencode(explicit: str = "", *, data_dir: Path | None = None) -> str | None:
    if not explicit:
        managed = resolve_managed_command(data_dir, "opencode")
        if managed:
            return managed[0]
    extras = (
        Path.home() / ".opencode" / "bin" / "opencode.exe",
        Path.home() / ".opencode" / "bin" / "opencode",
        Path.home() / ".local" / "bin" / "opencode.exe",
        Path.home() / ".local" / "bin" / "opencode",
    )
    return _find_cli("opencode", explicit, extras)


def find_antigravity(explicit: str = "", *, data_dir: Path | None = None) -> tuple[str, list[str]] | None:
    """Найти управляемый ACP-сервер Antigravity (<data>/providers/antigravity) или официальный `agy`.

    Возвращает (executable, default_args) или None.
    """
    if explicit:
        found = _find_cli(explicit, explicit)
        if not found:
            return None
        low = Path(found).name.lower()
        return (found, [] if "acp" in low else ["acp"])
    managed = resolve_managed_command(data_dir, "antigravity")
    if managed:
        return managed[0], managed[1:]
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    appdata = Path(os.environ.get("APPDATA", ""))
    for name, args, extras in (
        (
            "agy",
            ["acp"],
            (
                local / "agy" / "bin" / "agy.exe",
                Path.home() / ".gemini" / "antigravity-cli" / "agy.exe",
                Path.home() / ".gemini" / "antigravity-cli" / "bin" / "agy.exe",
                Path.home() / ".local" / "bin" / "agy.exe",
                Path.home() / ".local" / "bin" / "agy",
                local / "Programs" / "antigravity" / "agy.exe",
                appdata / "npm" / "agy.cmd",
            ),
        ),
        (
            "antigravity-acp",
            [],
            (
                Path.home() / ".local" / "bin" / "antigravity-acp.exe",
                Path.home() / ".local" / "bin" / "antigravity-acp",
                appdata / "npm" / "antigravity-acp.cmd",
            ),
        ),
    ):
        found = _find_cli(name, "", extras)
        if found:
            return found, args
    return None


def find_kimi(explicit: str = "", *, data_dir: Path | None = None) -> tuple[str, list[str]] | None:
    """Найти управляемый Kimi Code ACP (<data>/providers/kimi) или официальный CLI `kimi acp`."""
    if explicit:
        found = _find_cli(explicit, explicit)
        if not found:
            return None
        return found, ["acp"]
    managed = resolve_managed_command(data_dir, "kimi")
    if managed:
        return managed[0], managed[1:]
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    appdata = Path(os.environ.get("APPDATA", ""))
    extras = (
        Path.home() / ".kimi-code" / "bin" / "kimi.exe",
        Path.home() / ".kimi-code" / "bin" / "kimi",
        Path.home() / ".local" / "bin" / "kimi.exe",
        Path.home() / ".local" / "bin" / "kimi",
        local / "Programs" / "kimi" / "kimi.exe",
        local / "Programs" / "kimi-code" / "kimi.exe",
        appdata / "npm" / "kimi.cmd",
        appdata / "npm" / "kimi.exe",
    )
    found = _find_cli("kimi", "", extras)
    return (found, ["acp"]) if found else None


class ACPProvider(Provider):
    """Универсальный провайдер для любого ACP-совместимого агента (JSON-RPC 2.0 over stdio)."""
    name = "acp"

    def __init__(
        self,
        command: list[str],
        *,
        model: str = "",
        session_options: dict | None = None,
        timeout_s: int = 180,
        workdir: Path | None = None,
        keep_env_prefixes: tuple[str, ...] = (),
        provider_name: str = "acp",
    ):
        self.command = list(command)
        self.model = model
        self.session_options = dict(session_options or {})
        self.timeout_s = timeout_s
        self.workdir = workdir
        self.keep_env_prefixes = keep_env_prefixes
        self.name = provider_name

    def _resolve_command(self) -> list[str]:
        if not self.command:
            raise ProviderError(f"{self.name}: не задана команда запуска ACP-сервера (command или path)")
        return list(self.command)

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        return self._run(system, prompt, images=images)

    def complete_stream(self, system: str, prompt: str, *, on_delta, images=None) -> Completion:
        return self._run(system, prompt, images=images, on_delta=on_delta)

    def _diagnose_empty_reply(self, session_id: str) -> str:
        return ""

    def _run(self, system: str, prompt: str, *, images=None, on_delta=None) -> Completion:
        cmd = self._resolve_command()
        workdir = self.workdir or Path(tempfile.gettempdir()) / f"apogeus-{self.name}"
        t0 = time.monotonic()
        try:
            res = ask_acp(
                cmd,
                workdir,
                prompt,
                system=system,
                model=self.model,
                session_options=self.session_options,
                images=images,
                timeout_s=self.timeout_s,
                env=child_env(python=False, bytecode=True, keep_prefixes=self.keep_env_prefixes),
                allow_tools=False,
                on_delta=on_delta,
            )
        except ACPError as e:
            raise ProviderError(f"{self.name}: {e}") from e
        text = str(res.get("text") or "").strip()
        if not text:
            detail = self._diagnose_empty_reply(str(res.get("session_id") or ""))
            raise ProviderError(f"{self.name}: {detail or 'пустой ответ'}")
        return Completion(
            text=text,
            provider=self.name,
            duration_ms=int((time.monotonic() - t0) * 1000),
            model=res.get("model") or self.model or None,
        )


class AntigravityProvider(ACPProvider):
    """Коннектор Google Antigravity (`agy_acp_server` / `agy acp`) для Gemini 4 / Antigravity моделей."""
    name = "antigravity"

    def __init__(
        self,
        model: str = "",
        executable: str = "",
        *,
        thought_level: str = "",
        args: list[str] | None = None,
        timeout_s: int = 180,
        workdir: Path | None = None,
        data_dir: Path | None = None,
    ):
        self.executable = executable
        self.explicit_args = list(args) if args is not None else None
        self.data_dir = data_dir
        opts = {"thought_level": thought_level.strip()} if thought_level.strip() else {}
        super().__init__(
            [],
            model=model,
            session_options=opts,
            timeout_s=timeout_s,
            workdir=workdir,
            keep_env_prefixes=(),
            provider_name="antigravity",
        )

    def _resolve_command(self) -> list[str]:
        found = find_antigravity(self.executable, data_dir=self.data_dir)
        if not found:
            raise ProviderError(
                "Antigravity ACP не установлен: нажмите «Установить» в каталоге моделей (или /models install antigravity)"
            )
        exe, default_args = found
        return [exe, *(self.explicit_args if self.explicit_args is not None else default_args)]


class KimiProvider(ACPProvider):
    """Коннектор Kimi Code: `kimi acp` (CLI/подписка) или прямой Moonshot/Kimi API через Gateway."""
    name = "kimi"

    def __init__(
        self,
        gateway,
        model: str = "",
        executable: str = "",
        *,
        url: str = "",
        thinking: str = "",
        mode: str = "",
        timeout_s: int = 180,
        workdir: Path | None = None,
        data_dir: Path | None = None,
    ):
        self.gateway = gateway
        self.executable = executable
        self.data_dir = data_dir
        self.url = url.strip()
        opts = {}
        if thinking.strip():
            opts["thinking"] = thinking.strip()
        if mode.strip():
            opts["mode"] = mode.strip()
        super().__init__(
            [],
            model=model,
            session_options=opts,
            timeout_s=timeout_s,
            workdir=workdir,
            keep_env_prefixes=("kimi", "moonshot"),
            provider_name="kimi",
        )

    def _api_secret_name(self) -> str | None:
        if self.gateway is None:
            return None
        for key in ("KIMI_API_KEY", "MOONSHOT_API_KEY"):
            if self.gateway.has_secret(key):
                return key
        return None

    def _complete_api(self, system: str, prompt: str) -> Completion:
        secret = self._api_secret_name()
        if not secret:
            raise ProviderError(
                "Kimi Code не установлен: нажмите «Установить» в каталоге моделей (/models install kimi) "
                "или добавьте KIMI_API_KEY в secrets/"
            )
        endpoint = (self.url or "https://api.moonshot.ai/v1").rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint += "/chat/completions"
        model = self.model or "kimi-k2.5"
        t0 = time.monotonic()
        try:
            status, body = self.gateway.request(
                "provider.kimi",
                "POST",
                endpoint,
                headers={"Authorization": f"Bearer {{secret:{secret}}}"},
                timeout=self.timeout_s,
                json_body={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                },
            )
        except GatewayError as e:
            raise ProviderError(f"Kimi API: {e}") from e
        if status != 200:
            raise ProviderError(f"Kimi API: HTTP {status}")
        try:
            data = json.loads(body)
            answer = str(data["choices"][0]["message"]["content"] or "").strip()
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise ProviderError("Kimi API: неверный формат ответа") from e
        if not answer:
            raise ProviderError("Kimi API: пустой ответ")
        return Completion(
            text=answer,
            provider=self.name,
            duration_ms=int((time.monotonic() - t0) * 1000),
            model=data.get("model") or model,
            usage=data.get("usage"),
        )

    def _diagnose_empty_reply(self, session_id: str) -> str:
        """Если kimi acp вернул пустой ответ (например, HTTP 429 quota_exhausted), извлечь ошибку из лога сессии."""
        if not session_id:
            return ""
        sessions_root = Path.home() / ".kimi-code" / "sessions"
        if not sessions_root.is_dir():
            return ""
        for log_file in sessions_root.glob(f"*/{session_id}/logs/kimi-code.log"):
            try:
                lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                if "llm request failed" in line or "errorMessage=" in line or "errorName=" in line:
                    idx = line.find("errorMessage=")
                    if idx != -1:
                        msg = line[idx + len("errorMessage="):].strip()
                        if msg.startswith('"'):
                            end = msg.find('"', 1)
                            if end != -1:
                                msg = msg[1:end]
                        status_idx = line.find("statusCode=")
                        code = f" (HTTP {line[status_idx + 11:].split()[0]})" if status_idx != -1 else ""
                        return f"{msg}{code}"[:320]
                    return line[-260:]
        return ""

    def _run(self, system: str, prompt: str, *, images=None, on_delta=None) -> Completion:
        found = find_kimi(self.executable, data_dir=self.data_dir)
        if found is not None and not self.url:
            exe, default_args = found
            self.command = [exe, *default_args]
            return super()._run(system, prompt, images=images, on_delta=on_delta)
        return self._complete_api(system, prompt)


def _extract_cli_json_text(raw: str) -> tuple[str, str | None, dict | None]:
    """Извлечь текст ответа из JSON/NDJSON вывода CLI-агентов (Gemini CLI / OpenCode)."""
    text = raw.strip()
    if not text:
        return "", None, None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            ans = obj.get("response") or obj.get("result") or obj.get("text") or obj.get("content") or ""
            if isinstance(ans, str) and ans.strip():
                return ans.strip(), obj.get("model"), obj.get("stats") or obj.get("usage")
    except json.JSONDecodeError:
        pass
    parts: list[str] = []
    model_used: str | None = None
    usage: dict | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("model") and isinstance(obj["model"], str):
            model_used = obj["model"]
        if isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
        for key in ("response", "result", "text"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
                break
        else:
            part = obj.get("part")
            if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip():
                parts.append(part["text"].strip())
    if parts:
        return "\n".join(parts).strip(), model_used, usage
    return text, model_used, usage


class GeminiCLIProvider(Provider):
    """Gemini CLI (`gemini -p`) в headless-режиме с изолированным рабочим каталогом."""
    name = "gemini"

    def __init__(self, model: str = "", executable: str = "", timeout_s: int = 180,
                 workdir: Path | None = None):
        self.model = model
        self.executable = executable
        self.timeout_s = timeout_s
        self.workdir = workdir

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        exe = find_gemini(self.executable)
        if not exe:
            raise ProviderError("Gemini CLI не найден: установите @google/gemini-cli или укажите path")
        workdir = self.workdir or Path(tempfile.gettempdir()) / "apogeus-gemini"
        workdir.mkdir(parents=True, exist_ok=True)
        args = [exe, "-p", "", "--output-format", "json"]
        if self.model:
            args += ["-m", self.model]
        full_prompt = f"{system.strip()}\n\n---\n\n{prompt}" if system.strip() else prompt
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                args, input=full_prompt.encode("utf-8"), capture_output=True,
                cwd=workdir, timeout=self.timeout_s,
                env=child_env(python=False, bytecode=True, keep_prefixes=("gemini", "google")),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise ProviderError(f"gemini не ответил за {self.timeout_s} с") from None
        except OSError as e:
            raise ProviderError(f"gemini: {e}") from e
        out = proc.stdout.decode("utf-8", "replace").strip()
        err = proc.stderr.decode("utf-8", "replace").strip()
        if proc.returncode != 0:
            raise ProviderError(f"gemini: код {proc.returncode}: {(err or out)[-500:]}")
        answer, used_model, usage = _extract_cli_json_text(out)
        if not answer:
            raise ProviderError("gemini: пустой ответ")
        return Completion(
            text=answer, provider=self.name,
            duration_ms=int((time.monotonic() - t0) * 1000),
            model=used_model or self.model or None, usage=usage,
        )


class OpenCodeCLIProvider(Provider):
    """OpenCode CLI (`opencode run`) в headless-режиме с изолированным рабочим каталогом."""
    name = "opencode"

    def __init__(self, model: str = "", executable: str = "", timeout_s: int = 180,
                 workdir: Path | None = None):
        self.model = model
        self.executable = executable
        self.timeout_s = timeout_s
        self.workdir = workdir

    def complete(self, system: str, prompt: str, images: list | None = None) -> Completion:
        exe = find_opencode(self.executable)
        if not exe:
            raise ProviderError("OpenCode CLI не найден: установите opencode или укажите path")
        workdir = self.workdir or Path(tempfile.gettempdir()) / "apogeus-opencode"
        workdir.mkdir(parents=True, exist_ok=True)
        args = [exe, "run", "--format", "json"]
        if self.model:
            args += ["-m", self.model]
        full_prompt = f"{system.strip()}\n\n---\n\n{prompt}" if system.strip() else prompt
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                args, input=full_prompt.encode("utf-8"), capture_output=True,
                cwd=workdir, timeout=self.timeout_s,
                env=child_env(python=False, bytecode=True,
                              keep_prefixes=("opencode", "anthropic", "openai", "google")),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            raise ProviderError(f"opencode не ответил за {self.timeout_s} с") from None
        except OSError as e:
            raise ProviderError(f"opencode: {e}") from e
        out = proc.stdout.decode("utf-8", "replace").strip()
        err = proc.stderr.decode("utf-8", "replace").strip()
        if proc.returncode != 0:
            raise ProviderError(f"opencode: код {proc.returncode}: {(err or out)[-500:]}")
        answer, used_model, usage = _extract_cli_json_text(out)
        if not answer:
            raise ProviderError("opencode: пустой ответ")
        return Completion(
            text=answer, provider=self.name,
            duration_ms=int((time.monotonic() - t0) * 1000),
            model=used_model or self.model or None, usage=usage,
        )


def make_provider_from_spec(spec: dict, cfg, gateway, *, conn_id: str = "default") -> Provider:
    """Создать Provider из словаря настроек подключения ([providers.<id>] или legacy [provider])."""
    kind = str(spec.get("kind") or "").strip()
    timeout_s = int(spec.get("timeout_s") or cfg.get("provider.timeout_s") or 180)
    if kind == "claude_code":
        return ClaudeCodeProvider(
            model=str(spec.get("model") or cfg.get("provider.model") or "sonnet"),
            claude_path=str(spec.get("claude_path") or spec.get("path") or cfg.get("provider.claude_path") or ""),
            timeout_s=timeout_s,
            workdir=cfg.data_dir / "tmp" / f"claude-{conn_id}",
        )
    if kind == "ollama":
        return OllamaProvider(
            gateway,
            str(spec.get("url") or cfg.get("local_model.url") or "http://localhost:11434"),
            str(spec.get("model") or cfg.get("local_model.model") or "qwen3:8b"),
            timeout_s=int(spec.get("timeout_s") or 300),
        )
    if kind == "openai":
        return OpenAIProvider(
            gateway,
            str(spec.get("model") or spec.get("openai_model") or cfg.get("provider.openai_model") or "gpt-5.4"),
            timeout_s,
        )
    if kind == "codex":
        return CodexProvider(
            str(spec.get("model") or spec.get("codex_model") or cfg.get("provider.codex_model") or ""),
            str(spec.get("codex_path") or spec.get("path") or cfg.get("provider.codex_path") or ""),
            timeout_s,
            cfg.data_dir / "tmp" / f"codex-{conn_id}",
            reasoning_effort=str(spec.get("reasoning_effort") or ""),
        )
    if kind == "antigravity":
        raw_args = spec.get("args")
        args_list = [str(x) for x in raw_args] if isinstance(raw_args, list) else None
        return AntigravityProvider(
            model=str(spec.get("model") or ""),
            executable=str(spec.get("antigravity_path") or spec.get("path") or ""),
            thought_level=str(spec.get("thought_level") or ""),
            args=args_list,
            timeout_s=timeout_s,
            workdir=cfg.data_dir / "tmp" / f"antigravity-{conn_id}",
            data_dir=cfg.data_dir,
        )
    if kind == "kimi":
        return KimiProvider(
            gateway,
            model=str(spec.get("model") or ""),
            executable=str(spec.get("kimi_path") or spec.get("path") or ""),
            url=str(spec.get("url") or ""),
            thinking=str(spec.get("thinking") or ""),
            mode=str(spec.get("mode") or ""),
            timeout_s=timeout_s,
            workdir=cfg.data_dir / "tmp" / f"kimi-{conn_id}",
            data_dir=cfg.data_dir,
        )
    if kind == "acp":
        cmd = spec.get("command")
        if isinstance(cmd, list) and cmd:
            cmd_list = [str(x) for x in cmd]
        else:
            p = str(spec.get("path") or "").strip()
            raw_args = spec.get("args")
            cmd_list = ([p] + [str(x) for x in raw_args]) if (p and isinstance(raw_args, list)) else ([p] if p else [])
        opts = spec.get("session_options") if isinstance(spec.get("session_options"), dict) else {}
        return ACPProvider(
            cmd_list,
            model=str(spec.get("model") or ""),
            session_options=opts,
            timeout_s=timeout_s,
            workdir=cfg.data_dir / "tmp" / f"acp-{conn_id}",
        )
    if kind == "gemini":
        return GeminiCLIProvider(
            str(spec.get("model") or ""),
            str(spec.get("gemini_path") or spec.get("path") or ""),
            timeout_s,
            cfg.data_dir / "tmp" / f"gemini-{conn_id}",
        )
    if kind == "opencode":
        return OpenCodeCLIProvider(
            str(spec.get("model") or ""),
            str(spec.get("opencode_path") or spec.get("path") or ""),
            timeout_s,
            cfg.data_dir / "tmp" / f"opencode-{conn_id}",
        )
    if kind == "echo":
        return EchoProvider(spec.get("reply"))
    raise ProviderError(f"неизвестный provider.kind: {kind}")


def make_provider(cfg, gateway) -> Provider:
    kind = cfg.get("provider.kind")
    if kind == "claude_code":
        return ClaudeCodeProvider(model=cfg.get("provider.model"),
                                  claude_path=cfg.get("provider.claude_path"),
                                  timeout_s=cfg.get("provider.timeout_s"),
                                  workdir=cfg.data_dir / "tmp" / "claude")
    if kind == "ollama":
        return OllamaProvider(gateway, cfg.get("local_model.url"), cfg.get("local_model.model"))
    if kind == "openai":
        return OpenAIProvider(gateway, cfg.get("provider.openai_model"), cfg.get("provider.timeout_s"))
    if kind == "codex":
        return CodexProvider(cfg.get("provider.codex_model"), cfg.get("provider.codex_path"),
                             cfg.get("provider.timeout_s"), cfg.data_dir / "tmp" / "codex")
    if kind == "antigravity":
        return AntigravityProvider(str(cfg.get("provider.antigravity_model") or ""),
                                   str(cfg.get("provider.antigravity_path") or ""),
                                   timeout_s=cfg.get("provider.timeout_s"),
                                   workdir=cfg.data_dir / "tmp" / "antigravity",
                                   data_dir=cfg.data_dir)
    if kind == "kimi":
        return KimiProvider(gateway, str(cfg.get("provider.kimi_model") or ""),
                            str(cfg.get("provider.kimi_path") or ""),
                            timeout_s=cfg.get("provider.timeout_s"),
                            workdir=cfg.data_dir / "tmp" / "kimi",
                            data_dir=cfg.data_dir)
    if kind == "gemini":
        return GeminiCLIProvider(str(cfg.get("provider.gemini_model") or ""),
                                 str(cfg.get("provider.gemini_path") or ""),
                                 cfg.get("provider.timeout_s"), cfg.data_dir / "tmp" / "gemini")
    if kind == "opencode":
        return OpenCodeCLIProvider(str(cfg.get("provider.opencode_model") or ""),
                                   str(cfg.get("provider.opencode_path") or ""),
                                   cfg.get("provider.timeout_s"), cfg.data_dir / "tmp" / "opencode")
    if kind == "echo":
        return EchoProvider()
    raise ProviderError(f"неизвестный provider.kind: {kind}")

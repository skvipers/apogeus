"""Text and image transport for the local Codex app-server."""
from __future__ import annotations

import collections
import glob
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import tomllib
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TIMEOUT_S = 300
STDERR_LINES = 20

# Responses to server requests (codex app-server 0.170 schema: generate-json-schema).
DECLINE = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "execCommandApproval": {"decision": "denied"},
    "applyPatchApproval": {"decision": "denied"},
}


class CodexError(RuntimeError):
    pass


# --- locating codex and what to disable ---

def find_codex(cfg: dict) -> Path | None:
    """Настоящий codex.exe: config.json → npm-пакет @openai/codex → codex.exe в PATH. Обёртки .cmd/.ps1 не берём:
    аргументы через cmd.exe разбираются иначе, а привязка к пути должна указывать на сам исполняемый файл."""
    if cfg.get("codex_exe"):
        p = Path(cfg["codex_exe"])
        return p if p.is_file() else None
    appdata = os.environ.get("APPDATA")
    if appdata:
        pattern = os.path.join(appdata, "npm", "node_modules", "@openai", "codex", "node_modules",
                               "@openai", "codex-win32-*", "vendor", "*", "bin", "codex.exe")
        found = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
        if found:
            return Path(found[0])
    w = shutil.which("codex.exe")
    return Path(w) if w else None


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def mcp_names(config_path: Path) -> list[str]:
    """Имена MCP-серверов из config.toml Codex — только имена, значения (env и т. п.) не используются и не пишутся."""
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise CodexError(f"не читается {config_path.name} Codex ({type(e).__name__}) — не знаю, что выключать") from None
    servers = data.get("mcp_servers") or {}
    return sorted(n for n in servers if re.fullmatch(r"[A-Za-z0-9_-]+", n))


def lockdown_args(names: list[str]) -> list[str]:
    args = ["-c", "features.apps=false", "-c", "features.plugins=false"]
    for n in names:
        args += ["-c", f"mcp_servers.{n}.enabled=false"]
    return args


def exposed_tools(mcp_status: dict, apps: dict) -> list[str]:
    """Что Codex всё ещё видит: MCP-серверы с инструментами и доступные приложения. Пусто — можно отправлять."""
    out = [f"MCP {s.get('name')}: инструментов {len(s.get('tools') or {})}"
           for s in mcp_status.get("data") or [] if s.get("tools")]
    out += [f"приложение {a.get('name') or a.get('id')}" for a in apps.get("data") or []]
    return out


# --- app-server client ---

class AppServer:
    """Один процесс codex app-server на один вопрос: initialize → проверка инструментов → тред → turn → ответ."""

    def __init__(self, exe: Path, cwd: Path, extra_args: list[str], timeout_s: float = TIMEOUT_S,
                 env: dict | None = None):
        self.exe, self.cwd, self.extra = exe, cwd, extra_args
        self.timeout_s = timeout_s
        self.deadline = time.monotonic() + timeout_s
        self.env = env
        self.proc: subprocess.Popen | None = None
        self.incoming: queue.Queue = queue.Queue()
        self.stderr = collections.deque(maxlen=STDERR_LINES)
        self.declined: list[str] = []
        self.model: str | None = None
        self.usage: dict | None = None
        self.ephemeral = False
        self._id = 0
        self._wlock = threading.Lock()

    def start(self):
        self.proc = subprocess.Popen(
            [str(self.exe), *self.extra, "app-server", "--listen", "stdio://"], cwd=str(self.cwd),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", bufsize=1, env=self.env, creationflags=NO_WINDOW)
        threading.Thread(target=self._read, args=(self.proc.stdout,), daemon=True, name="codex-stdout").start()
        threading.Thread(target=self._read_err, args=(self.proc.stderr,), daemon=True, name="codex-stderr").start()
        self.request("initialize", {"clientInfo": {"name": "apogeus_codex", "title": "APOGEUS", "version": "1"},
                                    "capabilities": {"experimentalApi": False}})
        self._write({"method": "initialized", "params": {}})

    def _read(self, stream):
        try:
            with stream:
                for line in stream:
                    try:
                        v = json.loads(line)
                    except json.JSONDecodeError:
                        self.stderr.append(f"[не JSON в stdout] {line[:200]}")
                        continue
                    if isinstance(v, dict):
                        self.incoming.put(v)
        finally:
            self.incoming.put(None)

    def _read_err(self, stream):
        with stream:
            for line in stream:
                self.stderr.append(line.rstrip()[:300])

    def _write(self, v: dict):
        line = json.dumps(v, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._wlock:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()

    def _next(self) -> dict:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise CodexError(f"Codex не ответил за {self.timeout_s:g} с")
        try:
            item = self.incoming.get(timeout=left)
        except queue.Empty:
            raise CodexError(f"Codex не ответил за {self.timeout_s:g} с") from None
        if item is None:
            code = self.proc.poll()
            raise CodexError(f"Codex закрыл соединение (код {code})")
        return item

    def _serve(self, ev: dict):
        """Запрос от сервера (есть и method, и id) — всегда отказ."""
        method = ev.get("method", "")
        self.declined.append(method)
        if method in DECLINE:
            self._write({"id": ev["id"], "result": DECLINE[method]})
        else:
            self._write({"id": ev["id"], "error": {"code": -32601, "message": "not allowed by APOGEUS bridge"}})

    def request(self, method: str, params: dict) -> dict:
        self._id += 1
        rid = self._id
        self._write({"id": rid, "method": method, "params": params})
        while True:
            ev = self._next()
            if "method" in ev and "id" in ev:
                self._serve(ev)
            elif ev.get("id") == rid:
                if "error" in ev:
                    err = ev["error"]
                    raise CodexError(f"{method}: {err.get('message', err) if isinstance(err, dict) else err}")
                res = ev.get("result")
                return res if isinstance(res, dict) else {}

    def thread(self, thread_id: str | None, *, system=None) -> str:
        policy = {"cwd": str(self.cwd), "sandbox": "read-only", "approvalPolicy": "untrusted",
                  "approvalsReviewer": "user"}
        if system is not None:
            policy["developerInstructions"] = system
        if thread_id:
            try:
                resumed = self.request("thread/resume", {"threadId": thread_id, **policy})
                self.model = resumed.get("model")
                return thread_id
            except CodexError:
                pass  # Intentional: thread deleted or stale — start a new one and overwrite the ID
        self.ephemeral = system is not None
        r = self.request("thread/start", {**policy, "ephemeral": self.ephemeral, "threadSource": "apogeus"})
        self.model = r.get("model")
        return r["thread"]["id"]

    def turn(self, thread_id: str, text: str, *, images=(), on_delta=None) -> str:
        inputs = [{"type": "text", "text": text}]
        inputs.extend({"type": "image", "url": url} for url in images)
        r = self.request("turn/start", {"threadId": thread_id, "input": inputs})
        turn_id = r["turn"]["id"]
        public_item = None
        parts: list[str] = []
        final = None
        while True:
            ev = self._next()
            if "method" in ev and "id" in ev:
                self._serve(ev)
                continue
            m, p = ev.get("method"), ev.get("params") or {}
            if (m == "thread/tokenUsage/updated" and self.ephemeral and p.get("turnId") == turn_id
                    and p.get("threadId") == thread_id):
                total = (p.get("tokenUsage") or {}).get("total")
                if isinstance(total, dict):
                    self.usage = total
            elif m == "item/started" and p.get("turnId") == turn_id:
                item = p.get("item") or {}
                if item.get("type") == "agentMessage":
                    public_item = item.get("id") if item.get("phase") != "commentary" else None
            elif m == "item/agentMessage/delta" and p.get("turnId") == turn_id and isinstance(p.get("delta"), str):
                parts.append(p["delta"])
                if on_delta and public_item and p.get("itemId") == public_item and p.get("threadId") == thread_id:
                    on_delta(p["delta"])
            elif m == "item/completed" and p.get("turnId") == turn_id:
                item = p.get("item") or {}
                if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                    final = item["text"]  # Full last agent message — more reliable than concatenating deltas
            elif m == "turn/completed":
                t = p.get("turn") or {}
                if t.get("id") != turn_id:
                    continue
                if t.get("status") != "completed":
                    err = (t.get("error") or {}).get("message") or "без подробностей"
                    raise CodexError(f"Codex завершил ход со статусом {t.get('status')!r}: {err}")
                return final if final is not None else "".join(parts)

    def close(self):
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.stdin.close()
        except OSError:
            pass  # Intentional: process already closed its side of the pipe
        try:
            p.terminate()
            p.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            p.kill()


def ask_codex(exe: Path, cwd: Path, text: str, thread_id: str | None, mcp: list[str],
              timeout_s: float = TIMEOUT_S, env: dict | None = None, *, extra_args=(), system=None, images=(),
              lockdown=lockdown_args, on_delta=None) -> dict:
    srv = AppServer(exe, cwd, [*lockdown(mcp), *extra_args], timeout_s, env)
    try:
        srv.start()
        seen = exposed_tools(srv.request("mcpServerStatus/list", {}), srv.request("app/list", {}))
        if seen:
            raise CodexError("Codex видит внешние инструменты, отправку отменил: " + "; ".join(seen[:5]))
        tid = srv.thread(thread_id, system=system)
        answer = srv.turn(tid, text, images=images, on_delta=on_delta)
        return {"text": answer, "thread": tid, "declined": list(srv.declined),
                "model": srv.model, "usage": srv.usage}
    except CodexError as e:
        tail = " | ".join(list(srv.stderr)[-3:])
        raise CodexError(f"{e}" + (f" (stderr: {tail})" if tail else "")) from None
    finally:
        srv.close()

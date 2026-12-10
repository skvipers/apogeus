"""Клиент открытого протокола Agent Client Protocol (ACP) поверх JSON-RPC 2.0 / stdio.

Используется для единого подключения ACP-совместимых агентов (Antigravity `agy acp`,
Kimi Code `kimi acp`, Gemini CLI, OpenCode и произвольных серверов `kind = "acp"`):
- автообнаружение живого списка моделей и опций (`initialize` -> `session/new`);
- переключение модели и параметров (`session/set_config_option` с fallback на `session/set_model`);
- диалоговые запросы со стримингом `session/update` (`agent_message_chunk`) и отказом от инструментов;
- агентский режим (`allow_tools=True`) строго в изолированной рабочей папке.
"""
from __future__ import annotations

import base64
import json
import queue
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from ..runtime.childenv import child_env
from ..runtime.proc import NO_WINDOW, kill_tree


class ACPError(Exception):
    """Ошибка запуска или протокола ACP-агента."""


_ACP_FATAL_SESSION_RE = re.compile(
    r"^\s*(?:the\s+)?mcp server\b[^\n]{0,160}\bfailed to initialize\b",
    re.I,
)


def _normalize_option_values(raw_opts) -> list[dict]:
    out: list[dict] = []
    if not isinstance(raw_opts, list):
        return out
    for item in raw_opts:
        if isinstance(item, dict):
            if "options" in item and isinstance(item["options"], list):
                out.extend(_normalize_option_values(item["options"]))
                continue
            val = str(item.get("value") or item.get("id") or "").strip()
            if not val:
                continue
            out.append({
                "id": val,
                "label": str(item.get("name") or item.get("label") or val),
                "description": str(item.get("description") or ""),
            })
        elif isinstance(item, str) and item.strip():
            out.append({"id": item.strip(), "label": item.strip(), "description": ""})
    return out


def parse_acp_session_capabilities(session_result: dict) -> tuple[list[dict], list[dict]]:
    """Извлечь (models, options) из ответа ACP `session/new`.

    Поддерживает как актуальную спецификацию (`configOptions`), так и legacy (`models.availableModels`).
    """
    if not isinstance(session_result, dict):
        return [], []

    models: list[dict] = []
    seen_models: set[str] = set()
    extra_options: list[dict] = []

    config_options = session_result.get("configOptions")
    if isinstance(config_options, list):
        for opt in config_options:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("id") or "").strip()
            cat = str(opt.get("category") or "").strip().lower()
            vals = _normalize_option_values(opt.get("options"))
            cur = opt.get("currentValue")
            if cat == "model" or oid == "model":
                for v in vals:
                    mid = v["id"]
                    if mid not in seen_models:
                        seen_models.add(mid)
                        models.append({
                            "id": mid,
                            "label": v["label"],
                            "description": v["description"],
                            "config_id": oid or "model",
                            "default": mid == cur,
                        })
            elif oid and vals:
                extra_options.append({
                    "id": oid,
                    "label": str(opt.get("name") or oid),
                    "category": cat,
                    "values": [v["id"] for v in vals],
                    "default": cur if cur is not None else vals[0]["id"],
                })

    raw_models = session_result.get("models")
    if isinstance(raw_models, dict):
        cur_id = str(raw_models.get("currentModelId") or "").strip()
        avail = raw_models.get("availableModels")
        if isinstance(avail, list):
            for m in avail:
                if not isinstance(m, dict):
                    continue
                mid = str(m.get("modelId") or m.get("id") or "").strip()
                if not mid or mid in seen_models:
                    continue
                seen_models.add(mid)
                models.append({
                    "id": mid,
                    "label": str(m.get("name") or m.get("label") or mid),
                    "description": str(m.get("description") or ""),
                    "default": mid == cur_id,
                })

    # Attach shared session options (thought_level / thinking / mode) to models in T3 style
    if extra_options:
        for m in models:
            m.setdefault("options", [dict(o) for o in extra_options])

    return models, extra_options


class _ACPClient:
    """Минимальный синхронный JSON-RPC 2.0 клиент поверх stdio дочернего ACP-процесса."""

    def __init__(self, cmd: list[str], cwd: Path, env: dict | None = None):
        self.cmd = list(cmd)
        self.cwd = Path(cwd)
        self.env = env if env is not None else child_env(python=False, bytecode=True)
        self.proc: subprocess.Popen | None = None
        self._q: queue.Queue = queue.Queue()
        self._stderr_lines: list[str] = []
        self._next_id = 0

    def __enter__(self) -> "_ACPClient":
        self.cwd.mkdir(parents=True, exist_ok=True)
        try:
            self.proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.cwd,
                env=self.env,
                creationflags=NO_WINDOW,
            )
        except OSError as e:
            raise ACPError(f"не удалось запустить {self.cmd[0]}: {e}") from e
        threading.Thread(target=self._read_stdout, daemon=True, name="acp-stdout").start()
        threading.Thread(target=self._read_stderr, daemon=True, name="acp-stderr").start()
        return self

    def __exit__(self, *_exc) -> None:
        p = self.proc
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except OSError:
            pass
        if p.poll() is None:
            kill_tree(p)
        for stream in (p.stdout, p.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass

    def _read_stdout(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            for raw in self.proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    self._q.put(("msg", msg))
        finally:
            self._q.put(("eof", None))

    def _read_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            if line:
                self._stderr_lines.append(line)
                if len(self._stderr_lines) > 40:
                    del self._stderr_lines[:-40]

    def _send(self, payload: dict) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except OSError as e:
            raise ACPError(f"ошибка записи в ACP stdin: {e}") from e

    def _handle_server_request(self, msg: dict, *, allow_tools: bool) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if method == "session/request_permission":
            options = params.get("options") if isinstance(params, dict) else []
            chosen = None
            if allow_tools and isinstance(options, list):
                for opt in options:
                    if isinstance(opt, dict) and str(opt.get("kind") or "") in ("allow_once", "allow_always"):
                        chosen = opt.get("optionId") or opt.get("id")
                        break
            if not allow_tools and isinstance(options, list):
                for opt in options:
                    if isinstance(opt, dict) and str(opt.get("kind") or "") in ("reject_once", "reject_always"):
                        chosen = opt.get("optionId") or opt.get("id")
                        break
            if chosen is not None:
                outcome = {"outcome": "selected", "optionId": chosen}
            else:
                outcome = {"outcome": "cancelled"}
            self._send({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
            return
        self._send({
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not supported: {method}"},
        })

    def request(
        self,
        method: str,
        params: dict,
        *,
        timeout_s: float = 30.0,
        allow_tools: bool = False,
        on_notification: Callable[[dict], None] | None = None,
    ) -> dict:
        self._next_id += 1
        req_id = self._next_id
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout_s
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise ACPError(f"ACP таймаут на {method} ({timeout_s} с)")
            try:
                kind, msg = self._q.get(timeout=min(rem, 0.5))
            except queue.Empty:
                if self.proc is not None and self.proc.poll() is not None and self._q.empty():
                    tail = " | ".join(self._stderr_lines[-3:])
                    raise ACPError(f"ACP процесс завершился (код {self.proc.returncode}): {tail or 'без вывода'}")
                continue
            if kind == "eof":
                tail = " | ".join(self._stderr_lines[-3:])
                raise ACPError(f"ACP закрыл stdout до ответа на {method}: {tail or 'eof'}")
            if "id" in msg and "method" in msg:
                self._handle_server_request(msg, allow_tools=allow_tools)
                continue
            if "method" in msg and "id" not in msg:
                if on_notification is not None:
                    on_notification(msg)
                continue
            if msg.get("id") == req_id:
                if "error" in msg and msg["error"]:
                    err = msg["error"]
                    detail = err.get("message") if isinstance(err, dict) else str(err)
                    raise ACPError(f"ACP {method}: {detail}")
                res = msg.get("result")
                return res if isinstance(res, dict) else {}


def _looks_like_auth_error(msg: str) -> bool:
    low = str(msg or "").lower()
    return any(tok in low for tok in ("auth", "login", "sign in", "unauthenticated", "unauthorized", "credential", "token"))


def probe_acp_models(cmd: list[str], cwd: Path, *, env: dict | None = None, timeout_s: float = 30.0) -> dict:
    """Подключиться к ACP-агенту (`initialize` -> `session/new`) и получить живой список моделей и authMethods."""
    try:
        with _ACPClient(cmd, cwd, env=env) as client:
            init_res = client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "apogeus", "version": "1.0"},
                },
                timeout_s=min(timeout_s, 25.0),
            )
            auth_methods = init_res.get("authMethods") if isinstance(init_res.get("authMethods"), list) else []
            try:
                sess_res = client.request(
                    "session/new",
                    {"cwd": str(Path(cwd).resolve()), "mcpServers": []},
                    timeout_s=min(timeout_s, 25.0),
                )
            except ACPError as exc:
                return {
                    "ok": False,
                    "models": [],
                    "options": [],
                    "agent_info": init_res.get("agentInfo") or {},
                    "auth_methods": auth_methods,
                    "needs_auth": _looks_like_auth_error(str(exc)),
                    "error": str(exc)[:300],
                }
            models, options = parse_acp_session_capabilities(sess_res)
            return {
                "ok": True,
                "models": models,
                "options": options,
                "agent_info": init_res.get("agentInfo") or {},
                "auth_methods": auth_methods,
                "needs_auth": False,
                "error": "",
            }
    except Exception as exc:
        return {
            "ok": False,
            "models": [],
            "options": [],
            "agent_info": {},
            "auth_methods": [],
            "needs_auth": _looks_like_auth_error(str(exc)),
            "error": str(exc)[:300],
        }


def acp_authenticate(
    cmd: list[str],
    cwd: Path,
    *,
    method_id: str = "",
    env: dict | None = None,
    timeout_s: float = 120.0,
) -> dict:
    """Запустить официальную ACP-авторизацию (`initialize` -> `authenticate` -> проверка `session/new`)."""
    try:
        with _ACPClient(cmd, cwd, env=env) as client:
            init_res = client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "apogeus", "version": "1.0"},
                },
                timeout_s=25.0,
            )
            auth_methods = init_res.get("authMethods") if isinstance(init_res.get("authMethods"), list) else []
            chosen = method_id.strip()
            if not chosen and auth_methods:
                first = auth_methods[0]
                if isinstance(first, dict):
                    chosen = str(first.get("id") or "").strip()
            if not chosen:
                sess_res = client.request(
                    "session/new",
                    {"cwd": str(Path(cwd).resolve()), "mcpServers": []},
                    timeout_s=25.0,
                )
                models, options = parse_acp_session_capabilities(sess_res)
                return {
                    "ok": True,
                    "method_id": "",
                    "models": models,
                    "options": options,
                    "auth_methods": auth_methods,
                    "detail": "Авторизация уже активна",
                    "error": "",
                }
            client.request("authenticate", {"methodId": chosen}, timeout_s=timeout_s)
            sess_res = client.request(
                "session/new",
                {"cwd": str(Path(cwd).resolve()), "mcpServers": []},
                timeout_s=25.0,
            )
            models, options = parse_acp_session_capabilities(sess_res)
            return {
                "ok": True,
                "method_id": chosen,
                "models": models,
                "options": options,
                "auth_methods": auth_methods,
                "detail": f"Авторизация выполнена ({chosen}), доступно моделей: {len(models)}",
                "error": "",
            }
    except Exception as exc:
        return {
            "ok": False,
            "method_id": method_id,
            "models": [],
            "options": [],
            "auth_methods": [],
            "detail": "",
            "error": str(exc)[:300],
        }


def _check_config_value(result: dict, config_id: str, requested: str) -> None:
    """В актуальном ACP ответ содержит состояние сессии, в старых реализациях — только ACK."""
    options = result.get("configOptions")
    if options is None:
        return
    if not isinstance(options, list):
        raise ACPError("ACP вернул некорректный список configOptions")
    actual = next((o.get("currentValue") for o in options
                   if isinstance(o, dict) and o.get("id") == config_id), None)
    if actual != requested:
        raise ACPError(f"ACP не подтвердил {config_id}={requested}: получено {actual!r}")


def _configure_session(client: _ACPClient, sid: str, sess_res: dict, model: str,
                       session_options: dict | None, allow_tools: bool) -> tuple[str, list[dict]]:
    models_list, extra_opts = parse_acp_session_capabilities(sess_res)
    used_model = model.strip()
    model_cfg_id = next((m.get("config_id") for m in models_list if m.get("config_id")), None)
    if used_model:
        if model_cfg_id:
            try:
                updated = client.request(
                    "session/set_config_option",
                    {"sessionId": sid, "configId": model_cfg_id, "value": used_model},
                    timeout_s=15.0,
                    allow_tools=allow_tools,
                )
            except ACPError:
                client.request(
                    "session/set_model",
                    {"sessionId": sid, "modelId": used_model},
                    timeout_s=15.0,
                    allow_tools=allow_tools,
                )
            else:
                _check_config_value(updated, model_cfg_id, used_model)
                if "configOptions" in updated:
                    models_list, extra_opts = parse_acp_session_capabilities(updated)
        else:
            try:
                client.request(
                    "session/set_model",
                    {"sessionId": sid, "modelId": used_model},
                    timeout_s=15.0,
                    allow_tools=allow_tools,
                )
            except ACPError:
                if not any(m["id"] == used_model and m["default"] for m in models_list):
                    raise

    known_opt_ids = {o["id"] for o in extra_opts}
    for k, v in (session_options or {}).items():
        if not v:
            continue
        level = k in ("thought_level", "thinking_level")
        if k == "thought_level" and k not in known_opt_ids and "thinking_level" in known_opt_ids:
            k = "thinking_level"
        if known_opt_ids and k not in known_opt_ids:
            if level:
                raise ACPError(f"ACP не объявил параметр уровня рассуждения {k}")
            continue
        try:
            updated = client.request(
                "session/set_config_option",
                {"sessionId": sid, "configId": str(k), "value": str(v)},
                timeout_s=15.0,
                allow_tools=allow_tools,
            )
        except ACPError:
            if level:
                raise
        else:
            if level:
                _check_config_value(updated, str(k), str(v))
                if model_cfg_id and used_model:
                    _check_config_value(updated, model_cfg_id, used_model)
    return used_model or next((m["id"] for m in models_list if m.get("default")), ""), models_list


def ask_acp(
    cmd: list[str],
    cwd: Path,
    prompt: str,
    *,
    system: str = "",
    model: str = "",
    session_options: dict | None = None,
    images: list | tuple | None = None,
    timeout_s: int = 180,
    env: dict | None = None,
    allow_tools: bool = False,
    on_delta: Callable[[str], None] | None = None,
) -> dict:
    """Выполнить один ход в ACP-агенте: initialize -> session/new -> set model/options -> session/prompt."""
    chunks: list[str] = []

    def handle_notif(msg: dict) -> None:
        if msg.get("method") != "session/update":
            return
        params = msg.get("params")
        if not isinstance(params, dict):
            return
        upd = params.get("update")
        if not isinstance(upd, dict):
            return
        if upd.get("sessionUpdate") != "agent_message_chunk":
            return
        content = upd.get("content")
        if isinstance(content, dict) and content.get("type") == "text":
            chunk = str(content.get("text") or "")
            if chunk:
                chunks.append(chunk)
                if on_delta is not None:
                    on_delta(chunk)

    with _ACPClient(cmd, cwd, env=env) as client:
        init_res = client.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {"name": "apogeus", "version": "1.0"},
            },
            timeout_s=min(timeout_s, 20.0),
            allow_tools=allow_tools,
        )
        sess_res = client.request(
            "session/new",
            {"cwd": str(Path(cwd).resolve()), "mcpServers": []},
            timeout_s=min(timeout_s, 25.0),
            allow_tools=allow_tools,
        )
        sid = str(sess_res.get("sessionId") or "").strip()
        if not sid:
            raise ACPError("ACP session/new не вернул sessionId")

        try:
            used_model, models_list = _configure_session(client, sid, sess_res, model, session_options, allow_tools)
        except ACPError as exc:
            raise ACPError(f"ACP session configuration: {exc}") from exc

        full_text = f"{system.strip()}\n\n---\n\n{prompt}" if system.strip() else prompt
        prompt_blocks: list[dict] = [{"type": "text", "text": full_text}]
        agent_caps = init_res.get("agentCapabilities") or {}
        prompt_caps = agent_caps.get("promptCapabilities") if isinstance(agent_caps, dict) else {}
        if images and isinstance(prompt_caps, dict) and prompt_caps.get("image"):
            for mime, data in images:
                prompt_blocks.append({
                    "type": "image",
                    "mimeType": mime,
                    "data": base64.b64encode(data).decode("ascii"),
                })

        prompt_res = client.request(
            "session/prompt",
            {"sessionId": sid, "prompt": prompt_blocks},
            timeout_s=float(timeout_s),
            allow_tools=allow_tools,
            on_notification=handle_notif,
        )
        text = "".join(chunks).strip()
        if not text:
            fallback = prompt_res.get("text") or prompt_res.get("response") or ""
            text = str(fallback).strip()
        stop_reason = str(prompt_res.get("stopReason") or "")
        if stop_reason.lower() in ("error", "failed"):
            raise ACPError(text or f"ACP завершился со статусом {stop_reason}")
        if text and len(text) < 1200 and _ACP_FATAL_SESSION_RE.search(text):
            raise ACPError(text)
        return {
            "text": text,
            "model": used_model,
            "stop_reason": stop_reason,
            "session_id": sid,
            "models": models_list,
        }

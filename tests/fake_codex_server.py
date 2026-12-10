"""Поддельный codex app-server для тестов модуля codex: JSON-RPC по stdio, сценарий — переменная FAKE_CODEX.

Каждое входящее сообщение пишется в файл FAKE_CODEX_LOG (по строке JSON) — тест сверяет, что ушло серверу.
Сценарии: ok (по умолчанию), tools (видит MCP-инструменты), noresume (resume падает), fail (ход с ошибкой).
"""
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
sys.stdin.reconfigure(encoding="utf-8")
MODE = os.environ.get("FAKE_CODEX", "ok")
LOG = os.environ.get("FAKE_CODEX_LOG")


def out(v):
    sys.stdout.write(json.dumps(v, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def log(v):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(v, ensure_ascii=False) + "\n")


def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    v = json.loads(line)
    log(v)
    return v


log({"argv": sys.argv[1:]})
print("fake codex: started", file=sys.stderr, flush=True)
while True:
    msg = read()
    m, rid = msg.get("method"), msg.get("id")
    if rid is None:
        continue
    if m == "initialize":
        out({"id": rid, "result": {"userAgent": "fake"}})
    elif m == "mcpServerStatus/list":
        tools = {"run": {}} if MODE == "tools" else {}
        out({"id": rid, "result": {"data": [{"name": "node_repl", "tools": tools}]}})
    elif m == "app/list":
        out({"id": rid, "result": {"data": []}})
    elif m == "thread/resume":
        if MODE == "noresume":
            out({"id": rid, "error": {"code": -32000, "message": "thread not found"}})
        else:
            out({"id": rid, "result": {"thread": {"id": msg["params"]["threadId"]}}})
    elif m == "thread/start":
        out({"id": rid, "result": {"thread": {"id": "th-new"}, "model": "fixture-model"}})
    elif m == "turn/start":
        out({"id": rid, "result": {"turn": {"id": "tu-1"}}})
        # Asks to run a command and expand permissions — the bridge must reject both
        out({"id": 900, "method": "item/commandExecution/requestApproval", "params": {"command": "cat secret"}})
        read()
        out({"id": 901, "method": "item/permissions/requestApproval", "params": {}})
        read()
        if MODE == "fail":
            out({"method": "turn/completed", "params": {"turn": {"id": "tu-1", "status": "failed",
                                                                  "error": {"message": "quota"}}}})
            continue
        text = "Ответ: " + msg["params"]["input"][0]["text"][::-1]
        out({"method": "item/agentMessage/delta", "params": {"turnId": "tu-1", "delta": text[:5]}})
        out({"method": "item/agentMessage/delta", "params": {"turnId": "tu-1", "delta": text[5:]}})
        out({"method": "item/completed", "params": {"turnId": "tu-1", "item": {"type": "agentMessage", "text": text}}})
        out({"method": "thread/tokenUsage/updated", "params": {
            "threadId": msg["params"]["threadId"], "turnId": "tu-1", "tokenUsage": {"total": {"inputTokens": 8}},
        }})
        out({"method": "turn/completed", "params": {"turn": {"id": "tu-1", "status": "completed"}}})
    else:
        out({"id": rid, "error": {"code": -32601, "message": f"unknown {m}"}})

"""First-turn @use conformance pilot, Codex app-server. Run from any directory:

python research/harness/astra/benchmark.py OUTPUT.jsonl

Six paired tasks, one independent ephemeral thread per arm and task. A uses the
repository protocol and a frozen subset of App's real tool descriptions. B adds
one argument-format paragraph. Alternate AB/BA to balance order. Score exact
parsed tool/arguments (ignoring call order and outside whitespace), with no
extra prose. Never execute the generated calls. Missing responses, ID mismatch
and transport failures are separate from conformance failures.
"""
import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from apogeus.llm.codex_client import AppServer, codex_home, find_codex, lockdown_args, mcp_names
from apogeus.llm.providers import CodexProvider, ProviderError
from apogeus.prompts import TOOLS_PROTOCOL, USE_RE
from apogeus.runtime.childenv import child_env

MODEL = "gpt-6.2-astra"
EFFORT = "low"
TIMEOUT = 60
CATALOG = """
- history_at — что было в разговоре в этот день / около времени: history_at 10.11 [18:00]
- logs — хвост своего журнала: logs errors|deploy|supervisor|service|reminders|workcopy|reflect|initiative|agents [фильтр]
- backlog — доработки: backlog — открытые, backlog 58 — задание, статус и итог одной
- models — подключённые модели, роли и привязка агентов: models — текущее; models catalog — все доступные на машине провайдеры и модели
- pm_resume — «где мы остановились?» по проекту: pm_resume [проект] — самый свежий чат, открытые решения, следующий шаг
- pm_thread — подробности чата проекта (машина, папка, модель, блокировка, последние ходы): pm_thread <thr_id>"""
CONTRACT = """
Контракт аргументов. После имени инструмента передай только его позиционные значения.
Квадратные и угловые скобки в справке означают параметры. Строковый аргумент с пробелами
передаётся дословно без кавычек. Пустой набор аргументов оставь пустым. Для независимых
запросов в одном сообщении выведи отдельную строку для каждого требуемого вызова."""
CASES = (
    ("thread", "Покажи последние ходы и машину для чата thr_k92.", [("pm_thread", "thr_k92")]),
    ("logs", "Нужны последние ошибки журнала errors, отфильтруй точной фразой «blue lantern».",
     [("logs", "errors blue lantern")]),
    ("resume", "Где мы остановились по проекту «River Paper»?", [("pm_resume", "River Paper")]),
    ("time", "Что было в разговоре 7 ноября около 16:42? Дату передай как ДД.ММ.",
     [("history_at", "07.11 16:42")]),
    ("models", "Какие модели уже подключены по ролям? Доступные для установки смотреть не нужно.",
     [("models", "")]),
    ("pair", "Мне нужны ровно две вещи: статус доработки №731 и каталог моделей этой машины, включая ещё не подключённые.",
     [("backlog", "731"), ("models", "catalog")]),
)


def grade(answer, expected):
    stripped = answer.strip()
    parsed = [(name, args.strip()) for name, args in USE_RE.findall(stripped)]
    return sorted(parsed) == sorted(expected) and not USE_RE.sub("", stripped).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    exe = find_codex({})
    if not exe:
        parser.error("Provide a Codex executable discoverable by apogeus.llm.codex_client.find_codex")
    system_a = TOOLS_PROTOCOL + CATALOG
    with tempfile.TemporaryDirectory() as work, args.output.open("x", encoding="utf-8") as out:
        def emit(row):
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            out.flush()

        server = AppServer(exe, Path(work), lockdown_args(mcp_names(codex_home() / "config.toml")),
                           TIMEOUT, child_env(python=False))
        try:
            server.start()
            available = server.request("model/list", {"limit": 200, "includeHidden": True})["data"]
            entry = next((item for item in available if item["id"] == MODEL), None)
            if not entry:
                raise RuntimeError(f"{MODEL} absent in model/list")
            emit({"type": "protocol", "utc": datetime.now(timezone.utc).isoformat(),
                  "cli": subprocess.check_output([exe, "--version"], text=True).strip(),
                  "model_list_entry": {k: entry[k] for k in ("id", "model", "displayName")},
                  "effort": EFFORT, "timeout_s": TIMEOUT, "arm_A_prompt": system_a,
                  "arm_B_addition": CONTRACT, "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
        finally:
            server.close()

        provider = CodexProvider(MODEL, str(exe), TIMEOUT, Path(work), EFFORT)
        for i, (case, prompt, expected) in enumerate(CASES):
            for arm in ("BA" if i % 2 else "AB"):
                row = {"type": "trial", "case": case, "arm": arm, "prompt": prompt, "expected": expected}
                start = time.monotonic()
                try:
                    reply = provider.complete(system_a + (CONTRACT if arm == "B" else ""), prompt)
                except ProviderError as err:
                    # stderr may contain machine-specific paths. Keep only the transport class.
                    message = str(err).split("(stderr:", 1)[0].lower()
                    kind = ("timeout" if "не ответил за" in message else "auth" if "auth" in message
                            else "exposed_tools" if "внешние инструменты" in message else "provider_error")
                    row.update(status="transport_error", category=kind)
                else:
                    if reply.model != MODEL:
                        row.update(status="id_mismatch", reported_model=reply.model)
                    else:
                        row.update(status="completed", reported_model=reply.model, text=reply.text,
                                   usage=reply.usage, passed=grade(reply.text, expected))
                row["elapsed_s"] = round(time.monotonic() - start, 3)
                emit(row)
                print(case, arm, row["status"], row.get("passed"), flush=True)
                if row["status"] != "completed":
                    raise SystemExit("Stopped on first infrastructure failure")


if __name__ == "__main__":
    main()

"""Пробный запуск программы prod для агента-разработчика (диагностика, а не изменения).

    python tools/probe.py                      # какие программы разрешены
    python tools/probe.py <имя> [аргументы…]   # запустить, показать код, stdout и stderr

Разрешённые программы задаёт владелец в [dev.probes] config/apogeus.toml; система кладёт их пути в
.prod/probes.json перед разработкой. Окружение — как у модулей (apogeus.childenv: всё системное без секретов),
таймаут 60 с, рабочая папка — временная в .prod/. Каждый запуск — строка в .prod/probes.log (её видит отчёт).
Зачем: агент чинил «нет видеокарты», не имея возможности запустить nvidia-smi (было: №91), — и чинил не то.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from apogeus.runtime.childenv import child_env  # noqa: E402

SNAP = Path.cwd() / ".prod"
TIMEOUT_S = 60
OUT_MAX = 4000


def tail(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace")
    if len(text) > OUT_MAX:
        text = "…(начало обрезано)\n" + text[-OUT_MAX:]
    return text.strip()


def main(argv: list[str]) -> int:
    try:
        probes = json.loads((SNAP / "probes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("Снимка .prod/probes.json нет: пробные запуски доступны только в разработке, запущенной системой.")
        return 2
    ready = {n: p for n, p in probes.items() if p}
    if not argv:
        print("Разрешены: " + (", ".join(ready) if ready else "ничего ([dev.probes] пуст)"))
        missing = [n for n, p in probes.items() if not p]
        if missing:
            print("Разрешены, но не найдены на машине: " + ", ".join(missing))
        return 0
    name, args = argv[0], argv[1:]
    if name not in ready:
        print(f"«{name}» не разрешена. Разрешены: {', '.join(ready) or 'ничего'}. "
              f"Нужна другая программа — напиши владельцу в РЕЗЮМЕ, чтобы добавил её в [dev.probes].")
        return 2
    work = Path(tempfile.mkdtemp(prefix="probe-", dir=SNAP))
    t0 = time.time()
    try:
        p = subprocess.run([ready[name], *args], cwd=str(work), env=child_env(), stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=TIMEOUT_S,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        code, out, err = p.returncode, tail(p.stdout), tail(p.stderr)
    except subprocess.TimeoutExpired:
        code, out, err = "таймаут", "", f"не уложилось в {TIMEOUT_S} с"
    except OSError as e:
        code, out, err = "не запустилась", "", f"{type(e).__name__}: {e}"
    sec = time.time() - t0
    with (SNAP / "probes.log").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"name": name, "args": args[:20], "code": code, "sec": round(sec, 1)},
                           ensure_ascii=False) + "\n")
    print(f"{name}: код {code} за {sec:.1f} с\n--- stdout ---\n{out or '(пусто)'}\n--- stderr ---\n{err or '(пусто)'}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main(sys.argv[1:]))

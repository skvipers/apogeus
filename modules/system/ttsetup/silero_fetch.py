"""Скачивание модели Silero для APOGEUS — процессом из окружения Silero (engine/silero/venv), мимо шлюза бота.
Как и pip на шаге пакетов, в сеть ходит сам (torch.hub.download_url_to_file); /ttsetup копирует скрипт
в engine/silero/ и запускает только после «да» владельца, с таймаутом. Проверки (размер, zip, sha256) — в модуле.
    python -I silero_fetch.py <https-адрес> <файл>
Сбой — одна строка в stderr «сбой: <тип>: <причина>», код 2.
"""
import sys


def main() -> int:
    for stream in (sys.stdout, sys.stderr):      # -I ignores PYTHONIOENCODING: configure UTF-8 explicitly
        reconf = getattr(stream, "reconfigure", None)
        if reconf:
            reconf(encoding="utf-8", errors="replace")
    if len(sys.argv) != 3 or not sys.argv[1].startswith("https://"):
        print("сбой: ArgumentError: нужно <https-адрес> <файл>", file=sys.stderr)
        return 2
    url, out = sys.argv[1], sys.argv[2]
    try:
        from torch.hub import download_url_to_file
        download_url_to_file(url, out, progress=False)
    except Exception as e:  # Single-line error for owner and service.log
        msg = " ".join(str(e).split())[:300] or "без объяснения"
        print(f"сбой: {type(e).__name__}: {msg}", file=sys.stderr)
        return 2
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())

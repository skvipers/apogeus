"""Точка входа.

python -m apogeus --home <дом> run       — сервис
python -m apogeus --home <дом> chat      — локальная консоль владельца
python -m apogeus --home <дом> say "..." — одно сообщение (dev, проверки)
python -m apogeus --home <дом> check     — проверить экземпляр: конфиг, модули, провайдер
"""
from __future__ import annotations

import argparse
import sys

from . import __version__


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows console does not default to UTF-8
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass  # Intentional: stream without reconfigure (mocked in tests or pythonw without console) — leave encoding unchanged
    ap = argparse.ArgumentParser(prog="apogeus")
    ap.add_argument("--home", required=True, help="папка экземпляра (config/, secrets/, data/)")
    ap.add_argument("--provider", help="переопределить provider.kind (echo для проверок без модели)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    chat = sub.add_parser("chat", help="локальная консоль владельца")
    chat.add_argument("--theme", choices=("domestic", "midnight"), default="midnight",
                      help="палитра для светлого (domestic) или тёмного (midnight) терминала")
    say = sub.add_parser("say")
    say.add_argument("text")
    sub.add_parser("check")
    sub.add_parser("version")
    sub.add_parser("pair", help="привязать чат владельца: напиши боту, затем запусти")
    args = ap.parse_args(argv)

    if args.cmd == "version":
        print(__version__)
        return 0

    if args.cmd == "pair":
        return pair(args.home)

    from pathlib import Path
    if args.cmd == "run" and (Path(args.home) / "config/owner-channel.json").is_file():
        from bridge.__main__ import run_configured
        run_configured(args.home, args.provider)
        return 0

    from .app import App
    app = App(args.home, send=print, provider_kind=args.provider)

    if args.cmd == "check":
        print(app.assistant.status())
        return 1 if app.registry.errors else 0
    if args.cmd == "say":
        reply = app.assistant.handle_full(args.text)
        print(reply.text)
        if reply.files:  # In console mode, files are written to data/outbox/
            out = app.cfg.data_dir / "outbox"
            out.mkdir(parents=True, exist_ok=True)
            for f in reply.files:
                (out / f.name).write_bytes(f.data)
                print(f"[файл] {out / f.name}")
        return 0
    if args.cmd == "chat":
        from .channels.terminal import Terminal
        return Terminal(app, args.theme).run()
    if args.cmd == "run":
        if not app.messenger_id:
            print("Мессенджер выключен: работаю без канала (плановые задачи, уведомления копятся)",
                  file=sys.stderr)
        app.run()
    return 0


def pair(home) -> int:
    from .channels.telegram_pair import pair as pair_telegram
    return pair_telegram(home)


if __name__ == "__main__":
    sys.exit(main())

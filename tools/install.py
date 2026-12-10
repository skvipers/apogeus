"""Создаёт дом экземпляра: python tools/install.py --home D:\\apogeus-home

Ничего не регистрирует в системе: команду для Планировщика печатает, запускает её владелец.
"""
from __future__ import annotations

import argparse
import filecmp
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TASK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def configure_direct_channel(home: Path, *, add_device: bool):
    channel = home / "config/owner-channel.json"
    if channel.exists():
        config = json.loads(channel.read_text(encoding="utf-8-sig"))
        if config.get("mode", "locugard" if "identity_origin" in config else "direct") != "direct":
            raise ValueError(f"В {channel} уже настроен другой канал владельца.")
    devices = home / "config/owner-devices"
    devices.mkdir(exist_ok=True)
    if add_device or not any(devices.glob("*.sha256")):
        device = secrets.token_hex(16)
        token = f"{device}.{secrets.token_urlsafe(32)}"
        credential = home / "secrets" / f"owner-{device}.token"
        fd = os.open(credential, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(token + "\n")
        (devices / f"{device}.sha256").write_text(hashlib.sha256(token.encode("ascii")).hexdigest(),
                                                   encoding="ascii")
        print(f"Введите в приложении токен нового устройства из файла {credential}.")
    if not channel.exists():
        with channel.open("x", encoding="utf-8") as out:
            json.dump({"mode": "direct", "host": "127.0.0.1", "port": 8766}, out, indent=2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", required=True)
    ap.add_argument("--local-channel", action="store_true", help="настроить прямой доступ приложения к Owner API")
    ap.add_argument("--add-owner-device", action="store_true", help="создать отдельный токен прямого доступа для устройства")
    ap.add_argument("--task-name", default="ApogeusSupervisor",
                    help="имя задачи Планировщика Windows (для нескольких инстансов)")
    ap.add_argument("--update-supervisor", action="store_true", help="заменить supervisor.py в доме")
    args = ap.parse_args()
    if not TASK_NAME_RE.fullmatch(args.task_name):
        print("Некорректное --task-name: допустимы латиница, цифры, _, . и -.", file=sys.stderr)
        return 1
    home = Path(args.home).resolve()

    for d in ("config", "secrets", "data", "releases", "backups"):
        (home / d).mkdir(parents=True, exist_ok=True)
    if args.local_channel or args.add_owner_device:
        try:
            configure_direct_channel(home, add_device=args.add_owner_device)
        except (ValueError, OSError) as exc:
            print(f"Не удалось настроить прямой доступ: {exc}", file=sys.stderr)
            return 1
    cfg = home / "config" / "apogeus.toml"
    if not cfg.exists():
        sys.path.insert(0, str(REPO))
        from apogeus.modsystem.registry import initialize_custom_modules
        initialize_custom_modules(home, REPO / "modules")
        shutil.copy(REPO / "config" / "apogeus.example.toml", cfg)
        print(f"Создан {cfg}")
    env = home / "secrets" / "telegram.env"
    if not env.exists():
        env.write_text("# Токен бота от @BotFather (отдельный бот для этого экземпляра)\nTELEGRAM_TOKEN=\n",
                       encoding="utf-8")
        print(f"Создан {env} (только для подключения Telegram)")

    sup_src, sup_dst = REPO / "tools" / "supervisor.py", home / "supervisor.py"
    if not sup_dst.exists():
        shutil.copy(sup_src, sup_dst)
        print(f"Сторож установлен: {sup_dst}")
    elif not filecmp.cmp(sup_src, sup_dst, shallow=False):
        if args.update_supervisor:
            shutil.copy(sup_src, sup_dst)
            print("Сторож обновлён.")
        else:
            print("В репозитории новая версия сторожа. Обновить: --update-supervisor")

    pyw = Path(sys.executable).with_name("pythonw.exe")
    runner = pyw if pyw.exists() else Path(sys.executable)
    print("\nДальше:")
    print("  1. Запустить сторожа при входе в систему (PowerShell, один раз):")
    print(f"     $a = New-ScheduledTaskAction -Execute '{runner}' -Argument '\"{sup_dst}\" --home \"{home}\"'"
          f" -WorkingDirectory '{home}'")
    print("     $t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME")
    # By default Task Scheduler kills tasks after 72 hours and skips running on battery
    print("     $s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries"
          " -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)"
          " -MultipleInstances IgnoreNew")
    print(f"     Register-ScheduledTask {args.task_name} -Action $a -Trigger $t -Settings $s")
    print(f"     Start-ScheduledTask {args.task_name}")
    print(f'  2. Выкатить релиз: python tools/deploy.py --home "{home}" --tag <тег> --wait')
    if args.local_channel or args.add_owner_device:
        print("  3. В приложении выберите прямое подключение и введите токен своего устройства.")
    else:
        print("  3. Для приложения доступно прямое подключение (--local-channel) или вход через LocuGard.")
    print("     Адрес сервера и порядок настройки описаны в README.ru.md, раздел «Быстрый старт».")
    print(f"  Остановить: создать файл {home / 'STOP'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

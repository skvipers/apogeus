"""Модуль «Система»: мониторинг свободного места на дисках, команда /disk и сигналы в инициативу."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import string
from pathlib import Path

LOW_GB = 25  # Default low-disk warning threshold (GB)

DEFAULTS = {
    "low_gb": LOW_GB,
    "ignore_drives": [],
    "notify_low_disk": True,
}
EDITABLE_KEYS = ("low_gb", "ignore_drives", "notify_low_disk")


def drives():
    if os.name == "nt":
        return [f"{c}:\\" for c in string.ascii_uppercase if os.path.exists(f"{c}:\\")]
    return ["/"]


def free_gb(path):
    u = shutil.disk_usage(path)
    return u.free / 2**30, u.total / 2**30


def _norm_drive(s: str) -> str:
    return str(s or "").strip().upper().rstrip("\\/")


def load_config(raw) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    if not isinstance(raw, dict):
        return cfg
    low = raw.get("low_gb")
    if isinstance(low, (int, float)) and not isinstance(low, bool) and math.isfinite(low) and 1 <= float(low) <= 5000:
        cfg["low_gb"] = round(float(low), 1)
    if isinstance(raw.get("ignore_drives"), list):
        cfg["ignore_drives"] = [str(x).strip() for x in raw["ignore_drives"] if str(x).strip()]
    if isinstance(raw.get("notify_low_disk"), bool):
        cfg["notify_low_disk"] = raw["notify_low_disk"]
    return cfg


def format_config(cfg: dict) -> str:
    ign = ", ".join(cfg["ignore_drives"]) or "нет"
    return "\n".join([
        "Настройки мониторинга дисков:",
        f"• Порог предупреждения (low_gb): {cfg['low_gb']:g} ГБ",
        f"• Игнорируемые разделы (ignore_drives): {ign}",
        f"• Сигналы в инициативу (notify_low_disk): {'да' if cfg['notify_low_disk'] else 'нет'}",
        "Изменить: /disk set low_gb 30 · /disk set ignore_drives E:\\ · /disk set notify_low_disk нет",
    ])


def apply_setting(raw: dict, key: str, value: str) -> tuple[dict | None, str]:
    data = dict(raw) if isinstance(raw, dict) else {}
    k = key.strip().lower()
    v = value.strip()
    if k == "low_gb":
        try:
            num = float(v.replace(",", "."))
        except ValueError:
            return None, "Для low_gb нужно число от 1 до 5000 (ГБ)."
        if not math.isfinite(num) or not 1 <= num <= 5000:
            return None, "Для low_gb нужно число от 1 до 5000 (ГБ)."
        data[k] = round(num, 1)
        return data, f"Порог предупреждения по дискам: {data[k]:g} ГБ."
    if k == "ignore_drives":
        if v.lower() in ("", "none", "нет", "off", "clear"):
            data[k] = []
            return data, "Список игнорируемых разделов очищен."
        items = [x.strip() for x in re.split(r"[,\s]+", v) if x.strip()]
        data[k] = items
        return data, f"Игнорируемые разделы: {', '.join(items)}."
    if k == "notify_low_disk":
        low = v.lower()
        if low in ("true", "1", "yes", "да", "on", "вкл"):
            data[k] = True
            return data, "Сигналы о малом месте на дисках включены."
        if low in ("false", "0", "no", "нет", "off", "выкл"):
            data[k] = False
            return data, "Сигналы о малом месте на дисках выключены."
        return None, "Для notify_low_disk укажи да или нет."
    return None, f"Неизвестный ключ «{key}». Доступно: {', '.join(EDITABLE_KEYS)}."


def disk_usage_snapshot(ignore: list[str] | tuple[str, ...] = ()) -> list[tuple[str, float]]:
    ignored = {_norm_drive(x) for x in ignore if _norm_drive(x)}
    out: list[tuple[str, float]] = []
    for d in drives():
        if _norm_drive(d) in ignored:
            continue
        try:
            free, _total = free_gb(d)
            out.append((d, free))
        except OSError:
            continue
    return out


def setup(api):
    cfg_path = Path(api.data_dir) / "config.json"

    def load_cfg_raw() -> dict:
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_cfg_raw(data: dict):
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(cfg_path)

    def config() -> dict:
        return load_config(load_cfg_raw())

    if hasattr(api, "expose"):
        api.expose("system.disk_usage", lambda: disk_usage_snapshot(config()["ignore_drives"]))
    if hasattr(api, "provide"):
        api.provide("config:system", config)

    @api.command("disk", "свободное место на дисках: /disk · config · set <ключ> <знач>")
    def disk(args):
        raw_args = (args or "").strip()
        parts = raw_args.split(None, 2)
        sub = parts[0].lower() if parts else ""
        cfg = config()
        if sub in ("config", "settings", "настройки"):
            return format_config(cfg)
        if sub == "set":
            if len(parts) < 3:
                return "Пример: /disk set low_gb 30 · /disk set ignore_drives E:\\"
            updated, msg = apply_setting(load_cfg_raw(), parts[1], parts[2])
            if updated is not None:
                save_cfg_raw(updated)
            return msg
        ignored = {_norm_drive(x) for x in cfg["ignore_drives"]}
        low = cfg["low_gb"]
        lines = []
        for d in drives():
            if _norm_drive(d) in ignored:
                continue
            try:
                free, total = free_gb(d)
            except OSError:
                continue
            mark = " ⚠" if free < low else ""
            lines.append(f"{d} свободно {free:.1f} из {total:.0f} ГБ{mark}")
        return "\n".join(lines) or "Дисков не нашёл."

    @api.every(1800, "disk_check")
    def disk_check():
        if not hasattr(api, "signal"):
            return
        cfg = config()
        if not cfg["notify_low_disk"]:
            return
        low = cfg["low_gb"]
        for d, free in disk_usage_snapshot(cfg["ignore_drives"]):
            if free < low:
                api.signal("disk", f"На {d} осталось {free:.1f} ГБ (порог {low:g}).", key=f"disk:{d[:1]}")

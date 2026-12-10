"""Небольшие JSON-хранилища модулей: безопасные значения по умолчанию, карантин и атомарная запись."""
from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path
from typing import Callable


class JsonStore:
    def __init__(self, path, default, normalize: Callable[[object], object] | None = None):
        self.path = Path(path)
        self.default = default
        self.normalize = normalize

    def _fresh(self):
        return copy.deepcopy(self.default)

    def _quarantine(self, why: str):
        try:
            bad = self.path.with_name(self.path.name + ".bad")
            if self.path.exists() and not bad.exists():
                bad.write_bytes(self.path.read_bytes())
            with self.path.with_name("load_errors.log").open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {self.path.name}: {why}; "
                        f"начато с пустого, копия в {self.path.name}.bad\n")
        except OSError:
            pass

    def load(self):
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self._fresh()
        except (OSError, ValueError) as e:
            self._quarantine(f"не прочитался ({type(e).__name__})")
            return self._fresh()
        try:
            return self.normalize(value) if self.normalize else value
        except (TypeError, ValueError):
            self._quarantine("неожиданный формат")
            return self._fresh()

    def save(self, value):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.2)


def _normalize_items(value) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("items"), list):
        raise ValueError("ожидался объект со списком items")
    if any(not isinstance(item, dict) for item in value["items"]):
        raise ValueError("элемент items должен быть объектом")
    value.setdefault("next", 1 + max([item.get("id", 0) for item in value["items"]] + [0]))
    return value


def item_store(path) -> JsonStore:
    return JsonStore(path, {"next": 1, "items": []}, _normalize_items)

"""Пауза (/stop, /start): бот не делает ничего по своей инициативе, но слушает команды владельца.

Состояние — state/pause.json (переживает перезапуск), каждое переключение — строка в logs/pause.log.
Что остаётся работать в паузе, решает вызывающий (App.tick): см. ALLOWED_JOBS.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

# Module scheduled jobs that still run while paused: date reminders (default choice;
# remove the ID here to disable during pause).
ALLOWED_JOBS = frozenset({"reminders"})


class Pause:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "state" / "pause.json"
        self.log_path = data_dir / "logs" / "pause.log"

    def _state(self) -> dict:
        try:
            st = json.loads(self.path.read_text(encoding="utf-8"))
            return st if isinstance(st, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:  # Corrupted file must neither crash the bot nor silently unpause
            self._log(f"не прочитан {self.path.name}: {e}; считаю, что пауза включена")
            return {"paused": True, "told": True}

    def _save(self, st: dict):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def _log(self, text: str):
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")

    @property
    def paused(self) -> bool:
        return bool(self._state().get("paused"))

    def stop(self) -> bool:
        """Включить паузу. False — уже на паузе."""
        if self.paused:
            return False
        self._save({"paused": True, "since": round(time.time()), "told": False})
        self._log("пауза: включена (/stop)")
        return True

    def start(self) -> bool:
        """Снять паузу. False — паузы не было."""
        if not self.paused:
            return False
        self._save({"paused": False})
        self._log("пауза: снята (/start)")
        return True

    def take_notice(self) -> bool:
        """True ровно один раз за паузу: пора сказать владельцу, что обычный текст не обрабатывается."""
        st = self._state()
        if not st.get("paused") or st.get("told"):
            return False
        st["told"] = True
        self._save(st)
        return True

    def skipped(self, what: str):
        """Что-то не сделано из-за паузы — в журнал (тишина в логе не должна означать «всё работало»)."""
        self._log(f"пропущено в паузе: {what}")

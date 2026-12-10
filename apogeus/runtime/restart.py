"""Перезапуск сервиса по кнопке владельца (/restart).

Сторож (tools/supervisor.py) держит процесс запущенным: процесс сам завершается — сторож поднимает его снова
через несколько секунд. Поэтому перезапуск = аккуратный выход основного цикла. Своего пути у сторожа для этого
нет (его не меняем): выход он считает падением — первая пауза 5 с, третья подряд за 10 минут даёт его сообщение.

Последовательность: /restart → ASK (кнопка «Перезапустить») → после «да» отметка state/restart.json и флаг
`requested` → цикл досылает outbox и выходит → сторож запускает заново → при старте, когда Telegram готов, одно
сообщение «Сервис поднят, vX.Y.Z» и отметка снимается. Журнал — logs/service.log (строки «перезапуск по кнопке: …»).

Отказ без вопроса: нет сторожа (нет deploy.json в доме — некому поднять) или идёт испытательный срок выкатки
(выход в это время сторож примет за неудачную выкатку и откатит релиз)."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from ..permissions import Action, Level, Risk

LOG_PREFIX = "перезапуск по кнопке: "


class Restarter:
    def __init__(self, home: Path, data_dir: Path, version: str, on_error=None):
        self.home = Path(home)
        self.state_path = Path(data_dir) / "state" / "restart.json"
        self.log_path = Path(data_dir) / "logs" / "service.log"
        self.version = version
        self.on_error = on_error or (lambda where, text: None)
        self.requested = False
        self.busy = lambda: []  # What would be interrupted by a restart (lines for the confirmation prompt); set by App

    def log(self, text: str):
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + LOG_PREFIX + text + "\n")
        except OSError as e:
            self.on_error("restart", f"service.log: {type(e).__name__}: {e}")

    def blocker(self) -> tuple[str, str] | None:
        """Почему перезапуск сейчас нельзя: (код для журнала, текст владельцу) или None."""
        p = self.home / "deploy.json"
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return "нет сторожа", "Перезапуск работает только под сторожем, а здесь его нет: сервис просто остановится."
        except (OSError, ValueError) as e:
            self.on_error("restart", f"deploy.json: {type(e).__name__}: {e}")
            return ("deploy.json не прочитан",
                    "Не прочитал состояние выкатки, перезапуск не начинаю. Подробности в журнале ошибок.")
        pending = st.get("pending")
        if isinstance(pending, dict) and pending.get("tag"):
            return ("идёт проверка выкатки",
                    f"Сейчас идёт проверка выкатки {pending['tag']}: перезапуск сторож примет за сбой и откатит "
                    "версию. Подожди пару минут, придёт «Выкатка прошла».")
        if (self.home / "STOP").exists():
            return "сторож останавливается", "Сторож останавливается, поднимать сервис будет некому."
        return None

    def command(self, permissions) -> str:
        """/restart: отказ строкой или вопрос (ConfirmText с кнопкой «Перезапустить»)."""
        from ..channels.contacts import ConfirmText
        if self.requested:
            return "Уже перезапускаюсь."
        why = self.blocker()
        if why:
            self.log("отказ: " + why[0])
            return why[1]
        busy = [b for b in self.busy() if b]
        action = Action(name="core.restart", level=Level.ASK, risk=Risk.HIGH, terse=True,
                        description="перезапустить сервис APOGEUS", run=self.request)
        o = permissions.submit(action)
        if o.status != "pending":
            return o.text
        text = f"Перезапустить сервис этого экземпляра?\nСейчас {self.version}. Перерыв около 15 секунд."
        if busy:
            text += "\nОборвётся: " + "; ".join(busy) + "."
        return ConfirmText(text, o.pending_id, yes_label="Перезапустить")

    def request(self) -> str:
        """«Да» владельца: проверка ещё раз (за время вопроса могла начаться выкатка), отметка на диск, флаг."""
        why = self.blocker()
        if why:
            self.log("отказ после «да»: " + why[0])
            return why[1]
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps({"ts": round(time.time(), 1), "from": self.version}),
                                   encoding="utf-8")
        self.requested = True
        self.log(f"выход {self.version}")
        return "Перезапускаю."

    def take_started(self, persist=None) -> str | None:
        """При старте: был перезапуск по кнопке — текст «поднят» (один раз), отметка снимается."""
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            st = json.loads(raw)
            if not isinstance(st, dict):
                raise ValueError("ожидался объект")
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            self.on_error("restart", f"restart.json: {type(e).__name__}: {e}")
            raw = ""
            st = {}
        gap = time.time() - float(st.get("ts") or 0)
        prev = st.get("from")
        text = f"Сервис поднят, {self.version}"
        if prev and prev != self.version:
            text += f" (был {prev})"
        if 1 <= gap < 3600:
            text += f", перерыв {gap:.0f} с"
        if persist is not None:
            source = "restart:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
            persist(source, text)
        try:
            self.state_path.unlink()
        except OSError as e:
            self.on_error("restart", f"restart.json не удалился: {type(e).__name__}: {e}")
        self.log(f"поднят {self.version}" + (f" через {gap:.0f} с" if 0 < gap < 86400 else ""))
        return text + "."

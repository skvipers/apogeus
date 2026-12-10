"""Хвосты: незакрытые нити разговора, к которым ассистент должен вернуться сам.

Модель оставляет хвост директивой `@followup <дней|ДД.ММ> | <к чему вернуться>` и закрывает `@followup done N`.
В срок хвост попадает в обход («Инициатива» читает этот же файл) — и ассистент пишет первым.
Без этого всё незакрытое («проверь статус ИП», «как починишь — поставь») жило только в ленте и
всплывало, лишь когда владелец напоминал сам.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
from pathlib import Path

MAX_OPEN = 20
MAX_DAYS = 120
TEXT_MAX = 300
FOLLOWUP_RE = re.compile(r"^@followup[ \t]+(done[ \t]+№?\d+|\d{1,2}\.\d{1,2}(?:\.\d{4})?|\d{1,3})"
                         r"[ \t]*(?:\|[ \t]*([^\n]+))?[ \t]*$", re.MULTILINE)
PER_REPLY = 2
# Follow-up waits for deploy if text mentions deployment and a proposal number (e.g. 'after deploy #74 run ...')
WAITS_DEPLOY_RE = re.compile(r"выкат", re.IGNORECASE)
PROPOSAL_NO_RE = re.compile(r"№\s*(\d+)")


class Followups:
    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict:
        try:
            st = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(st, dict) and isinstance(st.get("items"), list):
                return st
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            pass  # Corrupted file: start from an empty list (follow-ups are recoverable from history),
            # but do not hide the failure — the save below overwrites it and the next add surfaces a warning
        return {"next": 1, "items": []}

    def _save(self, st: dict):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        for i in range(5):  # Windows: the 'initiative' module may be reading this file concurrently
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                if i == 4:
                    raise
                time.sleep(0.2)

    @staticmethod
    def parse_due(spec: str, today: dt.date) -> dt.date | None:
        spec = spec.strip()
        if spec.isdigit():
            n = int(spec)
            return today + dt.timedelta(days=n) if n <= MAX_DAYS else None
        m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?", spec)
        if not m:
            return None
        try:
            d = dt.date(int(m.group(3) or today.year), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
        if not m.group(3) and d < today:  # '05.01' in December refers to the next year
            d = d.replace(year=today.year + 1)
        return d if today <= d <= today + dt.timedelta(days=MAX_DAYS) else None

    def open_items(self) -> list[dict]:
        return [i for i in self._load()["items"] if not i.get("done")]

    def add(self, spec: str, text: str, today: dt.date | None = None) -> str:
        today = today or dt.date.today()
        text = " ".join((text or "").split())[:TEXT_MAX]
        due = self.parse_due(spec, today)
        if not text:
            return "хвост не записан: нет текста после «|»"
        if due is None:
            return f"хвост не записан: срок «{spec}» не понят (дней до {MAX_DAYS} или ДД.ММ)"
        st = self._load()
        open_now = [i for i in st["items"] if not i.get("done")]
        if any(i["text"].casefold() == text.casefold() for i in open_now):
            return "такой хвост уже есть"
        if len(open_now) >= MAX_OPEN:
            return f"хвост не записан: открытых уже {MAX_OPEN} — сначала закрой лишние (@followup done N)"
        item = {"id": st["next"], "due": due.isoformat(), "text": text, "created": today.isoformat()}
        st["next"] += 1
        st["items"] = (st["items"] + [item])[-200:]
        self._save(st)
        return f"хвост №{item['id']} на {due:%d.%m}: {text}"

    def close(self, fid: int, today: dt.date | None = None) -> str:
        st = self._load()
        for i in st["items"]:
            if i["id"] == fid and not i.get("done"):
                i["done"] = (today or dt.date.today()).isoformat()
                self._save(st)
                return f"хвост №{fid} закрыт"
        return f"хвоста №{fid} среди открытых нет"

    def waiting_for_deploy(self) -> list[tuple[dict, list[int]]]:
        """Открытые, ещё не разбуженные хвосты, которые ждут выкатки: [(хвост, номера предложений)]."""
        out = []
        for i in self.open_items():
            if i.get("woken") or not WAITS_DEPLOY_RE.search(i["text"]):
                continue
            nums = [int(n) for n in PROPOSAL_NO_RE.findall(i["text"])]
            if nums:
                out.append((i, nums))
        return out

    def wake(self, fid: int, today: dt.date | None = None):
        """Хвост поднят раньше срока (дождался события): второй раз по тому же событию не будится."""
        st = self._load()
        for i in st["items"]:
            if i["id"] == fid:
                i["woken"] = (today or dt.date.today()).isoformat()
                self._save(st)
                return

    def apply(self, text: str, *, allowed_closures: set[int] | None = None) -> tuple[str, list[str]]:
        """Вынимает директивы из ответа модели. Возвращает (текст без них, пометки владельцу)."""
        notes = []
        for spec, body in FOLLOWUP_RE.findall(text)[:PER_REPLY]:
            if spec.startswith("done"):
                fid = int(re.sub(r"\D", "", spec))
                if allowed_closures is None or fid in allowed_closures:
                    notes.append(self.close(fid))
            elif allowed_closures is None:
                notes.append(self.add(spec, body))
        return FOLLOWUP_RE.sub("", text).strip(), notes

    def finish_report(self, text: str, proposal_id: int | None) -> str:
        allowed = set()
        if proposal_id is not None and "@followup" in text:
            allowed = {i["id"] for i in self.open_items() if str(proposal_id) in PROPOSAL_NO_RE.findall(i["text"])}
        return self.apply(text, allowed_closures=allowed)[0]

    def prompt(self, today: dt.date | None = None) -> str:
        today = today or dt.date.today()
        rows = []
        for i in sorted(self.open_items(), key=lambda x: x["due"]):
            late = " — СРОК ПОДОШЁЛ" if i["due"] <= today.isoformat() else ""
            rows.append(f"- №{i['id']} до {dt.date.fromisoformat(i['due']):%d.%m}{late}: {i['text']}")
        return "Открытые хвосты:\n" + "\n".join(rows) if rows else "Открытых хвостов нет."

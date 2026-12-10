"""Данные операций и сериализация отчётов для устойчивой доставки."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from base64 import b64decode, b64encode
from dataclasses import dataclass


@dataclass(frozen=True)
class Operation:
    kind: str
    args: tuple
    body: bytes | None = None


def encode_report(reply) -> str:
    details = {}
    for name in ("record", "source", "system_notes", "file_caption", "cmd_buttons", "triage", "reflect_raw", "nb_reflection", "requested_followup"):
        if hasattr(reply, name):
            details[name] = getattr(reply, name)
    for name in ("pdf_src", "source_html"):
        if pair := getattr(reply, name, None):
            details[name] = (pair[0], b64encode(pair[1]).decode("ascii"))
    return json.dumps({
        "text": reply.text,
        "buttons": reply.buttons,
        "cards": getattr(reply, "cards", []),
        "files": [(f.name, b64encode(f.data).decode("ascii"), f.kind) for f in reply.files],
        "details": details,
    }, ensure_ascii=False)


def decode_report(payload: str):
    from ..assistant import Reply
    from ..media.attachments import Attachment

    data = json.loads(payload)
    files = [Attachment(name, b64decode(body), kind) for name, body, kind in data["files"]]
    reply = Reply(data["text"], files, data["buttons"], cards=data.get("cards", []))
    for name, value in data["details"].items():
        if name in ("pdf_src", "source_html"):
            value = (value[0], b64decode(value[1]))
        setattr(reply, name, value)
    return reply


class DeliveryStore:
    def __init__(self, path: Path, legacy_offset: Path, account: str):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cursor (
                    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                    account TEXT NOT NULL,
                    next_offset INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbox (
                    id INTEGER PRIMARY KEY,
                    payload TEXT,
                    status TEXT NOT NULL DEFAULT 'ready',
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS outgoing (
                    id INTEGER PRIMARY KEY,
                    source TEXT NOT NULL,
                    part INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    args TEXT NOT NULL,
                    body BLOB,
                    status TEXT NOT NULL DEFAULT 'ready',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    due REAL NOT NULL DEFAULT 0,
                    message_id INTEGER,
                    error TEXT,
                    UNIQUE(source, part)
                );
                CREATE INDEX IF NOT EXISTS outgoing_ready ON outgoing(status, due);
                CREATE INDEX IF NOT EXISTS inbox_ready ON inbox(status, id);
                CREATE TABLE IF NOT EXISTS report (
                    id INTEGER PRIMARY KEY,
                    event_key TEXT UNIQUE,
                    payload TEXT,
                    status TEXT NOT NULL DEFAULT 'ready',
                    error TEXT
                );
            """)
            with db:
                row = db.execute("SELECT account FROM cursor WHERE singleton = 1").fetchone()
                if row is None:
                    try:
                        offset = int(legacy_offset.read_text(encoding="ascii"))
                    except FileNotFoundError:
                        offset = 0
                    if offset < 0:
                        raise ValueError("telegram_offset.txt: отрицательное смещение")
                    db.execute("INSERT INTO cursor VALUES (1, ?, ?)", (account, offset))
                elif row[0] != account:
                    raise RuntimeError("Хранилище доставки принадлежит другому Telegram-боту")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @contextmanager
    def runtime_lock(self):
        """Один процесс опрашивает и восстанавливает очередь этого дома."""
        with self.path.with_suffix(".lock").open("a+b") as handle:
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                raise RuntimeError("Очередь Telegram уже обслуживает другой процесс") from e
            yield

    def next_offset(self) -> int:
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            return db.execute("SELECT next_offset FROM cursor WHERE singleton = 1").fetchone()[0]

    def summary(self) -> str:
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            counts = db.execute("""
                SELECT
                    (SELECT count(*) FROM inbox WHERE status IN ('ready', 'running')),
                    (SELECT count(*) FROM report WHERE status IN ('ready', 'preparing', 'running')),
                    (SELECT count(*) FROM outgoing WHERE status IN ('ready', 'sending')),
                    (SELECT count(*) FROM inbox WHERE status = 'review')
                        + (SELECT count(*) FROM report WHERE status = 'review')
                        + (SELECT count(*) FROM outgoing WHERE status = 'review'),
                    (SELECT count(*) FROM outgoing WHERE status = 'failed')
            """).fetchone()
        inbound, reports, outbound, review, failed = counts
        return (f"Доставка Telegram: входящих {inbound}, отчётов {reports}, исходящих частей {outbound}, "
                f"на проверке {review}, отклонённых частей {failed}")

    def receive(self, updates: list[dict], callback_receipts=()):
        if not updates:
            return
        rows = [(entry["update_id"], json.dumps(entry, ensure_ascii=False)) for entry in updates]
        if any(type(update_id) is not int for update_id, _ in rows):
            raise ValueError("getUpdates: update_id должен быть целым числом")
        next_offset = max(update_id for update_id, _ in rows) + 1
        with self._transaction() as db:
            db.executemany("INSERT OR IGNORE INTO inbox (id, payload) VALUES (?, ?)", rows)
            for update_id, callback_id in callback_receipts:
                operation = Operation("callback", ("answerCallbackQuery", {
                    "callback_query_id": callback_id, "text": "Принято",
                }))
                self._enqueue(db, f"callback:{update_id}", [operation])
            db.execute("UPDATE cursor SET next_offset = max(next_offset, ?)", (next_offset,))

    def claim_update(self):
        with self._transaction() as db:
            row = db.execute("SELECT id, payload FROM inbox WHERE status = 'ready' ORDER BY id LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE inbox SET status = 'running' WHERE id = ?", (row[0],))
                return row[0], json.loads(row[1])
        return None

    def finish_update(self, update_id: int, operations: list[Operation]):
        with self._transaction() as db:
            self._enqueue(db, f"update:{update_id}", operations)
            db.execute("UPDATE inbox SET status = 'done', payload = NULL WHERE id = ?", (update_id,))

    def review_update(self, update_id: int, reason: str):
        with self._transaction() as db:
            db.execute("UPDATE inbox SET status = 'review', error = ? WHERE id = ?", (reason, update_id))

    def save_report(self, payload: str, *, event_key=None, preparing=False):
        with self._transaction() as db:
            saved = db.execute("INSERT OR IGNORE INTO report (event_key, payload, status) VALUES (?, ?, ?)",
                               (event_key, payload, "preparing" if preparing else "ready"))
            return saved.lastrowid if saved.rowcount else None

    def finish_preparing_report(self, report_id: int, payload: str):
        with self._transaction() as db:
            db.execute("UPDATE report SET payload = ?, status = 'ready' WHERE id = ? AND status = 'preparing'",
                       (payload, report_id))

    def claim_report(self):
        with self._transaction() as db:
            row = db.execute("SELECT id, payload FROM report WHERE status = 'ready' ORDER BY id LIMIT 1").fetchone()
            if row:
                db.execute("UPDATE report SET status = 'running' WHERE id = ?", (row[0],))
            return row

    def finish_report(self, report_id: int, operations: list[Operation]):
        with self._transaction() as db:
            self._enqueue(db, f"report:{report_id}", operations)
            db.execute("UPDATE report SET status = 'done', payload = NULL WHERE id = ?", (report_id,))

    def review_report(self, report_id: int, reason: str):
        with self._transaction() as db:
            db.execute("UPDATE report SET status = 'review', error = ? WHERE id = ?", (reason, report_id))

    @staticmethod
    def _enqueue(db, source: str, operations: list[Operation]):
        if db.execute("SELECT 1 FROM outgoing WHERE source = ? LIMIT 1", (source,)).fetchone():
            return
        db.executemany(
            "INSERT INTO outgoing (source, part, kind, args, body) VALUES (?, ?, ?, ?, ?)",
            ((source, index, op.kind, json.dumps(op.args, ensure_ascii=False), op.body)
             for index, op in enumerate(operations)),
        )

    def enqueue(self, source: str, operations: list[Operation]) -> bool:
        with self._transaction() as db:
            self._enqueue(db, source, operations)
            return db.total_changes > 0

    def claim_operation(self, now: float, *, callbacks=False):
        with self._transaction() as db:
            row = db.execute("""
                SELECT o.id, o.attempts, o.kind, o.args, o.body
                FROM outgoing o
                WHERE o.status = 'ready' AND o.due <= ?
                  AND (o.kind = 'callback') = ?
                  AND NOT EXISTS (
                    SELECT 1 FROM outgoing p
                    WHERE p.source = o.source AND p.part < o.part AND p.status IN ('ready', 'sending', 'review')
                  )
                ORDER BY o.id LIMIT 1
            """, (now, callbacks)).fetchone()
            if row:
                number, attempts, kind, args, body = row
                db.execute("UPDATE outgoing SET status = 'sending', attempts = attempts + 1 WHERE id = ?", (number,))
                return number, attempts + 1, Operation(kind, tuple(json.loads(args)), body)
        return None

    def operation_result(self, number: int, status: str, *, message_id=None, error=None, due=0):
        with self._transaction() as db:
            db.execute("""
                UPDATE outgoing SET status = ?, message_id = ?, error = ?, due = ?,
                    body = CASE WHEN ? IN ('sent', 'failed') THEN NULL ELSE body END,
                    args = CASE WHEN ? IN ('sent', 'failed') THEN '[]' ELSE args END
                WHERE id = ?
            """, (status, message_id, error, due, status, status, number))

    def recover(self) -> dict[str, int]:
        """Не повторять незавершённый внешний вызов или произвольное действие."""
        with self._transaction() as db:
            db.execute("UPDATE report SET status = 'ready' WHERE status = 'preparing'")
            batches = (("inbox", "running"), ("report", "running"), ("outgoing", "sending"))
            return {table: db.execute(
                f"UPDATE {table} SET status = 'review', error = ? WHERE status = ?",
                ("перезапуск в процессе операции", status),
            ).rowcount for table, status in batches}

    def send_one(self, telegram, on_error, *, now=None, callbacks=False) -> bool:
        from apogeus.gateway import Blocked, GatewayError
        from .telegram import TelegramError

        now = time.time() if now is None else now
        job = self.claim_operation(now, callbacks=callbacks)
        if job is None:
            return False
        number, attempts, operation = job
        try:
            response = telegram.execute(operation) or {}
        except TelegramError as e:
            if (e.status == 429 or e.status >= 500) and attempts < 8:
                delay = e.retry_after or min(5 * 2 ** (attempts - 1), 300)
                self.operation_result(number, "ready", error=str(e), due=now + delay)
            else:
                self.operation_result(number, "failed", error=str(e))
            if not (e.status == 400 and (operation.kind == "callback" or
                                         operation.args[:1] == ("editMessageReplyMarkup",))):
                on_error("telegram_outbox", f"#{number} {e}")
        except Blocked as e:
            self.operation_result(number, "failed", error=str(e))
            on_error("telegram_outbox", f"#{number} {e}")
        except (GatewayError, ValueError) as e:
            # On timeout, Telegram may have accepted the message; do not blindly retry sending.
            self.operation_result(number, "review", error=str(e))
            on_error("telegram_outbox_review", f"#{number} {e}")
        else:
            result = response.get("result")
            message_id = result.get("message_id") if isinstance(result, dict) else None
            self.operation_result(number, "sent", message_id=message_id)
        return True

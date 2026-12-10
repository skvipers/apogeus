"""Локальный журнал задач, сообщений и передачи коммитов агентами."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .external_changes import ordinary, publish, read_request, request_ids

LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}\Z")


def label(value: str) -> str:
    if not LABEL.fullmatch(value):
        raise argparse.ArgumentTypeError("ожидается имя из a-z, 0-9, _ или - (до 40 знаков)")
    return value


def scope(value: str) -> str:
    p = PurePosixPath(value.replace("\\", "/"))
    if not p.parts or p.is_absolute() or ".." in p.parts or ":" in str(p):
        raise argparse.ArgumentTypeError("путь должен быть относительным к репозиторию")
    return p.as_posix().casefold()


class Workspace:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, agent TEXT NOT NULL, files TEXT NOT NULL,
                    status TEXT NOT NULL, result TEXT, updated INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY, sender TEXT NOT NULL, recipient TEXT NOT NULL,
                    task TEXT, body TEXT NOT NULL, ts INTEGER NOT NULL
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.root / "coordination.sqlite3", timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def task(row):
        item = dict(row)
        item["files"] = json.loads(item["files"])
        return item

    def claim(self, task: str, agent: str, files: list[str]):
        files = sorted(set(files))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            active = [self.task(r) for r in db.execute("SELECT * FROM tasks WHERE status='active'")]
            if row := db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone():
                item = self.task(row)
                if item["agent"] == agent and item["files"] == files and item["status"] == "active":
                    return item
                raise ValueError(f"задача {task} уже существует ({item['agent']}, {item['status']})")
            for item in active:
                for left in files:
                    for right in item["files"]:
                        if left == right or left.startswith(right + "/") or right.startswith(left + "/"):
                            raise ValueError(f"{left} пересекается с {right} у {item['agent']} ({item['id']})")
            db.execute("INSERT INTO tasks VALUES (?, ?, ?, 'active', NULL, ?)",
                       (task, agent, json.dumps(files), round(time.time())))
            return self.task(db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone())

    def owned_task(self, task: str, agent: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=? AND agent=?", (task, agent)).fetchone()
            if row is None:
                raise ValueError(f"задача {task} не объявлена агентом {agent}")
            return self.task(row)

    def done(self, task: str, agent: str, result: str):
        if not result.strip() or len(result) > 2500:
            raise ValueError("итог должен занимать от 1 до 2500 знаков")
        with self.connect() as db:
            changes = db.execute("UPDATE tasks SET status='done', result=?, updated=? "
                                 "WHERE id=? AND agent=? AND status='active'",
                                 (result, round(time.time()), task, agent)).rowcount
            if not changes:
                raise ValueError(f"у {agent} нет активной задачи {task}")
        return self.owned_task(task, agent)

    def tasks(self):
        with self.connect() as db:
            return [self.task(r) for r in db.execute(
                "SELECT * FROM tasks ORDER BY (status='active') DESC, updated DESC LIMIT 80")]

    def send(self, sender: str, recipient: str, task: str | None, body: str):
        if not body.strip() or len(body) > 2500:
            raise ValueError("сообщение должно занимать от 1 до 2500 знаков")
        with self.connect() as db:
            row = db.execute("INSERT INTO messages (sender, recipient, task, body, ts) VALUES (?, ?, ?, ?, ?)",
                             (sender, recipient, task, body.strip(), round(time.time())))
            return {"id": row.lastrowid, "to": recipient}

    def messages(self, agent: str, after: int, task: str | None):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM messages WHERE id>? AND recipient IN (?, 'all') "
                              "AND (? IS NULL OR task=?) ORDER BY id LIMIT 80",
                              (after, agent, task, task))
            return [dict(r) for r in rows]

    def submissions(self):
        result = []
        inbox = self.root / "intake"
        for item in request_ids(inbox)[-40:]:
            folder = inbox / item
            try:
                record, _ = read_request(inbox, item)
                receipt = folder / "receipt.json"
                state = {"state": "published"}
                if receipt.exists():
                    ordinary(receipt)
                    state = json.loads(receipt.read_text(encoding="utf-8"))
                    if not isinstance(state, dict):
                        raise ValueError("некорректный receipt.json")
                result.append({"id": item, "agent": record["agent"], "task": record["task"],
                               "commit": record["commit"], **state})
            except (OSError, ValueError) as error:
                result.append({"id": item, "state": "invalid", "error": str(error)[:300]})
        return result


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("claim", "done", "submit"):
        command = sub.add_parser(name)
        command.add_argument("task", type=label)
        command.add_argument("--agent", type=label, required=True)
        if name == "claim":
            command.add_argument("--touch", type=scope, nargs="+", required=True)
        elif name == "done":
            command.add_argument("--result", required=True)
        else:
            command.add_argument("--repo", type=Path, required=True)
            command.add_argument("--base", required=True)
            command.add_argument("--title", required=True)
            command.add_argument("--summary", required=True)
    send = sub.add_parser("send")
    send.add_argument("text")
    send.add_argument("--from", dest="sender", required=True, type=label)
    send.add_argument("--to", type=label, default="all")
    send.add_argument("--task", type=label)
    messages = sub.add_parser("messages")
    messages.add_argument("--agent", required=True, type=label)
    messages.add_argument("--after", type=int, default=0)
    messages.add_argument("--task", type=label)
    sub.add_parser("tasks")
    sub.add_parser("submissions")
    a = parser.parse_args(argv)
    try:
        ws = Workspace(a.workspace.resolve())
        if a.action == "claim":
            result = ws.claim(a.task, a.agent, a.touch)
        elif a.action == "done":
            result = ws.done(a.task, a.agent, a.result)
        elif a.action == "submit":
            ws.owned_task(a.task, a.agent)
            result = publish(ws.root / "intake", a.repo.resolve(), a.base, agent=a.agent, task=a.task,
                             title=a.title, summary=a.summary)
        elif a.action == "send":
            result = ws.send(a.sender, a.to, a.task, a.text)
        elif a.action == "messages":
            result = ws.messages(a.agent, a.after, a.task)
        else:
            result = ws.tasks() if a.action == "tasks" else ws.submissions()
    except (ValueError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

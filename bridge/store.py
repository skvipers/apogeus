"""Durable channel state. Each accepted write and its replay result share a transaction."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4
from urllib.parse import urlsplit


class Fault(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


def require(ok, status=422, code="invalid_value"):
    if not ok:
        raise Fault(status, code)


def utc():
    return datetime.now(timezone.utc).isoformat()


def link_host(url):
    require(isinstance(url, str) and 0 < len(url) <= 2048
            and not any(ch.isspace() or not ch.isprintable() for ch in url))
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        parsed.port  # Validates port number without making a network request
    except ValueError:
        raise Fault(422, "invalid_value") from None
    require(parsed.scheme in ("http", "https") and host and parsed.username is None
            and "\\" not in parsed.netloc)
    return host


class Store:
    def __init__(self, path):
        self.path = path
        with self.tx() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT);
                CREATE TABLE IF NOT EXISTS messages(seq INTEGER PRIMARY KEY,id TEXT UNIQUE,v TEXT);
                CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,v TEXT);
                CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY,v TEXT);
                CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY,v TEXT,body BLOB);
                CREATE TABLE IF NOT EXISTS artifact_links(id TEXT PRIMARY KEY,title TEXT NOT NULL,url TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS requests(k TEXT PRIMARY KEY,signature TEXT,status INTEGER,v TEXT);
                CREATE TABLE IF NOT EXISTS interactive_cards(
                    message_id TEXT NOT NULL, card_id TEXT NOT NULL, state TEXT NOT NULL, pending TEXT,
                    PRIMARY KEY(message_id,card_id)
                );
                CREATE TABLE IF NOT EXISTS jobs(seq INTEGER PRIMARY KEY,id TEXT,state TEXT);
                CREATE TABLE IF NOT EXISTS guest_turns(
                    account TEXT NOT NULL, seq INTEGER NOT NULL, client_key TEXT NOT NULL,
                    text TEXT NOT NULL, reply TEXT, PRIMARY KEY(account,seq), UNIQUE(account,client_key)
                );
            """)
            for key in ("instance_id", "assistant_id", "conversation_id"):
                db.execute(
                    "INSERT OR IGNORE INTO meta VALUES (?,?)", (key, str(uuid4()))
                )
            self.ids = dict(db.execute("SELECT k,v FROM meta WHERE k LIKE '%_id'"))

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    @staticmethod
    def add_link(db, title, url):
        require(isinstance(title, str) and 0 < len(title.strip()) <= 200)
        link_host(url)
        artifact_id = str(uuid4())
        db.execute("INSERT INTO artifact_links VALUES (?,?,?)", (artifact_id, title.strip(), url))
        return dict(id=artifact_id, kind="link", name=title.strip(), url=url)

    @staticmethod
    def emit(db, kind, data):
        db.execute(
            "INSERT INTO events(v) VALUES (?)",
            (json.dumps(dict(type=kind, data=data)),),
        )

        # Offline clients beyond this window recover from a consistent snapshot.
        db.execute("DELETE FROM events WHERE seq <= last_insert_rowid() - 4096")

    def message(
        self,
        db,
        role,
        text,
        origin,
        *,
        files=(),
        parent=None,
        reply_preview=None,
        key=None,
        actions=(),
        cards=(),
        buttons=(),
        created=None,
        status=None,
        source=None,
        author_name=None,
        input_mode=None,
        ui_language=None,
        system_notes=None,
    ):
        seq = db.execute("SELECT coalesce(max(seq),0)+1 FROM messages").fetchone()[0]
        m = dict(
            id=str(uuid4()),
            conversation_id=self.ids["conversation_id"],
            seq=seq,
            role=role,
            text=text,
            origin=origin,
            attachments=list(files),
            reply_to=parent,
            client_key=key,
            action_ids=list(actions),
            cards=list(cards),
            buttons=list(buttons),
            status=status or ("accepted" if role == "owner" else "complete"),
            created_at=created or utc(),
            reaction=None,
        )
        if source is not None:
            m["source"] = source
        if system_notes is not None:
            m["system_notes"] = system_notes
        if input_mode:
            m["input_mode"] = input_mode
        if ui_language:
            m["ui_language"] = ui_language
        if reply_preview:
            m["reply_preview"] = reply_preview
        if author_name:
            m["author_name"] = author_name
        db.execute("INSERT INTO messages VALUES (?,?,?)", (seq, m["id"], json.dumps(m)))
        self.emit(db, "message.created", m)
        return m

    def update(self, db, m):
        db.execute("UPDATE messages SET v=? WHERE id=?", (json.dumps(m), m["id"]))
        self.emit(db, "message.updated", m)

    @staticmethod
    def page(db, before):
        rows = [
            json.loads(v)
            for v, in db.execute(
                "SELECT v FROM messages WHERE seq<? ORDER BY seq DESC LIMIT 51",
                (before,),
            )
        ]
        # Snapshot.actions only contains pending work. Carry the matching decision
        # on historical rows too, including pages loaded after a reconnect.
        for msg in rows[:50]:
            if msg.get("action_ids"):
                details = {}
                for aid in msg["action_ids"]:
                    row = db.execute("SELECT v FROM actions WHERE id=?", (aid,)).fetchone()
                    if row and (action := json.loads(row[0])).get("message_id") == msg["id"]:
                        details[aid] = action
                msg["action_details"] = details
        return dict(
            messages=list(reversed(rows[:50])),
            next_before=str(rows[49]["seq"]) if len(rows) > 50 else None,
        )

    @staticmethod
    def file(db, name, mime, body):
        meta = dict(id=str(uuid4()), name=name, mime_type=mime, size_bytes=len(body))
        db.execute(
            "INSERT INTO files VALUES (?,?,?)", (meta["id"], json.dumps(meta), body)
        )
        return meta


def get(db, table, key):
    assert table in ("messages", "files", "actions")
    row = db.execute(f"SELECT v FROM {table} WHERE id=?", (key,)).fetchone()
    require(row, 404, "not_found")
    return json.loads(row[0])

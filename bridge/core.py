"""Owner channel integrated with the ordinary Apogeus main loop."""

import json
import mimetypes
import os
import queue
import re
import threading
import time
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path

import tomlkit
from apogeus.app import App
from apogeus.assistant import Reply
from apogeus.permissions import PublicRead
from apogeus.config import Config
from apogeus.channels.messenger import ReplyText, format_reply_context
from apogeus.modsystem.api import module_language
from apogeus.media.voice import VoiceError
from apogeus.runtime.notifier import current_message_source

from . import card_actions
from .models_api import ModelsApiMixin
from .modules_api import ModulesApiMixin
from .proposals_api import ProposalsApiMixin
from .workspace_api import WorkspaceApiMixin
from .store import Fault, Store, get, require


class StreamingReply:
    """Publish a plain-text prefix; the assistant owns the canonical final Reply."""

    def __init__(self, store, parent, author_name):
        self.store = store
        self.parent = parent
        self.author_name = author_name
        self.id = None
        self.pending = ""
        self.last_write = 0
        self.blocked = False

    def append(self, chunk):
        if self.blocked or not chunk:
            return
        # Directives and fenced artifacts are interpreted/removed by Assistant._finish.
        marker = re.search(r"[@`]", chunk)
        if marker:
            chunk = chunk[: marker.start()]
            self.blocked = True
        self.pending += chunk
        if self.id is None and not self.pending.strip():
            return
        now = time.monotonic()
        if not self.pending or (
            self.id and now - self.last_write < 0.12 and len(self.pending) < 2048
        ):
            return
        with self.store.tx() as db:
            if self.id is None:
                self.id = self.store.message(
                    db, "assistant", "", "app", parent=self.parent, status="streaming",
                    source={"kind": "agent"}, author_name=self.author_name,
                )["id"]
            partial = get(db, "messages", self.id)
            partial["text"] += self.pending
            db.execute(
                "UPDATE messages SET v=? WHERE id=?", (json.dumps(partial), self.id)
            )
            self.store.emit(db, "message.delta", {"id": self.id, "delta": self.pending})
        self.last_write = now
        self.pending = ""


class _AttachmentError(ValueError):
    """Public feedback for a rejected owner-channel attachment."""


class ChannelApp(WorkspaceApiMixin, ModulesApiMixin, ProposalsApiMixin, ModelsApiMixin, App):
    def __init__(self, home, **kwargs):
        super().__init__(home, **kwargs)
        self.store = Store(self.cfg.data_dir / "state" / "owner_api.sqlite3")
        self.assistant.intro_document = self.operator_document
        notify_workspace = self.workspace.notify

        def workspace_finished(text):
            self._emit_workspace_updated()
            notify_workspace(text)

        self.workspace.notify = workspace_finished
        self.assistant.save_artifact_link = self.save_artifact_link
        self.calls = queue.Queue(maxsize=64)
        self.messenger_parent = None
        self.owner_transcriber()
        with self.store.tx() as db:
            card_actions.recover(db, self.store)
            for (mid,) in db.execute(
                "SELECT id FROM jobs WHERE state='running'"
            ).fetchall():
                m = get(db, "messages", mid)
                m["status"] = "failed"
                self.store.update(db, m)
            for (v,) in db.execute(
                "SELECT v FROM messages WHERE json_extract(v,'$.status')='streaming'"
            ).fetchall():
                partial = json.loads(v)
                partial["status"] = "failed"
                self.store.update(db, partial)
            db.execute("DELETE FROM jobs WHERE state='running'")
            if not db.execute(
                "SELECT 1 FROM meta WHERE k='history_imported'"
            ).fetchone():
                for row in self.assistant.history(0):
                    if (
                        isinstance(row, dict)
                        and row.get("role") in ("owner", "assistant")
                        and isinstance(row.get("text"), str)
                    ):
                        self.store.message(
                            db,
                            row["role"],
                            row["text"],
                            "core",
                            source=row.get("source"),
                            system_notes=row.get("system_notes"),
                            created=(
                                datetime.fromtimestamp(
                                    row["ts"], timezone.utc
                                ).isoformat()
                                if isinstance(row.get("ts"), (int, float))
                                else None
                            ),
                        )
                db.execute("INSERT INTO meta VALUES ('history_imported','1')")
            self.reconcile(db)
            self.settings(db)
        self.api_decision = False
        self.permissions.confirm = self.observe_decisions(
            self.permissions.confirm, "approved"
        )
        self.permissions.reject = self.observe_decisions(
            self.permissions.reject, "cancelled"
        )
        self.delivery = threading.local()
        self.record_initiative = self.assistant.record_initiative
        deliver_notification = self.notifier._deliver

        def notification(text, buttons):
            self.delivery.buttons = buttons
            try:
                return deliver_notification(text, buttons)
            finally:
                self.delivery.buttons = None

        self.notifier._deliver = notification

        def initiative(text, source=None):
            source = source or current_message_source()
            self.record_initiative(text, source=source)
            if getattr(self.delivery, "report", False):
                return
            with self.store.tx() as db:
                self.capture(
                    db,
                    Reply(text, buttons=getattr(self.delivery, "buttons", None) or [], source=source),
                    "core",
                )

        self.assistant.record_initiative = initiative

    def operator_document(self, document_id):
        from .first_contact import view

        for doc in view(self)["documents"]:
            if doc["id"] == document_id:
                return doc["title"] + "\n\n" + doc["text"]
        return "Акт будет доступен после завершения первого знакомства в приложении."

    @property
    def voice_enabled(self) -> bool:
        return self.transcriber is not None

    def transcribe_audio(self, data: bytes, ext: str = ".wav") -> str:
        require(self.transcriber is not None, 503, "voice_unavailable")
        require(bool(data), 422, "empty_audio")
        try:
            return self.transcriber.transcribe(data, ext=ext)
        except VoiceError as exc:
            self.log_error("owner_voice", str(exc))
            raise Fault(422, "transcription_failed") from None

    def _read_json(self, path: Path):
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None

    def _memory_details(self):
        return {
            "profile": [
                dict(date=d, text=t) for d, t in self.memory.entries("profile")
            ],
            "world": [dict(date=d, text=t) for d, t in self.memory.entries("world")],
            "journal": [
                dict(date=d, text=t) for d, t in self.memory.entries("journal")[-50:]
            ],
        }

    def _system_details(self):
        health = self._read_json(self.cfg.data_dir / "health.json") or {}
        deploy = self._read_json(self.cfg.home / "deploy.json") or {}
        pause = self._read_json(self.cfg.data_dir / "state" / "pause.json") or {}
        err_log = self.cfg.data_dir / "logs" / "errors.log"
        recent_errors = []
        if err_log.is_file():
            try:
                lines = [
                    ln.strip()
                    for ln in err_log.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines()
                    if ln.strip()
                ]
                recent_errors = lines[-5:]
            except OSError:
                recent_errors = []
        return dict(
            status="degraded" if self.registry.errors else "online",
            version=health.get("version"),
            release=deploy.get("current"),
            pid=health.get("pid") or os.getpid(),
            provider=type(self.provider).__name__,
            provider_ready=health.get("provider_ready"),
            loop_ts=health.get("loop_ts"),
            messenger=self.messenger_id,
            messenger_poll_ok_at=health.get("messenger_poll_ok_at"),
            telegram_enabled=self.messenger_id == "telegram",
            telegram_poll_ok_at=health.get("telegram_poll_ok_at"),
            module_errors=list(self.registry.errors),
            recent_errors=recent_errors,
            paused=bool(pause.get("until") or pause.get("paused")),
        )

    def settings_view(self, db):
        s = dict(self.settings(db))
        s["memory"] = self._memory_details()
        s["modules"] = self._module_details()
        s["module_catalog"] = True
        s["system"] = self._system_details()
        return s

    def memory_add(self, layer, text):
        require(layer in ("profile", "world") and isinstance(text, str) and text.strip())
        added = self.memory.add(layer, text.strip())
        return dict(layer=layer, text=added, memory=self._memory_details())

    def update_owner_profile(self, payload):
        fields, expected = payload.get("fields"), payload.get("expected")
        limits = {"name": 80, "birthday": 10, "about": 500}
        require(isinstance(expected, dict) and isinstance(fields, dict) and bool(fields))
        require(all(k in limits and isinstance(v, str) and len(v) <= limits[k] for k, v in fields.items()))
        fields = {k: " ".join(v.split()) for k, v in fields.items()}
        birthday = fields.get("birthday")
        if birthday:
            require(re.fullmatch(r"[0-9]{2}\.[0-9]{2}(?:\.[0-9]{4})?", birthday), 422, "invalid_birthday")
            try:
                # Allow Feb 29 when year is omitted.
                datetime.strptime(birthday if len(birthday) == 10 else birthday + ".2000", "%d.%m.%Y")
            except ValueError:
                raise Fault(422, "invalid_birthday") from None
        result = self.memory.update_owner_profile(fields, expected)
        require(result is not None, 409, "profile_changed")
        return result

    def memory_delete(self, layer, text):
        require(
            layer in ("profile", "world", "journal")
            and isinstance(text, str)
            and text.strip()
        )
        removed = self.memory.remove(layer, text.strip())
        return dict(layer=layer, removed=bool(removed), memory=self._memory_details())

    def settings(self, db):
        names = ["brief", "neutral", "detailed"]
        name = self.personality.style().get("assistant_name") or Config.load(self.cfg.home).get("contacts.assistant_name")
        effective = self.personality.assistant_name
        s = dict(
            assistant_name=name,
            effective_assistant_name=effective,
            apply_state="applied" if name == effective else "pending_restart",
            style=names[self.personality.style()["verbosity"]],
            available_styles=names,
            quiet_hours=str(self.personality.style().get("quiet_hours", "01:00-10:00")),
            memory_summary=f"Записей в профиле: {len(self.memory.entries('profile'))}",
            modules=[
                dict(id=i, label=m.name, enabled=m.status != "deprecated")
                for i, m in self.registry.manifests.items()
            ],
            system_status="degraded" if self.registry.errors else "online",
        )
        row = db.execute("SELECT v FROM meta WHERE k='settings'").fetchone()
        old = json.loads(row[0]) if row else {}
        rev = old.pop("revision", 0)
        s["revision"] = rev + int(s != old)
        if not row or s["revision"] != rev:
            db.execute(
                "INSERT OR REPLACE INTO meta VALUES ('settings',?)", (json.dumps(s),)
            )
            self.store.emit(db, "settings.updated", s)
        return s

    def patch(self, db, p):
        s = self.settings(db)
        require(s["revision"] == p.get("revision"), 409, "revision_conflict")
        require(len(p) > 1 and set(p) <= {"revision", "assistant_name", "style", "quiet_hours"})
        name = p.get("assistant_name", s["assistant_name"])
        style = p.get("style", s["style"])
        quiet_hours = p.get("quiet_hours", s["quiet_hours"])
        require(
            isinstance(name, str) and name.strip() and style in s["available_styles"]
            and isinstance(quiet_hours, str)
        )
        if quiet_hours != s["quiet_hours"]:
            try:
                self.personality.set_knob("quiet_hours", quiet_hours.strip())
            except ValueError:
                raise Fault(422, "invalid_quiet_hours") from None
        if name != s["assistant_name"] and "assistant_name" in self.personality.style():
            self.personality.save_preferences({"assistant_name": name})
            self.personality.assistant_name = self.contacts.assistant_name = self.guests.assistant_name = name
        elif name != s["assistant_name"]:
            path = self.cfg.home / "config" / "apogeus.toml"
            path.parent.mkdir(parents=True, exist_ok=True)
            doc = (
                tomlkit.parse(path.read_text(encoding="utf-8"))
                if path.exists()
                else tomlkit.document()
            )
            if "contacts" not in doc:
                doc["contacts"] = tomlkit.table()
            doc["contacts"]["assistant_name"] = name
            tmp = path.with_suffix(".api.tmp")
            tmp.write_text(tomlkit.dumps(doc), encoding="utf-8")
            tmp.replace(path)
        if style != s["style"]:
            self.personality.set_knob(
                "verbosity", str(s["available_styles"].index(style))
            )
        return self.settings(db)

    def action(self, db, a, state):
        a.update(state=state)
        if state != "pending":
            a["choices"] = []
            a["decided_at"] = int(time.time())
        db.execute(
            "INSERT OR REPLACE INTO actions VALUES (?,?)", (a["id"], json.dumps(a))
        )
        self.store.emit(db, "action.updated", a)

    def reconcile(self, db):
        live = dict(self.permissions.list_pending())
        for (v,) in db.execute(
            "SELECT v FROM actions WHERE json_extract(v,'$.state')='pending'"
        ).fetchall():
            a = json.loads(v)
            if int(a["id"]) not in live:
                self.action(db, a, "expired")

    def _prepare_cards(self, db, raw_cards):
        prepared = []
        for card in raw_cards or ():
            if not isinstance(card, dict):
                continue
            if card.get("type") == "media_collection":
                items = []
                for it in card.get("items") or ():
                    if not isinstance(it, dict):
                        continue
                    clean = {k: v for k, v in it.items() if not k.startswith("_")}
                    raw_bytes = it.get("_poster_bytes")
                    raw_name = it.get("_poster_name") or "poster.jpg"
                    if isinstance(raw_bytes, (bytes, bytearray)) and raw_bytes:
                        mime = (
                            mimetypes.guess_type(raw_name)[0]
                            or ("image/png" if raw_bytes[:4] == b"\x89PNG" else "image/jpeg")
                        )
                        meta = self.store.file(db, raw_name, mime, bytes(raw_bytes))
                        clean["poster_id"] = meta["id"]
                        clean["poster_mime"] = mime
                    items.append(clean)
                if items:
                    prepared.append({"type": "media_collection", "items": items})
            else:
                prepared.append(card)
        return prepared

    @staticmethod
    def _serialize_buttons(raw_buttons):
        rows = []
        for row in raw_buttons or ():
            if not isinstance(row, (list, tuple)):
                continue
            out = []
            for item in row:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    continue
                label, cb = str(item[0]), str(item[1])
                if re.fullmatch(r"perm:(?:yes|no|alw):[0-9]+", cb):
                    continue
                out.append({"label": label, ("url" if cb.startswith(("http://", "https://")) else "data"): cb})
            if out:
                rows.append(out)
        return rows

    def save_artifact_link(self, title, url):
        with self.store.tx() as db:
            self.store.add_link(db, title, url)

    def capture(self, db, reply, origin, parent=None, partial_id=None):
        if reply.reaction and parent is not None:
            owner = get(db, "messages", parent)
            if owner["role"] == "owner":
                owner["assistant_reaction"] = reply.reaction
                owner["status"] = "complete"
                self.store.update(db, owner)
                if not (reply.text or reply.files or reply.buttons or reply.cards or partial_id):
                    return owner
        files = [
            self.store.file(
                db,
                f.name,
                mimetypes.guess_type(f.name)[0] or "application/octet-stream",
                f.data,
            )
            for f in reply.files
        ]
        cards = self._prepare_cards(db, getattr(reply, "cards", None))
        buttons = self._serialize_buttons(getattr(reply, "buttons", None))
        ids = {
            cb.split(":")[-1]
            for row in reply.buttons
            for _, cb in row
            if re.fullmatch(r"perm:(?:yes|no|alw):[0-9]+", cb)
        }
        ids = sorted(i for i in ids if int(i) in self.permissions.pending)
        status = "failed" if getattr(reply, "failed", False) else "complete"
        if partial_id:
            m = get(db, "messages", partial_id)
            m.update(
                text=reply.text,
                attachments=files,
                action_ids=ids,
                cards=cards,
                buttons=buttons,
                status=status,
                source=reply.source,
            )
            if reply.system_notes is not None:
                m["system_notes"] = reply.system_notes
            self.store.update(db, m)
        else:
            m = self.store.message(
                db,
                "assistant",
                reply.text,
                origin,
                author_name=(self.personality.assistant_name
                             if reply.source.get("kind") in ("agent", "initiative") else None),
                files=files,
                parent=parent,
                actions=ids,
                cards=cards,
                buttons=buttons,
                status=status,
                source=reply.source,
                system_notes=reply.system_notes,
            )
        card_actions.attach(db, m, getattr(reply, "cards", ()))
        for i in ids:
            p = self.permissions.pending[int(i)]
            choices = ["once", "cancel"]
            if self.permissions.can_always(int(i)) or (isinstance(p, PublicRead) and p.scope):
                choices.insert(1, "always")
            self.action(
                db,
                dict(
                    id=i,
                    message_id=m["id"],
                    description=p.description,
                    **(dict(scope=p.scope, title=p.title, url=p.url) if isinstance(p, PublicRead) else {}),
                    risk=self.permissions.effective_risk(p).name.lower(),
                    choices=choices,
                    expires_at=datetime.fromtimestamp(
                        p.created + self.permissions.PENDING_TTL_S, timezone.utc
                    ).isoformat(),
                ),
                "pending",
            )

    def decision(self, a, choice):
        aid = a["id"]
        require(
            a["state"] != "expired"
            and (
                a["state"] != "pending"
                or int(aid) in dict(self.permissions.list_pending())
            ),
            410,
            "expired",
        )
        require(a["state"] == "pending", 409, "already_decided")
        require(choice in a["choices"])
        pending = self.permissions.pending[int(aid)]
        public = isinstance(pending, PublicRead)
        require(not public or a.get("scope") == pending.scope, 409, "scope_changed")
        require(
            choice != "always" or self.permissions.can_always(int(aid)) or (public and pending.scope),
            403,
            "choice_forbidden",
        )
        self.api_decision = True
        try:
            result = (
                self.permissions.reject(int(aid))
                if choice == "cancel"
                else self.permissions.confirm(int(aid), always=choice == "always" and not public,
                                              save_read=choice == "always" and public, once=choice == "once")
            )
        finally:
            self.api_decision = False
        return (
            "failed"
            if result.status == "failed"
            else "cancelled" if choice == "cancel" else "approved"
        ), result.text

    def button_callback(self, message, data, language="ru"):
        require(isinstance(data, str) and bool(data.strip()))
        matched_label = None
        for row in message.get("buttons") or ():
            for btn in row:
                if isinstance(btn, dict) and btn.get("data") == data:
                    matched_label = btn.get("label") or data
                    break
            if matched_label is not None:
                break
        require(matched_label is not None, 409, "button_not_available")
        try:
            with module_language(language):
                reply, toast = self.assistant.handle_callback(data)
        except Exception as exc:
            self.log_error("owner_button_callback", type(exc).__name__)
            reply, toast = (
                Reply("Не получилось обработать кнопку, подробности в логе."),
                "Ошибка",
            )
        parts = data.split(":")
        one_shot = (
            parts[1:2] in (["ship"], ["shipok"], ["cancel"], ["drop"], ["yes"], ["no"])
            or parts[0] in ("cmd", "perm", "ct", "sk", "ag", "pdf")
        )
        if reply.files:
            self.sent_files.save(reply.files)
        return reply, str(toast or ""), one_shot, matched_label

    def _owner_content(self, message):
        question = message["text"]
        text = question
        images = []
        pdfs = []
        for item in message["attachments"]:
            with self.store.tx() as db:
                body = db.execute("SELECT body FROM files WHERE id=?", (item["id"],)).fetchone()[0]
            name = Path(item["name"]).name
            mime = item["mime_type"]
            if name.lower().endswith(".pdf") or mime.split(";", 1)[0].lower() == "application/pdf":
                if not body.startswith(b"%PDF-"):
                    raise _AttachmentError("Вложение не содержит заголовок PDF.")
                archived = self.sent_files.save_received_path(name, body)
                if archived is None:
                    raise _AttachmentError("Не удалось сохранить PDF для чтения. Максимальный размер — 20 МиБ.")
                pdfs.append((name, archived))
            else:
                self.sent_files.save_received(name, body)
                if mime.startswith("image/"):
                    images.append((mime, body))
            text += f"\n[Вложение: {name}]"
        text = ReplyText(text)
        if pdfs:
            text.incoming_pdfs = tuple(pdfs)
            text.attachment_question = question
        return text, images

    def process_one(self):
        with self.store.tx() as db:
            row = db.execute(
                "SELECT id FROM jobs WHERE state='queued' ORDER BY seq LIMIT 1"
            ).fetchone()
            if not row:
                return
            mid = row[0]
            m = get(db, "messages", mid)
            db.execute("UPDATE jobs SET state='running' WHERE id=?", (mid,))
        stream = StreamingReply(self.store, mid, self.personality.assistant_name)
        try:
            try:
                text, images = self._owner_content(m)
            except (OSError, ValueError) as exc:
                detail = str(exc) if isinstance(exc, _AttachmentError) else "Не удалось сохранить вложение для чтения."
                with self.store.tx() as db:
                    self.capture(db, Reply(detail, failed=True), "app", mid)
                    db.execute("DELETE FROM jobs WHERE id=?", (mid,))
                return
            if m["reply_to"]:
                with self.store.tx() as db:
                    parent = get(db, "messages", m["reply_to"])
                kind = (parent.get("source") or {}).get("kind")
                if parent["role"] == "owner":
                    author = "сам владелец, его прошлое сообщение"
                elif kind in ("agent", "initiative"):
                    author = "ты (помощник), твоё сообщение"
                elif kind == "module":
                    author = "модуль Apogeus"
                elif kind == "system" or parent["role"] == "system":
                    author = "система Apogeus"
                else:
                    author = "сообщение из истории диалога"
                text.reply_context = format_reply_context(author, parent["text"])
            stream_args = (
                {"on_delta": stream.append}
                if hasattr(self.provider, "complete_stream")
                else {}
            )
            voice_turn = m.get("input_mode") == "voice"
            if voice_turn:
                stream_args["voice_turn"] = True
            with module_language(m.get("ui_language", "ru")):
                reply = self.assistant.handle_full(text, images=images, can_react=not voice_turn, **stream_args)
            self.sent_files.save(reply.files)
            with self.store.tx() as db:
                self.capture(db, reply, "app", mid, stream.id)
                db.execute("DELETE FROM jobs WHERE id=?", (mid,))
        except Exception as exc:
            self.log_error("owner_api", type(exc).__name__)
            with self.store.tx() as db:
                if stream.id:
                    partial = get(db, "messages", stream.id)
                    partial["status"] = "failed"
                    self.store.update(db, partial)
                m = get(db, "messages", mid)
                m["status"] = "failed"
                self.store.update(db, m)
                db.execute("DELETE FROM jobs WHERE id=?", (mid,))

    def notify_owner(self, text, buttons=None):
        source = current_message_source()
        self.record_initiative(text, source=source)
        with self.store.tx() as db:
            self.capture(db, Reply(text, buttons=buttons or [], source=source), "core")

    def _deliver_report(self, tg, reply):
        # The existing report pipeline finalizes triage, PDFs and buttons before
        # calling deliver. Give it a destination even on an app-only instance.
        self.delivery.report = True
        try:
            super()._deliver_report(tg or self, reply)
        finally:
            self.delivery.report = False

    def tick(self):
        if self.notifier.send is None and not self.messenger_id:
            self.notifier.send = self.notify_owner
        super().tick()
        if self.messenger_parent is not None:
            return
        self.pump()

    def pump_calls(self):
        if self.messenger_parent is not None:
            return
        for _ in range(32):
            try:
                future, call = self.calls.get_nowait()
            except queue.Empty:
                break
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(call())
                except Exception as exc:
                    future.set_exception(exc)

    def pump_urgent(self):
        self.pump_calls()
        if self.messenger_parent is None:
            self.process_one()

    def pump(self):
        self.pump_calls()
        self.process_one()
        with self.store.tx() as db:
            self.reconcile(db)
            self.settings(db)

    def schedule(self, call):
        future = Future()
        require(not self.calls.full(), 429, "busy")
        self.calls.put_nowait((future, call))
        self.wake_loop()
        return future

    def on_owner(self, tg, text, **kwargs):
        with self.store.tx() as db:
            files = [
                self.store.file(db, f"{self.messenger_id}-image", mime, data)
                for mime, data in getattr(text, "images", ())
            ]
            self.messenger_parent = self.store.message(
                db, "owner", str(text), self.messenger_id, files=files,
                reply_preview=getattr(text, "reply_preview", None),
            )["id"]
        try:
            return super().on_owner(tg, text, **kwargs)
        finally:
            self.messenger_parent = None

    def deliver(self, tg, reply):
        if getattr(self.delivery, "report", False):
            with self.store.tx() as db:
                self.capture(db, reply, "core")
            if tg is self:
                self.sent_files.save(reply.files)
                return
        else:
            with self.store.tx() as db:
                self.capture(db, reply, self.messenger_id, self.messenger_parent)
        return super().deliver(tg, reply)

    def reply_by_voice(self, tg, reply, timing=None):
        sent = super().reply_by_voice(tg, reply, timing)
        if sent and self.messenger_parent:
            with self.store.tx() as db:
                self.capture(db, reply, self.messenger_id, self.messenger_parent)
        return sent

    def observe_decisions(self, operation, state):
        def observe(pid, *args, **kwargs):
            active = pid in dict(self.permissions.list_pending())
            outcome = operation(pid, *args, **kwargs)
            if active and not self.api_decision:
                with self.store.tx() as db:
                    row = db.execute(
                        "SELECT v FROM actions WHERE id=?", (str(pid),)
                    ).fetchone()
                    if row:
                        self.action(
                            db,
                            json.loads(row[0]),
                            "failed" if outcome.status == "failed" else state,
                        )
            return outcome

        return observe

    def on_callback(self, tg, cb, **kwargs):
        match = re.fullmatch(r"perm:(?:yes|alw|no):([0-9]+)", cb["data"])
        if match:
            with self.store.tx() as db:
                row = db.execute(
                    "SELECT v FROM actions WHERE id=?", (match[1],)
                ).fetchone()
                if row:
                    self.messenger_parent = json.loads(row[0])["message_id"]
        try:
            super().on_callback(tg, cb, **kwargs)
        finally:
            self.messenger_parent = None

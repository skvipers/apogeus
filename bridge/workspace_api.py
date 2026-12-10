"""Owner API mixin for cross-device project management (Proposal #116)."""

from apogeus.assistant import Reply
from apogeus.selfdev.workspace import (
    AmbiguousTargetError,
    FolderBusyError,
    MachineOfflineError,
    WorkspaceError,
)

from .store import Fault, require


class WorkspaceApiMixin:
    def _ws_or_503(self):
        ws = getattr(self, "workspace", None)
        require(ws is not None, 503, "workspace_unavailable")
        return ws

    def _emit_workspace_updated(self, db=None, *, viewer_device_id: str = "", viewer_hostname: str = ""):
        ws = self._ws_or_503()
        # Broadcast a neutral snapshot over WS (clients know their own hostname/device_id)
        ws_snap = ws.snapshot()
        if db is not None:
            self.store.emit(db, "workspace.updated", ws_snap)
        else:
            with self.store.tx() as tx_db:
                self.store.emit(tx_db, "workspace.updated", ws_snap)
        if viewer_device_id or viewer_hostname:
            return ws.snapshot(viewer_device_id=viewer_device_id, viewer_hostname=viewer_hostname)
        return ws_snap

    def workspace_view(self, *, viewer_device_id: str = "", viewer_hostname: str = "") -> dict:
        return self._ws_or_503().snapshot(
            viewer_device_id=viewer_device_id, viewer_hostname=viewer_hostname
        )

    def workspace_machine_announce(
        self,
        payload: dict,
        *,
        device_id: str = "",
        db=None,
    ) -> dict:
        ws = self._ws_or_503()
        require(isinstance(payload, dict))
        hostname = str(payload.get("hostname") or "").strip()
        os_name = str(payload.get("os") or "").strip()
        label = str(payload.get("label") or "").strip()
        try:
            mach, changed = ws.announce_machine(
                device_id=device_id,
                hostname=hostname,
                os_name=os_name,
                label=label,
            )
        except WorkspaceError as exc:
            raise Fault(422, str(exc)) from exc
        if changed:
            snap = self._emit_workspace_updated(
                db=db, viewer_device_id=device_id, viewer_hostname=hostname
            )
        else:
            snap = ws.snapshot(viewer_device_id=device_id, viewer_hostname=hostname)
        return dict(machine=mach, **snap)

    def workspace_project_resume(self, project_id: str) -> dict:
        ws = self._ws_or_503()
        try:
            result = ws.resume_project(project_id)
            notes = self.registry.call_service("notes.list", default=[])
            result["linked_notes"] = [note for note in notes if result["project"]["id"] in note.get("project_ids", ())]
            return result
        except AmbiguousTargetError as exc:
            raise Fault(409, "ambiguous_target") from exc
        except WorkspaceError as exc:
            raise Fault(404, str(exc)) from exc

    def workspace_thread_view(self, thread_id: str) -> dict:
        ws = self._ws_or_503()
        try:
            return ws.get_thread(thread_id)
        except WorkspaceError as exc:
            raise Fault(404, str(exc)) from exc

    def workspace_project_upsert(self, payload: dict, *, db=None) -> dict:
        ws = self._ws_or_503()
        require(isinstance(payload, dict))
        try:
            if payload.get("project_id") and payload.get("action") in ("bind", "unbind"):
                append = payload.get("append", False)
                require(isinstance(append, bool))
                if append:
                    require(payload["action"] == "bind" and isinstance(payload.get("machine_id"), str)
                            and payload["machine_id"].strip())
                proj = ws.bind_folder(
                    payload["project_id"],
                    str(payload.get("machine_id") or "main"),
                    str(payload.get("path") or ""), remove=payload["action"] == "unbind",
                    expected_path=payload.get("expected_path"), append=append,
                )
            elif payload.get("project_id") and payload.get("action") == "notes":
                proj = ws.update_project_notes(
                    payload["project_id"],
                    goal=payload.get("goal"),
                    next_step=payload.get("next_step"),
                    add_decision=payload.get("add_decision"),
                    resolve_decision=payload.get("resolve_decision"),
                    thread_id=str(payload.get("thread_id") or ""),
                )
            else:
                proj = ws.create_project(
                    str(payload.get("name") or ""),
                    path=str(payload.get("path") or ""),
                    machine_id=str(payload.get("machine_id") or "main"),
                    goal=str(payload.get("goal") or ""),
                    project_id=str(payload.get("id") or ""),
                    default_machine=str(payload.get("default_machine") or ""),
                    template=str(payload.get("template") or ""),
                )
        except MachineOfflineError as exc:
            raise Fault(409, exc.code) from exc
        except WorkspaceError as exc:
            raise Fault(422, str(exc)) from exc
        snap = self._emit_workspace_updated(db=db)
        return dict(project=proj, **snap)

    def workspace_machine_upsert(self, payload: dict, *, db=None) -> dict:
        ws = self._ws_or_503()
        require(isinstance(payload, dict))
        try:
            mach = ws.upsert_machine(
                str(payload.get("id") or ""),
                label=str(payload.get("label") or ""),
                kind=str(payload.get("kind") or "remote"),
                status=payload.get("status") if payload.get("status") in ("online", "offline", "unknown") else None,
                host=str(payload.get("host") or ""),
                auto_probe=bool(payload.get("auto_probe", True)),
            )
        except WorkspaceError as exc:
            raise Fault(422, str(exc)) from exc
        snap = self._emit_workspace_updated(db=db)
        return dict(machine=mach, **snap)

    def workspace_machine_delete(self, machine_id: str, payload: dict | None = None, *, db=None) -> dict:
        ws = self._ws_or_503()
        force = bool((payload or {}).get("force", False))
        try:
            removed = ws.delete_machine(machine_id, force=force)
        except WorkspaceError as exc:
            msg = str(exc)
            code = 409 if ("привязаны чаты" in msg or "выполняется чат" in msg or "текущую машину" in msg) else 404
            raise Fault(code, msg) from exc
        snap = self._emit_workspace_updated(db=db)
        return dict(removed=removed, **snap)

    def workspace_machine_check(self, machine_id: str, *, db=None) -> dict:
        ws = self._ws_or_503()
        try:
            mach = ws.check_machine(machine_id)
        except WorkspaceError as exc:
            raise Fault(404, str(exc)) from exc
        snap = self._emit_workspace_updated(db=db)
        return dict(machine=mach, **snap)

    def workspace_thread_create(self, payload: dict, *, db=None, creation_key="") -> dict:
        ws = self._ws_or_503()
        require(isinstance(payload, dict))
        first_message = ""
        if creation_key:
            text = payload.get("text")
            require(isinstance(text, str) and 0 < len(text.strip()) <= 8000)
            first_message = text.strip()
        try:
            thr = ws.create_thread(
                str(payload.get("project_id") or ""),
                str(payload.get("title") or ""),
                first_message=first_message, creation_key=creation_key,
                folder_path=str(payload.get("folder_path") or ""),
                machine_id=str(payload.get("machine_id") or ""),
                model_id=str(payload.get("model_id") or ""),
                origin=str(payload.get("origin") or "app"),
            )
        except AmbiguousTargetError as exc:
            raise Fault(409, str(exc)) from exc
        except WorkspaceError as exc:
            raise Fault(422, str(exc)) from exc
        if first_message:
            return self._workspace_message_run(thr, thr["messages"][0], db)
        snap = self._emit_workspace_updated(db=db)
        return dict(thread=thr, **snap)

    def workspace_thread_open(self, thread_id: str, payload: dict, *, db=None) -> dict:
        ws = self._ws_or_503()
        try:
            thr = ws.open_thread(thread_id, origin=str((payload or {}).get("origin") or "app"))
        except WorkspaceError as exc:
            raise Fault(404, str(exc)) from exc
        snap = self._emit_workspace_updated(db=db)
        return dict(thread=thr, **snap)

    def workspace_thread_message(self, thread_id: str, payload: dict, *, db=None) -> dict:
        ws = self._ws_or_503()
        require(isinstance(payload, dict))
        try:
            msg = ws.append_message(
                thread_id,
                str(payload.get("role") or "owner"),
                str(payload.get("text") or ""),
                origin=str(payload.get("origin") or "app"),
                model_id=str(payload.get("model_id") or ""),
            )
            thr = ws.get_thread(thread_id)
        except WorkspaceError as exc:
            raise Fault(422, str(exc)) from exc
        if msg["role"] in ("owner", "user"):
            return dict(self._workspace_message_run(thr, msg, db), message=msg)
        snap = self._emit_workspace_updated(db=db)
        return dict(message=msg, thread=thr, **snap)

    def _workspace_message_run(self, thread, message, db):
        # The owner turn is already durable. Return its launch outcome even when
        # the machine is offline or another thread holds the folder lock.
        try:
            result = self.workspace_thread_run(
                thread["id"], {"task": message["text"], "origin": message["origin"],
                               "model_id": message["model_id"] if message["model_id"] != thread["model_id"] else None},
                db=db, message_id=message["id"],
            )
        except Fault as exc:
            result = dict(status="failed", action_id=None, text=exc.code,
                          **self._emit_workspace_updated(db=db))
        return dict(result, thread=self._ws_or_503().get_thread(thread["id"]))

    def workspace_thread_model(self, thread_id: str, payload: dict, *, db=None) -> dict:
        ws = self._ws_or_503()
        require(isinstance(payload, dict))
        try:
            thr = ws.set_thread_model(thread_id, str(payload.get("model_id") or ""))
        except WorkspaceError as exc:
            raise Fault(422, str(exc)) from exc
        snap = self._emit_workspace_updated(db=db)
        return dict(thread=thr, **snap)

    def workspace_thread_transfer(self, thread_id: str, payload: dict, *, db=None) -> dict:
        ws = self._ws_or_503()
        require(isinstance(payload, dict))
        try:
            outcome = ws.request_transfer(thread_id, str(payload.get("machine_id") or ""),
                folder=str(payload.get("folder") or ""), model=str(payload.get("model_id") or ""),
                make_default=payload.get("make_default") is True)
        except MachineOfflineError as exc:
            raise Fault(409, str(exc)) from exc
        except FolderBusyError as exc:
            raise Fault(409, str(exc)) from exc
        except WorkspaceError as exc:
            raise Fault(422, str(exc)) from exc
        aid = str(outcome.pending_id) if outcome.pending_id is not None else None
        if aid and db is not None:
            self.capture(
                db,
                Reply(outcome.text, buttons=self.assistant.confirm_buttons(int(aid))),
                "core",
            )
        snap = self._emit_workspace_updated(db=db)
        return dict(status=outcome.status, action_id=aid, text=outcome.text, **snap)

    def workspace_thread_run(self, thread_id: str, payload: dict, *, db=None, message_id=None) -> dict:
        ws = self._ws_or_503()
        require(isinstance(payload, dict))
        try:
            outcome = ws.request_run(
                thread_id,
                str(payload.get("task") or ""),
                origin=str(payload.get("origin") or "app"),
                model_id=payload.get("model_id"),
                sync=bool(payload.get("sync", False)),
                message_id=message_id,
                patch=payload.get("patch"),
            )
        except MachineOfflineError as exc:
            raise Fault(409, str(exc)) from exc
        except FolderBusyError as exc:
            raise Fault(409, str(exc)) from exc
        except WorkspaceError as exc:
            raise Fault(422, str(exc)) from exc
        aid = str(outcome.pending_id) if outcome.pending_id is not None else None
        if aid and db is not None:
            self.capture(
                db,
                Reply(outcome.text, buttons=self.assistant.confirm_buttons(int(aid))),
                "core",
            )
        snap = self._emit_workspace_updated(db=db)
        return dict(can_always=bool(aid and self.permissions.can_always(int(aid))), status=outcome.status, action_id=aid, text=outcome.text, **snap)

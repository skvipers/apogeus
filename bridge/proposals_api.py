"""Owner API mixin for proposals backlog, diffs, and self-improvement actions."""

from pathlib import Path

from .store import Fault, require


class ProposalsApiMixin:
    def _proposal_item(self, p: dict) -> dict:
        out = dict(p)
        wt = out.get("worktree")
        out["has_diff"] = bool(wt and Path(str(wt)).exists())
        return out

    def proposals_view(self) -> dict:
        items = self.proposals.all() if getattr(self, "proposals", None) else []
        ordered = [self._proposal_item(p) for p in sorted(items, key=lambda x: x.get("id", 0), reverse=True)]
        imp = getattr(self, "improver", None)
        runners = []
        if imp is not None and getattr(imp, "code_router", None) is not None:
            try:
                runners = [
                    dict(id=r.id, kind=getattr(r, "kind", ""), model=getattr(r, "model", ""))
                    for r in imp.code_router.available_runners().values()
                ]
            except Exception:
                runners = []
        meta = dict(
            prod_tag=imp.prod_tag() if imp is not None else None,
            busy_id=imp.busy if imp is not None else None,
            deploy_in_progress=bool(imp._deploy_in_progress()) if imp is not None else False,
            dev_problem=imp.problem() if imp is not None else "Разработка не подключена",
            runners=runners,
        )
        return dict(proposals=ordered, meta=meta)

    def proposal_diff(self, pid: int) -> dict:
        require(getattr(self, "proposals", None) is not None, 503, "proposals_unavailable")
        p = self.proposals.get(pid)
        require(p is not None, 404, "not_found")
        imp = getattr(self, "improver", None)
        require(imp is not None, 503, "improver_unavailable")
        raw = imp.diff(pid)
        require(raw is not None, 404, "diff_unavailable")
        text = raw.decode("utf-8", "replace")
        max_chars = 256 * 1024
        truncated = len(text) > max_chars
        if truncated:
            text = text[:max_chars] + "\n... [diff усечён до 256 КБ]"
        return dict(id=pid, diff=text, truncated=truncated)

    def proposal_create(self, payload: dict) -> dict:
        require(getattr(self, "proposals", None) is not None, 503, "proposals_unavailable")
        require(isinstance(payload, dict))
        title = payload.get("title")
        text = payload.get("text")
        require(isinstance(title, str) and title.strip() and len(title.strip()) <= 160)
        require(isinstance(text, str) and text.strip())
        item = self.proposals.add(title.strip(), text.strip(), "owner")
        return dict(item=self._proposal_item(item), **self.proposals_view())

    def proposal_update(self, pid: int, payload: dict) -> dict:
        require(getattr(self, "proposals", None) is not None, 503, "proposals_unavailable")
        require(isinstance(payload, dict))
        p = self.proposals.get(pid)
        require(p is not None, 404, "not_found")
        require(p["status"] in ("new", "failed", "rejected"), 409, "proposal_locked")
        fields = {}
        if "title" in payload:
            title = payload["title"]
            require(isinstance(title, str) and title.strip() and len(title.strip()) <= 160)
            fields["title"] = title.strip()
        if "text" in payload:
            text = payload["text"]
            require(isinstance(text, str) and text.strip())
            fields["text"] = text.strip()
        require(bool(fields))
        updated = self.proposals.update(pid, **fields)
        return dict(item=self._proposal_item(updated), **self.proposals_view())

    def proposal_action(self, pid: int, payload: dict) -> dict:
        require(getattr(self, "proposals", None) is not None, 503, "proposals_unavailable")
        require(isinstance(payload, dict))
        p = self.proposals.get(pid)
        require(p is not None, 404, "not_found")
        action = payload.get("action")
        require(action in ("improve", "ship", "drop", "verify", "reopen"))
        imp = getattr(self, "improver", None)
        if action == "drop":
            require(p["status"] not in ("building", "shipping"), 409, "in_progress")
            if p.get("external") and imp is not None:
                msg = imp.drop_external(pid)
            else:
                self.proposals.update(pid, status="rejected", queued=None, ship_queued=None)
                msg = f"№{pid} отклонено."
        elif action == "reopen":
            require(p["status"] == "rejected", 409, "invalid_state")
            self.proposals.update(pid, status="new", queued=None, ship_queued=None)
            msg = f"№{pid} возвращено в бэклог."
        elif action == "improve":
            require(imp is not None, 503, "improver_unavailable")
            via = payload.get("via")
            if via is not None:
                require(isinstance(via, str))
                via = via.strip() or None
            msg = imp.start_build(pid, via=via) if via else imp.start_build(pid)
        elif action == "ship":
            require(imp is not None, 503, "improver_unavailable")
            build = payload.get("build")
            if build is not None:
                require(isinstance(build, str))
                build = build.strip() or None
            msg = imp.ship(pid, build=build)
        elif action == "verify":
            require(imp is not None, 503, "improver_unavailable")
            msg = imp.verify_external(pid)
        else:
            raise Fault(422, "invalid_value")
        cur = self.proposals.get(pid)
        return dict(
            message=msg,
            item=self._proposal_item(cur) if cur else None,
            **self.proposals_view(),
        )

"""Persist private card programs and serialize owner moves against durable revisions."""
import json

from apogeus import interactive_cards as cards, public_data
from apogeus.assistant import Reply
from apogeus.gateway import Blocked
from .store import Fault, get, require


def attach(db, message, raw_cards):
    for card in raw_cards or ():
        if isinstance(card, cards.AuthoredCard):
            db.execute("INSERT INTO interactive_cards(message_id,card_id,state) VALUES (?,?,?)",
                       (message["id"], card["id"], json.dumps(card.state, ensure_ascii=False)))


def card_language(db, message):
    row = db.execute("SELECT json_extract(v,'$.ui_language') FROM messages WHERE id=?",
                     (message.get("reply_to"),)).fetchone()
    return "en" if row and row[0] == "en" else "ru"


def replace_view(message, index, view):
    old = message["cards"][index]["fallback"]
    if not old or not message["text"].endswith(old):
        return False
    message["text"] = message["text"][:-len(old)] + view["fallback"]
    message["cards"][index] = view
    return True


def _reproject(db, store, state, message, language):
    mid = message["id"]
    for index, card in enumerate(message["cards"]):
        if card.get("id") != state["id"]:
            continue
        view = cards.project(state, language=language)
        if view == card:
            break
        state["revision"] += 1
        view["revision"] = state["revision"]
        if replace_view(message, index, view):
            db.execute("UPDATE interactive_cards SET state=? WHERE message_id=? AND card_id=?",
                       (json.dumps(state, ensure_ascii=False), message["id"], state["id"]))
            store.update(db, message)
        break


def recover(db, store):
    # A provider call can be interrupted between reservation and commit. The previous
    # board is still authoritative and the owner may retry the same key.
    db.execute("DELETE FROM requests WHERE status=0 AND k IN (SELECT pending FROM interactive_cards)")
    db.execute("UPDATE interactive_cards SET pending=NULL WHERE pending IS NOT NULL")
    if not db.execute("SELECT 1 FROM meta WHERE k='card_overview_v1'").fetchone():
        rows = db.execute(
            "SELECT c.state,c.message_id FROM interactive_cards c "
            "WHERE json_extract(c.state,'$.node') != json_extract(c.state,'$.program.start')"
        ).fetchall()
        for raw, mid in rows:
            state, message = json.loads(raw), get(db, "messages", mid)
            language = card_language(db, message)
            if not cards.overview_control(state, language):
                continue
            _reproject(db, store, state, message, language)
        db.execute("INSERT INTO meta VALUES ('card_overview_v1','1')")
    # Preserve the last public snapshot of retired rule-based cards. Never rebuild
    # their view from private data or intercept ordinary chat for an old round.
    if not db.execute("SELECT 1 FROM meta WHERE k='card_archive_v1'").fetchone():
        rows = db.execute("SELECT message_id,card_id FROM interactive_cards "
                          "WHERE json_extract(state,'$.program.rules') IS NOT NULL").fetchall()
        for mid, cid in rows:
            msg = get(db, "messages", mid)
            for i, current in enumerate(msg["cards"]):
                if current.get("id") != cid:
                    continue
                note = "Archived card" if card_language(db, msg) == "en" else "Карточка в архиве"
                view = dict(current, revision=current["revision"] + 1,
                            items=[dict(item, enabled=False) for item in current["items"]])
                view.pop("input", None)
                for key in ("text", "intro", "fallback"):
                    if key in view:
                        view[key] = (view[key] + "\n" + note).strip()
                if not replace_view(msg, i, view):
                    msg["cards"][i] = view
                store.update(db, msg)
                break
        db.execute("INSERT INTO meta VALUES ('card_archive_v1','1')")
    if not db.execute("SELECT 1 FROM meta WHERE k='card_story_v1'").fetchone():
        # Annotate existing public snapshots without replaying moves or changing
        # revisions. Only split narration already visible in this exact card.
        rows = db.execute(
            "SELECT message_id,card_id,json_extract(state,'$.story') FROM interactive_cards "
            "WHERE json_type(state,'$.story')='text' AND json_extract(state,'$.program.rules') IS NULL "
            "AND message_id IN (SELECT id FROM messages)"
        ).fetchall()
        for mid, cid, story in rows:
            msg = get(db, "messages", mid)
            for view in msg.get("cards", []):
                if view.get("id") != cid or view.get("type") != "interactive" or "story" in view:
                    continue
                body = view.get("intro", view.get("text", ""))
                if story and (body == story or body.startswith(story + "\n")):
                    view["story"] = story
                    store.update(db, msg)
                break
        db.execute("INSERT INTO meta VALUES ('card_story_v1','1')")
    if not db.execute("SELECT 1 FROM meta WHERE k='card_inventory_rows_v1'").fetchone():
        rows = db.execute(
            "SELECT state,message_id FROM interactive_cards "
            "WHERE json_extract(state,'$.program.layout')='list' "
            "AND json_type(state,'$.program.vars')='object' AND json_type(state,'$.program.rules') IS NULL"
        ).fetchall()
        for raw, mid in rows:
            state = json.loads(raw)
            items = state["program"]["nodes"][state["node"]].get("items", ())
            if len(cards.visible_items(state)) < len(items):
                message = get(db, "messages", mid)
                _reproject(db, store, state, message, card_language(db, message))
        db.execute("INSERT INTO meta VALUES ('card_inventory_rows_v1','1')")


def save_move(db, store, mid, cid, revision, state):
    msg = get(db, "messages", mid)
    for i, current in enumerate(msg["cards"]):
        if current.get("type") == "interactive" and current.get("id") == cid:
            break
    else:
        raise Fault(404, "card_not_found")
    require(current["revision"] == revision, 409, "card_stale")
    language = card_language(db, msg)
    view = cards.project(state, language=language)
    require(replace_view(msg, i, view), 409, "card_stale")
    db.execute("UPDATE interactive_cards SET state=?,pending=NULL WHERE message_id=? AND card_id=?",
               (json.dumps(state, ensure_ascii=False), mid, cid))
    store.update(db, msg)
    _, line = cards.closing_lines(state, language)
    if line:
        store.message(db, "assistant", line, msg["origin"], parent=mid,
                      source={"kind": "agent"}, author_name=msg.get("author_name"))
    return msg


class RefreshReceipt(str):
    """The result is already visible in the original message."""


def refresh(core, mid, payload, key, signature):
    """Run on the owner queue, serialized with approval and revocation."""
    require(set(payload) == {"card_id", "revision", "refresh"} and payload["refresh"] is True)
    cid, revision = payload["card_id"], payload["revision"]
    require(isinstance(cid, str) and 0 < len(cid) <= 64 and type(revision) is int and revision >= 0)
    store = core.store

    def snapshot(db):
        row = db.execute("SELECT state,pending FROM interactive_cards WHERE message_id=? AND card_id=?",
                         (mid, cid)).fetchone()
        require(row, 404, "card_not_found")
        state = json.loads(row[0])
        require("public_read" in state, 409, "card_not_refreshable")
        require(state["revision"] == revision, 409, "card_stale")
        require(row[1] is None, 409, "card_busy")
        return state

    with store.tx() as db:
        prior = db.execute("SELECT signature,status,v FROM requests WHERE k=?", (key,)).fetchone()
        if prior:
            require(prior[0] == signature, 409, "key_conflict")
            require(prior[1] == 200, 409, "card_busy")
            return json.loads(prior[2])
        state = snapshot(db)
    recipe = state["public_read"]
    try:
        action = public_data.read_action(recipe["spec"], core.gateway, recipe["language"])
    except Blocked:
        raise Fault(409, "source_blocked") from None
    action.refresh_for = (mid, cid, revision)
    for pid, _ in core.permissions.list_pending():
        if getattr(core.permissions.pending.get(pid), "refresh_for", None) == action.refresh_for:
            result = {"confirmation": str(pid)}
            with store.tx() as db:
                db.execute("INSERT INTO requests VALUES (?,?,200,?)", (key, signature, json.dumps(result)))
            return result
    download = action.run
    result = {}

    def update():
        # A pending approval may be hours old. Check before the GET as well
        # as at commit, since navigation runs independently of the owner queue.
        with store.tx() as db:
            snapshot(db)
        fresh = download().rich_cards[0].state
        fresh.update(id=cid, revision=revision + 1)
        if state["node"] in fresh["program"]["nodes"]:
            fresh["node"] = state["node"]
        with store.tx() as db:
            snapshot(db)
            result["message"] = save_move(db, store, mid, cid, revision, fresh)
            if "confirmation" not in result:
                db.execute("INSERT INTO requests VALUES (?,?,200,?)", (key, signature, json.dumps(result)))
        return RefreshReceipt("Updated" if recipe["language"] == "en" else "Данные обновлены")

    action.run = update
    outcome = core.permissions.submit(action)
    if outcome.pending_id is not None:
        pid = outcome.pending_id
        result["confirmation"] = str(pid)
        with store.tx() as db:
            core.capture(db, Reply(outcome.text, buttons=core.assistant.confirm_buttons(pid, "Обновить"),
                                   source={"kind":"system"}), "core", parent=mid)
            db.execute("INSERT INTO requests VALUES (?,?,200,?)", (key, signature, json.dumps(result)))
    else:
        require(outcome.status == "reported" and "message" in result, 503, "card_refresh_failed")
    return result


def move(core, mid, payload, key, signature):
    require(set(payload) in ({"card_id", "revision", "item_id"}, {"card_id", "revision", "value"}))
    cid, revision, item = payload["card_id"], payload["revision"], payload.get("item_id")
    typed = "value" in payload
    require(isinstance(cid, str) and len(cid) <= 64 and type(revision) is int and revision >= 0
            and ((typed and isinstance(payload["value"], str) and len(payload["value"]) <= 160) or
                 (isinstance(item, str) and cards.ID.fullmatch(item))))
    store = core.store

    def commit(db, state):
        msg = save_move(db, store, mid, cid, revision, state)
        result = {"message": msg}
        db.execute("UPDATE requests SET status=200,v=? WHERE k=?", (json.dumps(result), key))
        return result

    with store.tx() as db:
        prior = db.execute("SELECT signature,status,v FROM requests WHERE k=?", (key,)).fetchone()
        if prior:
            require(prior[0] == signature, 409, "key_conflict")
            require(prior[1] == 200, 409, "card_busy")
            return json.loads(prior[2])
        row = db.execute("SELECT state,pending FROM interactive_cards WHERE message_id=? AND card_id=?",
                         (mid, cid)).fetchone()
        require(row is not None, 404, "card_not_found")
        current = json.loads(row[0])
        require(not current["program"].get("rules"), 409, "card_archived")
        require(current["revision"] == revision, 409, "card_stale")
        require(row[1] is None, 409, "card_busy")
        try:
            if typed:
                next_state, prompt = cards.submit_input(current, payload["value"])
            else:
                next_state, prompt = cards.advance(current, item)
        except cards.InvalidCard:
            raise Fault(422 if typed else 409, "card_input_invalid" if typed else "card_move_invalid") from None
        db.execute("INSERT INTO requests VALUES (?,?,0,'{}')", (key, signature))
        if prompt is None:
            return commit(db, next_state)
        require(not core.assistant.pause.paused, 409, "card_paused")
        db.execute("UPDATE interactive_cards SET pending=? WHERE message_id=? AND card_id=?", (key, mid, cid))

    try:
        # This is a data-only completion. The dialog tool and directive pipeline is never
        # invoked on either the state or the continuation output.
        completion = core.assistant.complete_model(cards.continuation_prompt(prompt),
                                                   json.dumps(prompt, ensure_ascii=False),
                                                   source="card.continuation", role="dialog",
                                                   exclude_kinds=frozenset({"echo"}))
        try:
            continued = cards.continuation(completion.text, prompt)
        except cards.InvalidCard as error:
            continued = core.assistant.repair_card(completion.text, error, completion, context=prompt)
        if "moves" in prompt:
            next_state = cards.apply_reply(next_state, continued["move"])
        else:
            next_program, checked = continued["program"], continued["checked"]
            if "context" in current["program"]:
                next_program.setdefault("context", current["program"]["context"])
            if "on_finish" in current["program"]:
                next_program["on_finish"] = current["program"]["on_finish"]
            next_state = cards.enter(dict(next_state, program=next_program), next_program["start"])
            toggles = cards.checkboxes(next_program)
            known = cards.checkboxes(current["program"])
            preserved = set(current["checked"]) & toggles
            next_state["checked"] = sorted(preserved | (set(checked) - known))
        with store.tx() as db:
            reservation = db.execute("SELECT pending FROM interactive_cards WHERE message_id=? AND card_id=?",
                                     (mid, cid)).fetchone()
            require(reservation and reservation[0] == key, 409, "card_stale")
            return commit(db, next_state)
    except Exception as exc:
        with store.tx() as db:
            db.execute("UPDATE interactive_cards SET pending=NULL WHERE message_id=? AND card_id=? AND pending=?",
                       (mid, cid, key))
            db.execute("DELETE FROM requests WHERE k=? AND status=0", (key,))
        if isinstance(exc, Fault):
            raise
        core.log_error("card_continuation", type(exc).__name__)
        raise Fault(503, "card_continuation_failed") from None


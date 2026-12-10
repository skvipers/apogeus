"""Persist private card programs and serialize owner moves against durable revisions."""
import json

from apogeus import interactive_cards as cards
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
        db.execute("INSERT INTO meta VALUES ('card_overview_v1','1')")
    # Older clients already understand the text field. Annotate finished boards
    # in place without posting old game results as new chat messages.
    if db.execute("SELECT 1 FROM meta WHERE k='card_verdicts_v1'").fetchone():
        return
    for raw, message_json in db.execute(
        "SELECT c.state,m.v FROM interactive_cards c JOIN messages m ON m.id=c.message_id "
        "WHERE json_extract(c.state,'$.program.rules')='tic_tac_toe'"
    ).fetchall():
        state = json.loads(raw)
        if not cards.finished(state["program"]["nodes"][state["node"]]["board"]):
            continue
        message = json.loads(message_json)
        view = cards.project(state, language=card_language(db, message))
        for i, current in enumerate(message["cards"]):
            if current.get("id") == view["id"] and current != view and replace_view(message, i, view):
                store.update(db, message)
                break
    db.execute("INSERT INTO meta VALUES ('card_verdicts_v1','1')")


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


def typed_letter(db, store, message):
    """Apply a standalone owner letter only to the explicitly targeted or current round."""
    text = message.get("text", "").strip()
    if message.get("attachments") or len(text) != 1 or not text.isalpha():
        return False
    if message.get("reply_to"):
        target = message["reply_to"]
    else:
        row = db.execute(
            "SELECT a.id FROM messages a LEFT JOIN messages p ON p.id=json_extract(a.v,'$.reply_to') "
            "WHERE json_extract(a.v,'$.role')='assistant' AND COALESCE(p.seq,a.seq) < ? "
            "ORDER BY a.seq DESC LIMIT 1", (message["seq"],)).fetchone()
        if not row:
            return False
        target = row[0]
    row = db.execute("SELECT state FROM interactive_cards WHERE message_id=? "
                     "AND json_extract(state,'$.program.rules')='hangman'", (target,)).fetchone()
    if not row:
        return False
    state = json.loads(row[0])
    if cards.card_hangman.score(state)[-1]:
        return False
    if len(text.upper()) == 1 and text.upper() in cards.card_hangman.alphabet(state):
        updated = cards.submit_input(state, text)
    else:
        updated = dict(state, wrong_alphabet=True, revision=state["revision"] + 1)
    save_move(db, store, target, state["id"], state["revision"], updated)
    return True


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
        require(current["revision"] == revision, 409, "card_stale")
        require(row[1] is None, 409, "card_busy")
        try:
            if typed:
                next_state, prompt = cards.submit_input(current, payload["value"]), None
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
        game = prompt.get("rules") == "tic_tac_toe"
        question = prompt
        if game:
            board = prompt.get("board_after_x") or prompt["board"]
            question = dict(board=board, o_to_play="board_after_x" in prompt,
                            legal_cells=[i for i, cell in enumerate(board) if cell == "."])
        completion = core.assistant.complete_model(cards.GAME_CONTINUATION if game else cards.CONTINUATION,
                                                   json.dumps(question, ensure_ascii=False),
                                                   source="card.continuation", role="dialog",
                                                   exclude_kinds=frozenset({"echo"}))
        checked = []
        if game:
            next_program = cards.game_extension(completion.text, prompt)
        else:
            _, continued = cards.extract(completion.text, resume=prompt)
            if continued is None:
                raise cards.InvalidCard()
            next_program, checked = continued["program"], continued["checked"]
        if "on_finish" in current["program"]:
            next_program["on_finish"] = current["program"]["on_finish"]
        next_state.update(program=next_program, node=next_program["start"])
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


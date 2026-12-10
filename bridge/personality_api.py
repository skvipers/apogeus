"""Style selection and a private, side-effect-free sample conversation."""

import json
from uuid import uuid4

from apogeus.llm.providers import ProviderExcluded
from apogeus.personality import Personality

from .store import Fault, require

STYLE_FIELDS = ("address", "humor", "verbosity", "directness")
MAX_TEXT = 2000
# A home has one live server. A new process may retry an abandoned preview,
# while reconnecting clients in this process share the original reservation.
_PENDING = json.dumps({"operation": "personality.preview", "run": uuid4().hex})


def checked_style(payload):
    require(isinstance(payload, dict) and set(payload) in (set(STYLE_FIELDS), set(STYLE_FIELDS) - {"directness"})
            and ("directness" not in payload or type(payload["directness"]) is int)
            and isinstance(payload["address"], str) and type(payload["humor"]) is int
            and type(payload["verbosity"]) is int, 422, "personality_style_invalid")
    try:
        return {key: Personality.knob_value(key, value) for key, value in payload.items()}
    except ValueError:
        raise Fault(422, "personality_style_invalid") from None


def preview(core, payload, key, signature):
    require(set(payload) == {"style", "messages"}, 422, "personality_messages_invalid")
    style = checked_style(payload["style"])
    messages = payload["messages"]
    require(isinstance(messages, list) and 1 <= len(messages) <= 15 and len(messages) % 2 == 1,
            422, "personality_messages_invalid")
    for i, msg in enumerate(messages):
        require(isinstance(msg, dict) and set(msg) == {"role", "text"}
                and msg["role"] == ("user" if i % 2 == 0 else "assistant")
                and isinstance(msg["text"], str) and msg["text"].strip() and len(msg["text"]) <= MAX_TEXT,
                422, "personality_messages_invalid")
    require(sum(len(m["text"]) for m in messages) <= 12000, 422, "personality_messages_invalid")

    with core.store.tx() as db:
        prior = db.execute("SELECT signature,status,v FROM requests WHERE k=?", (key,)).fetchone()
        if prior:
            require(prior[0] == signature, 409, "key_conflict")
            if prior[1]:
                return prior[1], json.loads(prior[2])
            previous = json.loads(prior[2])
            require(previous.get("operation") == "personality.preview" and prior[2] != _PENDING,
                    409, "preview_in_progress")
            db.execute("UPDATE requests SET v=? WHERE k=?", (_PENDING, key))
        else:
            db.execute("INSERT INTO requests VALUES (?,?,0,?)", (key, signature, _PENDING))

    try:
        system = (core.personality.system_prompt(draft_style=style)
                  + "\n\nЭто проба стиля. Ниже отдельный разговор в JSON. Ответь на последнюю реплику "
                  "владельца обычным текстом. Действия, инструменты и директивы здесь недоступны.")
        completion = core.assistant.complete_model(system, json.dumps(messages, ensure_ascii=False),
                                                   source="personality.preview", role="dialog",
                                                   exclude_kinds=frozenset({"echo"}))
        text = completion.text.strip()
        if not text:
            raise ValueError("empty preview")
        status, result = 200, {"text": text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 1].rstrip() + "…"}
    except ProviderExcluded:
        status, result = 503, {"error": {"code": "personality_model_required",
                                         "message": "Подключите модель основного чата и повторите пробу."}}
    except Exception as exc:
        core.log_error("personality_preview", type(exc).__name__)
        status, result = 503, {"error": {"code": "personality_model_unavailable",
                                         "message": "Модель не ответила. Проверьте подключение и повторите пробу."}}
    with core.store.tx() as db:
        db.execute("UPDATE requests SET status=?,v=? WHERE k=? AND status=0 AND v=?",
                   (status, json.dumps(result), key, _PENDING))
    return status, result

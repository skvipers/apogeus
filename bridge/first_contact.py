"""First Contact records for one instance: model checks, onboarding cards and operator documents."""

import hashlib
import json
from uuid import uuid4

from apogeus import __version__

from .first_contact_preferences import identity, routine
from .store import get, require, utc

VERSION = 1
KEY = "owner.first_contact.v1"
TITLES = {
    "model": "Основная модель", "welcome": "Добро пожаловать домой", "identity": "Знакомство с Оператором",
    "routine": "Рабочий распорядок", "principles": "Принцип последнего слова",
    "readiness": "Проверка готовности", "first_task": "Первая задача",
}
OPTIONAL = ("identity", "routine", "principles", "readiness")
GUIDE = ("Первый разговор\n"
         "Откройте основной чат и задайте вопрос. Если помощник не отвечает, откройте «Модели», "
         "выберите модель для диалога и запустите проверку подключения.\n\n"
         "Команды экземпляра\n"
         "Введите /help, чтобы увидеть доступные команды, или /modules, чтобы проверить список модулей. "
         "Команда /intro позволяет вернуться к знакомству.\n\n"
         "Сведения об экземпляре\n"
         "Раскройте «Технический паспорт» в этой справке, чтобы посмотреть версию ядра, результат "
         "проверки модели, тихие часы и зарегистрированные узлы.\n\n"
         "Запросы на действия\n"
         "Введите /pending, чтобы увидеть ожидающие решения запросы. Перед подтверждением сверьте "
         "название действия и объект. Чтобы отклонить запрос, введите /no и его номер.")
RULES = ("Память можно посмотреть в настройках владельца и исправить или удалить отдельную запись. "
         "Подключайте только нужные источники. Запуск программ, отправка и публикация проходят по правилам "
         "разрешений экземпляра. Проверьте ожидаемые действия через /pending, отмените запрос через /no НОМЕР. "
         "Чтобы отозвать постоянное разрешение, администратор экземпляра удаляет соответствующую запись "
         "из data/state/choices.json или ранее выданный допуск из data/state/grants.json. "
         "Выбор режима инициативы и ознакомление с этими правилами не выдают дополнительных прав.")


def _read(db, key, default=None):
    row = db.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _save(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES (?,?)", (key, json.dumps(value, ensure_ascii=False)))


def _fingerprint(conn):
    spec = [conn.id, conn.kind, conn.model, conn.options]
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()


def begin_probe(core, conn):
    """Reserve before the slow check. Changing the connection or starting a newer check invalidates this one."""
    record = {"fingerprint": _fingerprint(conn), "probe": uuid4().hex, "status": "pending"}
    with core.store.tx() as db:
        _save(db, KEY + ".probe." + conn.id, record)
    return record


def end_probe(core, conn, record, result):
    with core.store.tx() as db:
        key = KEY + ".probe." + conn.id
        if _read(db, key) == record:
            if core.models.connections.get(conn.id) is not conn:
                return
            ok = result.get("ok") and bool((result.get("reply") or "").strip()) and conn.kind != "echo"
            _save(db, key, {**record, "status": "ready" if ok else "error",
                            "needs_auth": bool(result.get("needs_auth")), "checked_at": utc()})


def _facts(core):
    # File access and the workspace lock belong outside the owner API transaction.
    workspace = getattr(core, "workspace", None)
    try:
        nodes = workspace.list_machines() if workspace is not None else []
        node_summary = f"{len(nodes)} (в сети: {sum(n.get('status') == 'online' for n in nodes)})"
    except (OSError, ValueError):
        node_summary = "не удалось прочитать список"
    prefs = {}
    for key, reader in (("profile", identity), ("routine", routine)):
        try:
            prefs[key] = reader(core)
        except (OSError, ValueError, UnicodeError):
            prefs[key] = None
    try:
        core.memory.entries("profile")
        core.memory.entries("world")
        memory_ok = core.memory.root.is_dir() and (core.memory.root / "journal").is_dir()
    except (OSError, ValueError, UnicodeError):
        memory_ok = False
    return dict(prefs=prefs, nodes=node_summary, memory=memory_ok, capabilities={
        "project": workspace is not None,
        "plan": "calendar.events" in core.registry.services,
        "note": "note" in core.registry.commands,
        "music": "music" in core.registry.commands,
    }, modules=sorted(m.name for m in core.registry.manifests.values() if m.status != "deprecated"))


def _check(id_, label, status, detail):
    return {"id": id_, "label": label, "status": status, "detail": detail}


def _model(core, db):
    candidates = core.models.role_ids("dialog") if core.models else []
    conn = core.models.connections.get(candidates[0]) if candidates else None
    status, detail = "pending", "Выберите и проверьте модель основного чата."
    if conn and conn.kind != "echo" and conn.provider is not None:
        proof = _read(db, KEY + ".probe." + conn.id, {})
        if proof.get("fingerprint") == _fingerprint(conn):
            status = proof["status"]
            if status == "ready":
                detail = "Основная модель ответила на пробный запрос."
            elif status == "error":
                detail = ("Войдите в аккаунт провайдера и повторите проверку." if proof.get("needs_auth") else
                          "Пробный запрос не дал ответа. Проверьте провайдера и модель, затем повторите проверку.")
    return _check("model", "Модель", status, detail)


def _doc(id_, title, text):
    return dict(id=id_, title=title, text=text)


def _view(core, db, facts, record, language="ru"):
    steps = dict(record.get("steps", {}))
    model = _model(core, db)
    if model["status"] == "ready":
        steps["model"] = "completed"
    elif steps.get("model") == "completed":
        del steps["model"]
    readiness = [_check("core", "Ядро", "ready", f"Сервер Apogeus {__version__} отвечает."), model]
    readiness.append(_check("memory", "Память", "ready" if facts["memory"] else "error",
                            "Хранилище памяти доступно для чтения." if facts["memory"]
                            else "Не удалось прочитать память. Проверьте папку данных и доступ службы."))
    for pref, step, label in (("profile", "identity", "Профиль"), ("routine", "routine", "Распорядок")):
        data = facts["prefs"][pref]
        if data is None:
            status, detail = "error", "Не удалось прочитать настройки. Проверьте доступ службы к папке данных."
        elif steps.get(step) == "skipped":
            status, detail = "skipped", "Шаг пропущен. Настройки можно изменить позже."
        elif data["configured"]:
            status, detail = "ready", "Сохранённые настройки прочитаны."
        else:
            status, detail = "pending", "Можно настроить сейчас или вернуться позже."
        readiness.append(_check(pref, label, status, detail))
    name = (facts["prefs"]["profile"] or {}).get("assistant_name") or core.personality.assistant_name
    routine_values = facts["prefs"]["routine"] or {}
    passport = (f"Apogeus {__version__}\nИмя помощника: {name}\nМодель: {model['detail']}\n"
                f"Тихие часы: {routine_values.get('quiet_hours', 'нет сведений')} "
                f"({routine_values.get('timezone', 'часовой пояс неизвестен')})\n"
                f"Зарегистрированные узлы: {facts['nodes']}\nПодключённые модули: "
                + (", ".join(facts["modules"]) or "нет"))
    docs = [_doc("guide", "Руководство Оператора", GUIDE), _doc("passport", "Технический паспорт", passport),
            _doc("principles", "Правила эксплуатации", RULES)]
    if language == "en":
        model_detail = {
            "Выберите и проверьте модель основного чата.": "Select and test a model for the main chat.",
            "Основная модель ответила на пробный запрос.": "The chat model responded to the test.",
            "Войдите в аккаунт провайдера и повторите проверку.": "Sign in to the provider and repeat the test.",
        }.get(model["detail"], "No response. Check the provider and model, then try again.")
        labels = {"core": "Core", "model": "Model", "memory": "Memory", "profile": "Profile", "routine": "Routine"}
        for check in readiness:
            check["label"] = labels[check["id"]]
            if check["id"] == "core":
                check["detail"] = f"Apogeus {__version__} is responding."
            elif check["id"] == "model":
                check["detail"] = model_detail
            elif check["id"] == "memory":
                check["detail"] = ("Memory storage is readable." if facts["memory"] else
                                   "Cannot read memory. Check access to the data folder.")
            else:
                check["detail"] = {"ready": "Saved settings loaded.", "pending": "Set this up now or return later.",
                                   "skipped": "Skipped. You can change these settings later.",
                                   "error": "Cannot read settings. Check access to the data folder."}[check["status"]]
        nodes = facts["nodes"].replace("в сети:", "online:").replace("не удалось прочитать список", "unavailable")
        docs = [
            _doc("guide", "Operator guide",
                 "Start a conversation\nOpen Chat and ask a question. If the assistant does not respond, open Models, "
                 "choose a chat model and test its connection.\n\n"
                 "Commands\nUse /help to list available commands and /modules to see the modules on this instance. "
                 "Use /intro to reopen first-time setup.\n\n"
                 "Instance details\nOpen Instance details to check the core version, model test result, quiet hours "
                 "and registered devices.\n\n"
                 "Action requests\nUse /pending to review outstanding requests. Check the action and its target "
                 "before approving. To decline, enter /no followed by the request number."),
            _doc("passport", "Instance details",
                 f"Apogeus {__version__}\nAssistant name: {name}\nModel: {model_detail}\n"
                 f"Quiet hours: {routine_values.get('quiet_hours', 'unknown')} "
                 f"({routine_values.get('timezone', 'unknown time zone')})\nRegistered devices: {nodes}\n"
                 f"Loaded modules: {', '.join(facts['modules']) or 'none'}"),
            _doc("principles", "Operating guidelines",
                 "Review, correct or delete individual memory entries in owner settings. Connect only the sources "
                 "you need. Running programs, sending messages and publishing are subject to instance permissions. "
                 "Use /pending to review requests and /no NUMBER to decline one. To revoke a persistent permission, "
                 "the administrator removes its entry from data/state/choices.json or its earlier grant from "
                 "data/state/grants.json. Choosing an initiative mode or reading these guidelines grants no permissions."),
        ]
    act = record.get("act")
    if act:
        docs.append(act)
    current = next((s for s in TITLES if s != "model" and s not in steps), None)
    return dict(version=VERSION, state="completed" if act else "active" if record else "pending",
                current_step=current, steps=steps, readiness=readiness, capabilities=facts["capabilities"],
                documents=docs, act=act)


def view(core, language="ru"):
    facts = _facts(core)
    with core.store.tx() as db:
        return _view(core, db, facts, _read(db, KEY, {}), language)


def _card(core, db, record, step, status, title, text, **fields):
    kind = ("readiness_report" if step == "readiness" else "operator_notice" if step in ("principles", "act")
            else "onboarding_step")
    card = dict(type=kind, id=f"first-contact:v1:{step}", step=step, status=status, title=title, text=text, actions=[], **fields)
    full_text = title + "\n" + text
    messages = record.setdefault("messages", {})
    if step not in messages:
        item = core.store.message(db, "assistant", full_text, "core", source={"kind": "system"}, cards=[card])
        messages[step] = item["id"]
    else:
        item = get(db, "messages", messages[step])
        if item.get("cards") != [card]:
            item.update(text=full_text, cards=[card])
            core.store.update(db, item)


def advance(core, payload, key, signature):
    require(set(payload) == {"step", "status"} and isinstance(payload["step"], str)
            and payload["step"] in TITLES and payload["status"] in ("completed", "skipped"))
    step, status = payload["step"], payload["status"]
    facts = _facts(core)
    with core.store.tx() as db:
        prior = db.execute("SELECT signature FROM requests WHERE k=?", (key,)).fetchone()
        record = _read(db, KEY, {})
        if prior:
            require(prior[0] == signature, 409, "key_conflict")
            return _view(core, db, facts, record)
        record.setdefault("started_at", utc())
        steps = record.setdefault("steps", {})
        if step in OPTIONAL:
            earlier = ("welcome", *OPTIONAL[:OPTIONAL.index(step)])
            require(all(item in steps for item in earlier), 409, "first_contact_step_order")
        if step == "model" and status == "completed":
            require(_model(core, db)["status"] == "ready", 409, "model_check_required")
        if status == "completed" and step in ("identity", "routine"):
            pref = facts["prefs"]["profile" if step == "identity" else "routine"]
            require(pref is not None and pref["configured"], 409, "preferences_not_saved")
        if (step == "welcome" and status == "skipped") or step == "first_task":
            steps.setdefault("welcome", "skipped")
            for item in OPTIONAL:
                steps.setdefault(item, "skipped")
        steps[step] = status
        current = _view(core, db, facts, record)
        extra = {}
        detail = {
            "model": "Получен ответ на пробный запрос.", "welcome": "Знакомство началось.",
            "identity": "Параметры обращения сохранены.", "routine": "Параметры распорядка сохранены.",
            "principles": RULES, "first_task": "Открыт основной чат.",
            "readiness": "\n".join(f"{r['label']}: {r['detail']}" for r in current["readiness"]),
        }[step]
        if status == "skipped" and step != "first_task":
            detail = ("Переход без завершения проверки.\n" + detail if step == "readiness"
                      else "Шаг пропущен. К нему можно вернуться через /intro.")
        if status == "completed" and step in ("identity", "routine"):
            pref = facts["prefs"]["profile" if step == "identity" else "routine"]
            if step == "identity":
                detail = (f"Имя помощника: {pref['assistant_name']}. Обращение: на «{pref['address']}». "
                          + (f"Имя Оператора: {pref['owner_name']}." if pref['owner_name'] else "Без обращения по имени."))
            else:
                mode = {"quiet": "по запросу", "balanced": "умеренный", "active": "активный"}[pref["initiative_mode"]]
                detail = f"Режим: {mode}. Тихие часы: {pref['quiet_hours']}. Часовой пояс: {pref['timezone']}."
            extra["fields"] = {k: v for k, v in pref.items() if k != "configured"}
        if step == "readiness":
            extra["readiness"] = current["readiness"]
        _card(core, db, record, step, status, TITLES[step], detail, **extra)
        if step == "first_task" and not record.get("act"):
            name = (facts["prefs"]["profile"] or {}).get("assistant_name") or core.personality.assistant_name
            done = [TITLES[s] for s in TITLES if current["steps"].get(s) == "completed"]
            skipped = [TITLES[s] for s in TITLES if current["steps"].get(s) == "skipped"]
            text = (f"Первое знакомство: {record['started_at'][:10]}. Помощник: {name}.\n"
                    f"Завершено: {', '.join(done) or 'нет'}.\nПропущено: {', '.join(skipped) or 'нет'}.")
            act = dict(_doc("act", "Акт ввода в эксплуатацию", text), created_at=utc())
            record["act"] = act
            _card(core, db, record, "act", "completed", act["title"], text)
        _save(db, KEY, record)
        # A retry returns the current checkpoint instead of regressing a newer device.
        db.execute("INSERT INTO requests VALUES (?,?,200,'{}')", (key, signature))
        return _view(core, db, facts, record)

"""Привязка подтверждённого владельцем личного чата."""


def pair(home) -> int:
    """Показывает, кто писал боту, и по выбору владельца записывает owner_chat_id и enabled в конфиг."""
    import json
    import re

    from apogeus.config import Config
    from apogeus.gateway import Gateway, load_secrets
    from .telegram import API

    cfg = Config.load(home)
    gw = Gateway(load_secrets(cfg.secrets_dir), cfg.get("gateway.allow", {}), cfg.data_dir / "logs" / "gateway.jsonl",
                 log_max_bytes=cfg.get("gateway.log_max_bytes", 5242880),
                 secret_allow=cfg.get("gateway.secret_allow", {}))
    if not gw.has_secret("TELEGRAM_TOKEN"):
        print(f"Нет TELEGRAM_TOKEN в {cfg.secrets_dir}\\telegram.env")
        return 1
    status, body = gw.request("channel.telegram", "POST", API + "getUpdates", json_body={"timeout": 0})
    data = json.loads(body)
    if status != 200 or not data.get("ok"):
        print(f"Telegram ответил {status}: {data.get('description', '')}")
        return 1
    chats = {}
    for upd in data.get("result", []):
        chat = (upd.get("message") or {}).get("chat") or {}
        if chat.get("type") == "private":
            chats[chat["id"]] = chat.get("username") or chat.get("first_name") or "?"
    if not chats:
        print("Боту никто не писал. Отправь ему любое сообщение и запусти pair снова.")
        return 1
    items = list(chats.items())
    for i, (cid, name) in enumerate(items, 1):
        print(f"{i}. @{name} (chat id {cid})")
    choice = input("Номер владельца (Enter — отмена): ").strip()
    if not choice.isdigit() or not 1 <= int(choice) <= len(items):
        print("Отменено.")
        return 1
    cid = items[int(choice) - 1][0]
    path = cfg.home / "config" / "apogeus.toml"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    header = re.search(r"(?m)^[ \t]*\[telegram\][ \t]*(?:#.*)?$", text)
    if header:
        start = header.end()
        following = re.search(r"(?m)^[ \t]*\[", text[start:])
        end = start + following.start() if following else len(text)
        section = text[start:end]
    else:
        text = text.rstrip() + "\n\n[telegram]"
        start = end = len(text)
        section = "\n"
    for key, value in (("owner_chat_id", str(cid)), ("enabled", "true")):
        setting = re.compile(rf"(?m)^([ \t]*{key}[ \t]*=[ \t]*)[^#\n]+")
        if setting.search(section):
            section = setting.sub(lambda match: match[1] + value + " ", section)
        else:
            section = section.rstrip() + f"\n{key} = {value}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text[:start] + section + text[end:], encoding="utf-8")
    print(f"Привязан chat id {cid}. Telegram включён в {path}")
    return 0

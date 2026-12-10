"""Named owner-interface themes."""
import json
import re
from threading import Lock


# Match the Windows client's built-in design palettes; the mode selects the variant.
BUILTIN_THEMES = {
    name: {"mode": mode, "light": {"seed": "#285E78"}, "dark": {"seed": "#81C5E8"}}
    for name, mode in (("Domestic", "light"), ("Midnight", "dark"))
}

def validate(spec):
    if not isinstance(spec, dict) or set(spec) - {"name", "light", "dark", "mode", "radius", "density", "font"}:
        raise ValueError("Неизвестные поля темы")
    if not isinstance(spec.get("name"), str) or not re.fullmatch(r"[\w -]{1,48}", spec["name"]) or not spec["name"].strip():
        raise ValueError("Нужно название темы (1–48 символов)")
    for mode in ("light", "dark"):
        colors = spec.get(mode)
        if not isinstance(colors, dict) or "seed" not in colors or set(colors) - {"seed", "background", "card", "accent", "text"}:
            raise ValueError(f"Проверь палитру {mode}")
        if not all(isinstance(v, str) and re.fullmatch(r"#[a-fA-F0-9]{6}", v) for v in colors.values()):
            raise ValueError("Цвет должен иметь формат #RRGGBB")
    if spec.get("mode", "system") not in ("system", "light", "dark") or spec.get("font", "sans") not in ("sans", "serif", "mono"):
        raise ValueError("Неизвестный режим или шрифт")
    for field, low, high in (("radius", 0, 32), ("density", -3, 3)):
        v = spec.get(field, 0)
        if type(v) not in (int, float) or not low <= v <= high:
            raise ValueError(f"{field}: допустимо от {low} до {high}")
    return spec


def setup(api):
    store = api.store("themes.json", {"active": "", "themes": {}})

    lock = Lock()

    def themes(name=None):
        with lock:
            state = store.load()
            available = {name: dict(spec, name=name) for name, spec in BUILTIN_THEMES.items()}
            available.update(state["themes"])
            if name is not None:
                if name and name not in available:
                    return None
                if state["active"] != name:
                    state["active"] = name
                    store.save(state)
            return {
                "active": available.get(state["active"], {}),
                "names": sorted(available, key=str.casefold),
                "themes": available,
            }

    def save_preview(reply):
        # A model response is data. Never run chat commands or directives from it.
        try:
            spec = validate(json.loads(reply))
        except (ValueError, TypeError, RecursionError):
            return {"error": "invalid_theme"}
        with lock:
            state = store.load()
            name = spec["name"].strip()
            base = name
            suffix = 2
            while name in state["themes"] or name in BUILTIN_THEMES:
                label = f" {suffix}"
                name = base[:48 - len(label)] + label
                suffix += 1
            spec["name"] = name
            state["themes"][name] = spec
            store.save(state)
            return {"theme": spec}

    def active():
        return themes()["active"]

    api.provide("appearance", active)
    api.provide("appearance_themes", themes)
    api.expose("appearance.save_preview", save_preview)

    @api.command("theme", "Темы: /theme, /theme use Имя, /theme export Имя, /theme import JSON, /theme reset")
    def command(args):
        if args.startswith("export "):
            name = args[7:].strip()
            spec = themes()["themes"].get(name)
            if spec is None:
                return "Тема с таким именем не найдена."
            data = json.dumps(spec, ensure_ascii=False, indent=2).encode("utf-8")
            return api.file(f"Тема «{name}». Для импорта: /theme import и содержимое JSON.", "theme.json", data)
        if args.startswith("import "):
            saved = save_preview(args[7:].strip())
            if "error" in saved:
                return "Проверь JSON темы, включая обе палитры."
            return f"Сохранена тема «{saved['theme']['name']}»."
        result = None
        if args == "reset":
            result = themes("")
        elif args.startswith("use ") and args[4:].strip():
            result = themes(args[4:].strip())
        if result is not None:
            return "Тема: " + result["active"].get("name", "Стандартная")
        current = themes()
        text = ("Текущая: " + current["active"].get("name", "Стандартная")
                + ". Сохранённые: " + (", ".join(current["names"]) or "пока нет"))
        return api.buttons(text, [(f"/theme export {name}", f"Поделиться · {name}") for name in current["names"]])

    @api.directive("app_theme", r"^@app_theme[ \t]+([^\n]+)$",
                   "По просьбе владельца создать тему приложения добавь строку @app_theme и компактный JSON. "
                   "Поля name, light и dark обязательны. Обе палитры содержат seed и по желанию background, card, accent, text "
                   "(#RRGGBB, подбери контраст). mode: system/light/dark, radius: 0..32, density: -3..3, font: sans/serif/mono. "
                   "Действие apply сохраняет и применяет тему; для черновика используй save. Формат строки: "
                   '@app_theme {"action":"apply","theme":{"name":"Мята","light":{"seed":"#397764"},"dark":{"seed":"#86C9AE"}}}')
    def generate(matches):
        try:
            payload = json.loads(matches[0])
            if not isinstance(payload, dict) or payload.get("action") not in ("apply", "save"):
                raise ValueError("Нужно действие apply или save")
            spec = validate(payload.get("theme"))
            with lock:
                state = store.load()
                name = spec["name"]
                if payload["action"] == "save" and name == state["active"]:
                    raise ValueError("Для черновика выбери другое имя")
                state["themes"][name] = spec
                if payload["action"] == "apply":
                    state["active"] = name
                store.save(state)
            return [("Применена тема «" if payload["action"] == "apply" else "Сохранена тема «") + name + "»."]
        except ValueError as exc:
            return ["Тема отклонена: " + str(exc)]

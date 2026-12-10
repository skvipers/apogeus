"""Private word-guessing rules for model-authored cards. Moves require no provider."""
import re
import string

from .card_blocks import check, fields, label, validate_blocks

EN = string.ascii_uppercase
RU = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ"
PAGE = 18


def validate(program):
    fields(program, "version rules title word stages")
    check(type(program.get("version")) is int and program["version"] == 1)
    title = label(program.get("title"), 120)
    word = program.get("word")
    check(isinstance(word, str) and re.fullmatch(r"[a-zA-Z]{3,24}|[А-Яа-яЁё]{3,24}", word))
    check(word.casefold() not in title.casefold())
    if "stages" in program:
        stages = program["stages"]
        check(isinstance(stages, list) and len(stages) == 7)
        for block in stages:
            validate_blocks([block])
            check(block["type"] == "diagram")
            visible = [block["title"], block["description"], *(e.get("text", "") for e in block["elements"])]
            check(all(word.casefold() not in text.casefold() for text in visible))


def alphabet(state):
    return EN if state["program"]["word"].isascii() else RU


def score(state):
    word = state["program"]["word"].upper()
    tried = state.get("guesses", "")
    misses = sum(c not in word for c in tried)
    return word, tried, misses, set(word) <= set(tried) or misses >= 6


def advance(state, value, *, typed):
    word, tried, _, ended = score(state)
    check(not ended)
    letters = alphabet(state)
    page = state.get("page", 0)
    updated = dict(state, wrong_alphabet=False, revision=state["revision"] + 1)
    if not typed:
        if value == "letters_page":
            updated["page"] = 1 - page
            return updated
        visible = letters[page * PAGE:(page + 1) * PAGE]
        key = next((c for c in visible if value == "guess_" + str(ord(c))), "")
        check(key and key not in tried)
    else:
        key = value.strip().upper()
        check(len(key) == 1 and key in letters)
    updated.update(guesses=tried if key in tried else tried + key, last=key, repeated=key in tried)
    return updated


def view(state, language):
    word, tried, misses, ended = score(state)
    en = language == "en"
    letters = alphabet(state)
    page = state.get("page", 0)
    mask = " ".join(c if c in tried or ended else "＿" for c in word)
    text = [mask, (f"Misses: {misses}/6" if en else f"Промахи: {misses} из 6")]
    if tried:
        text.append(("Tried: " if en else "Проверены: ") + ", ".join(tried))
    if state.get("wrong_alphabet"):
        text.append(("Use a letter from " if en else "Введите букву из алфавита ") + letters)
    elif state.get("repeated"):
        text.append(("Already tried: " if en else "Уже проверена: ") + state["last"])
    items = []
    field = {}
    if ended:
        won = misses < 6
        text.append((("You won!" if won else "Game over.") if en else
                     ("Вы угадали!" if won else "Ходы закончились.")) + " " + word)
    else:
        field["input"] = {"label": "Enter a letter" if en else "Введите букву", "max_length": 1}
        items = [dict(id="guess_" + str(ord(c)), label=c, enabled=c not in tried)
                 for c in letters[page * PAGE:(page + 1) * PAGE]]
        other = letters[:PAGE] if page else letters[PAGE:]
        items.append(dict(id="letters_page", label=f"{other[0]}–{other[-1]} →", enabled=True))
    def line(x1, y1, x2, y2):
        return dict(type="line", x1=x1, y1=y1, x2=x2, y2=y2)
    stand = [line(18,55,50,55), line(32,55,32,5), line(32,5,63,5), line(63,5,63,12)]
    figure = [dict(type="circle",cx=63,cy=17,r=5), line(63,22,63,36), line(63,25,55,32),
              line(63,25,71,32), line(63,36,56,46), line(63,36,70,46)]
    block = dict(type="diagram", title="Hangman" if en else "Виселица", description=text[1],
                 elements=stand + figure[:misses])
    if "stages" in state["program"]:
        block = state["program"]["stages"][misses]
    intro = "\n".join(text)
    title = state["program"]["title"]
    return dict(type="interactive", version=1, title=title, id=state["id"], revision=state["revision"],
                text=intro+"\n"+block["description"], intro=intro, layout="grid", columns=5, items=items, blocks=[block],
                fallback="\n".join([title, intro, block["description"], *(i["label"] for i in items)]), **field)
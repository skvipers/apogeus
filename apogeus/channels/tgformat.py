"""Markdown → HTML для Telegram (parse_mode=HTML).

Поддержано: **жирный**, __жирный__, *курсив*, _курсив_, `код`, ```блок кода```, «# заголовок» (жирным).
Всё остальное экранируется (&, <, >), так что сырой текст не может превратиться в теги.
Если разметка получилась неправильно вложенной, возвращается просто экранированный текст:
Telegram отвергает кривой HTML целиком, а потерять форматирование лучше, чем сообщение.
"""
from __future__ import annotations

import html
import re

FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)(?:```|\Z)", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|(?<![\w_])__(?=\S)(.+?)(?<=\S)__(?![\w_])")
ITALIC_RE = re.compile(r"(?<![\w*])\*(?![\s*])([^*\n]+?)(?<![\s*])\*(?![\w*])|(?<![\w_])_(?![\s_])([^_\n]+?)(?<![\s_])_(?![\w_])")
HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*#*$", re.MULTILINE)
LANG_RE = re.compile(r"[A-Za-z0-9_+\-]{1,20}")
SLOT_RE = re.compile(r"\x00(\d+)\x00")
TAG_RE = re.compile(r"<(/?)(b|i|code|pre)(?: [^>]*)?>")


def _esc(s: str) -> str:
    return html.escape(s, quote=False)


def _balanced(out: str) -> bool:
    stack = []
    for m in TAG_RE.finditer(out):
        if m.group(1):
            if not stack or stack.pop() != m.group(2):
                return False
        else:
            stack.append(m.group(2))
    return not stack


def _inline(text: str) -> str:
    slots: list[str] = []

    def take_code(m):
        slots.append(f"<code>{_esc(m.group(1))}</code>")
        return f"\x00{len(slots) - 1}\x00"

    text = INLINE_CODE_RE.sub(take_code, text)
    text = _esc(text)
    text = HEADING_RE.sub(lambda m: f"<b>{m.group(1)}</b>", text)
    text = BOLD_RE.sub(lambda m: f"<b>{m.group(1) or m.group(2)}</b>", text)
    text = ITALIC_RE.sub(lambda m: f"<i>{m.group(1) or m.group(2)}</i>", text)
    return SLOT_RE.sub(lambda m: slots[int(m.group(1))], text)


def to_html(text: str) -> str:
    text = text.replace("\x00", "")
    out, pos = [], 0
    for m in FENCE_RE.finditer(text):
        out.append(_inline(text[pos:m.start()]))
        lang, body = m.group(1).strip(), m.group(2).rstrip("\n")
        cls = f' class="language-{lang}"' if LANG_RE.fullmatch(lang) else ""
        if lang and not cls:
            body = lang + "\n" + body  # Text after ``` is not a language tag — preserve it as body text
        out.append(f"<pre><code{cls}>{_esc(body)}</code></pre>" if cls else f"<pre>{_esc(body)}</pre>")
        pos = m.end()
    out.append(_inline(text[pos:]))
    result = "".join(out)
    return result if _balanced(result) else _esc(text)

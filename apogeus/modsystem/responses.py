"""Типы регистраций и структурированных ответов модулей."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable


@dataclass
class Command:
    name: str
    help: str
    handler: Callable[[str], str]
    module_id: str


@dataclass
class Tool:
    """Инструмент, который модель вызывает сама (@use). Только чтение — по контракту модуля."""
    name: str
    help: str
    fn: Callable[[str], str]
    module_id: str
    read_only: bool = False  # Full results from this read tool can be referenced in context


@dataclass(frozen=True)
class ToolResult:
    text: str
    can_reference: bool = False
    complete: bool = True


@dataclass
class Job:
    name: str
    every_s: int
    fn: Callable[[], None]
    module_id: str
    next_at: float = 0.0


@dataclass
class Directive:
    """Директива модели (@имя ...), зарегистрированная модулем."""
    name: str
    pattern: re.Pattern
    handler: Callable[[list[str]], object] | Callable[[list[str], str], object]
    module_id: str
    prompt: str = ""
    reminder: str = ""
    card_only: bool = False
    no_card_log: bool = False
    with_request: bool = False


class CardText(str):
    """Строка-ответ команды с приложенной SVG-карточкой. Везде, где ждут str (журнал, история), это обычный текст."""

    def __new__(cls, text: str, name: str, svg: str):
        obj = super().__new__(cls, text)
        obj.card_name, obj.card_svg = name, svg
        return obj


class ImageText(str):
    """Строка-ответ команды с готовыми картинками [(имя.jpg|png, байты)] — уходят фото рядом с текстом."""

    def __new__(cls, text: str, images: list):
        obj = super().__new__(cls, text)
        obj.images = list(images)
        return obj


class FileText(str):
    """Строка-ответ команды с одним файлом-документом: уходит одним сообщением, текст — подписью к файлу."""

    def __new__(cls, text: str, name: str, data: bytes):
        obj = super().__new__(cls, text)
        obj.file_name, obj.file_data = name, data
        return obj


class ButtonText(str):
    """Строка-ответ команды с кнопками [(команда, подпись)]: нажатие выполнит команду как набранную владельцем."""

    def __new__(cls, text: str, buttons: list):
        obj = super().__new__(cls, text)
        obj.offer_buttons = list(buttons)
        return obj


class ConfirmText(str):
    """Ответ, ждущий подтверждения: ядро вешает кнопки «<yes_label>»/«Отмена» по confirm_pid."""

    def __new__(cls, text: str, pid: int, yes_label: str):
        obj = super().__new__(cls, text)
        obj.confirm_pid, obj.yes_label = pid, yes_label
        return obj

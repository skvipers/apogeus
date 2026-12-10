"""Локальная консоль владельца. Содержание, команды и разрешения задаёт Assistant."""
from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
import queue
import re
import shutil
import stat
import sys
import tempfile
import threading
import time

from .. import __version__
from ..media.sentfiles import MAX_ONE


# brand/onbrand and data roles from Apogeus Design Code v0.2.
BRAND = "48;2;255;118;21;38;2;38;23;14;1"
DATA = {"domestic": "38;2;40;94;120", "midnight": "38;2;129;197;232"}
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
GUIDE = """Терминал
  :commands [поиск]   Найти команду по имени или описанию
  :history             Последние записи диалога
  :attach <файл.pdf>   Приложить локальный PDF к диалогу (до 20 МиБ)
  :paste               Ввести несколько строк, затем :send или :cancel
  :pick N              Выбрать действие под ответом
  :refresh             Получить готовые фоновые отчёты
  :quit                Завершить сеанс

Проекты  /pm     Агенты  /agents     Модели  /models     Справка ядра  /help"""


def clean(value) -> str:
    return CONTROL.sub("", str(value).replace("\r\n", "\n"))


def supports_color():
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ or os.getenv("TERM") == "dumb":
        return False
    if os.name == "nt":
        import ctypes
        import msvcrt
        from ctypes import wintypes
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdout.fileno()))
        mode = wintypes.DWORD()
        kernel = ctypes.windll.kernel32
        return bool(kernel.GetConsoleMode(handle, ctypes.byref(mode))
                    and kernel.SetConsoleMode(handle, mode.value | 0x0004))
    return True


class Terminal:
    def __init__(self, app, theme):
        self.app = app
        self.assistant = app.assistant
        self.theme = theme
        self.color = supports_color()
        self.actions = {}
        self.next_id = 1
        self.notices = queue.SimpleQueue()

    def paint(self, text, style):
        text = clean(text)
        return f"\033[{style}m{text}\033[0m" if self.color else text

    def heading(self, text):
        print(self.paint(text, DATA[self.theme]))

    def welcome(self):
        width = shutil.get_terminal_size().columns
        title = self.paint(" APOGEUS ", BRAND)
        print(title, " HELION DOMESTIC SYSTEMS" if width >= 46 else "")
        print(f"Консоль оператора · v{__version__}")
        print(f"Диалог · {clean(self.app.provider.name)}")
        print(clean(self.app.cfg.home))
        print("─" * min(width, 64))
        print(":help · команды консоли    /help · команды ядра")

    def send(self, text, buttons=None):
        if text:
            print(clean(text))
        group = self.next_id
        for row in buttons or ():
            for label, target in row:
                if target.startswith(("https://", "http://")):
                    print(f"{clean(label)} · {clean(target)}")
                    continue
                key = str(self.next_id)
                self.actions[key] = (group, target)
                self.next_id += 1
                self.heading(f"  :pick {key}  {clean(label)}")

    def send_file(self, name, data, caption=""):
        if caption:
            self.send(caption)
        out = self.app.cfg.data_dir / "outbox"
        basename = re.sub(r"[^\w.()-]", "_", PureWindowsPath(name).name)[:120]
        path = Path(basename or "file")
        try:
            out.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=out, prefix=path.stem + "-", suffix=path.suffix,
                                             delete=False) as f:
                try:
                    f.write(data)
                except OSError:
                    f.close()
                    Path(f.name).unlink(missing_ok=True)
                    raise
        except OSError as exc:
            self.send(f"Не удалось сохранить {basename}: {exc}")
            return
        self.send(f"Файл · {f.name}")

    send_photo = send_file

    def send_card(self, name, data, caption, buttons=None):
        self.send(caption, buttons)
        self.send_file(name, data)

    def notify(self, text, buttons=None):
        # Flush notifications from worker threads between prompts.
        self.notices.put((text, buttons))

    def flush(self):
        self.app.drain_outbox(self)
        while True:
            try:
                text, buttons = self.notices.get_nowait()
            except queue.Empty:
                return
            self.heading("Система")
            self.send(text, buttons)

    def show_reply(self, reply):
        if reply.text or reply.buttons or reply.files:
            self.heading(self.assistant.personality.assistant_name)
            self.app.deliver(self, reply)

    def request(self, text):
        if not self.color:
            return self.assistant.handle_full(text)
        done = threading.Event()
        started = time.monotonic()

        def activity():
            while not done.wait(0.5):
                elapsed = int(time.monotonic() - started)
                status = f"Обработка · {elapsed} с"
                width = shutil.get_terminal_size().columns
                print("\r" + self.paint(status[:max(0, width - 1)], DATA[self.theme]), end="", flush=True)

        worker = threading.Thread(target=activity, daemon=True)
        worker.start()
        try:
            return self.assistant.handle_full(text)
        finally:
            done.set()
            worker.join()
            print("\r\033[2K", end="", flush=True)

    def pick(self, key):
        if key not in self.actions:
            self.send("Нет такого действия. Введите :pick и номер под ответом.")
            return
        group, target = self.actions[key]
        self.actions = {k: v for k, v in self.actions.items() if v[0] != group}
        reply, notice = self.assistant.handle_callback(target)
        if notice and not reply.text:
            self.send(notice)
        self.show_reply(reply)
        self.app.tick()

    def paste(self):
        self.send("Введите текст. Отдельная строка :send отправит его, :cancel отменит ввод.")
        lines = []
        while True:
            line = input()
            if line == ":send":
                return "\n".join(lines)
            if line == ":cancel":
                return ""
            lines.append(line)

    def attach(self, argument):
        if argument[:1] in ('"', "'") and len(argument) > 1 and argument[-1] == argument[0]:
            argument = argument[1:-1]
        win_path = PureWindowsPath(argument)
        if (not argument or win_path.suffix.lower() != ".pdf"
                or win_path.drive.startswith("\\\\") or ":" in argument[len(win_path.drive):]
                or any(ord(char) < 32 for char in argument) or win_path.is_reserved()):
            self.send("Укажите локальный PDF командой :attach <файл.pdf>.")
            return
        try:
            path = Path(argument).expanduser()
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("Для вложения нужен обычный файл PDF.")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                opened = os.fstat(stream.fileno())
                if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                    raise ValueError("Файл изменился во время открытия. Повторите команду.")
                if opened.st_size > MAX_ONE:
                    raise ValueError("Размер PDF превышает 20 МиБ.")
                data = stream.read(MAX_ONE + 1)
            if len(data) > MAX_ONE:
                raise ValueError("Размер PDF превышает 20 МиБ.")
            if not data.startswith(b"%PDF-"):
                raise ValueError("В файле отсутствует заголовок PDF.")
            if not self.app.sent_files.save_received(path.name, data):
                raise ValueError("Не удалось сохранить PDF в файлах диалога.")
        except ValueError as exc:
            self.send(str(exc))
            return
        except (OSError, RuntimeError):
            self.send("Не удалось прочитать или сохранить PDF. Проверьте путь и права доступа.")
            return
        notice = f"Вложение владельца · {path.name}"
        self.send(notice)
        try:
            self.assistant.record_event(notice)
        except OSError:
            self.send("PDF сохранён. Запись о вложении в истории диалога недоступна.")

    def run(self):
        self.app.notifier.send = self.notify
        self.welcome()
        try:
            while True:
                self.flush()
                prompt = self.paint("\n› ", DATA[self.theme]) if sys.stdin.isatty() else ""
                text = input(prompt).strip()
                if not text or text == ":quit":
                    break
                cmd, _, arg = text.partition(" ")
                arg = arg.strip()
                if cmd == ":help":
                    print(GUIDE)
                elif cmd == ":commands":
                    items, _ = self.assistant.menu()
                    matches = [f"/{n}  {desc}" for n, desc in items
                               if arg.casefold() in f"/{n} {desc}".casefold()]
                    self.send("\n".join(matches) or "Совпадений нет.")
                elif cmd == ":history":
                    rows = self.assistant.history(20)
                    if not rows:
                        self.send("История пока пуста.")
                    for row in rows:
                        role = row.get("role")
                        label = {"owner": "Вы", "assistant": self.assistant.personality.assistant_name}
                        self.heading(label.get(role, "Система"))
                        self.send(row.get("text", ""))
                elif cmd == ":pick":
                    self.pick(arg)
                elif cmd == ":attach":
                    self.attach(arg)
                elif cmd == ":refresh":
                    self.app.tick()
                elif cmd.startswith(":") and cmd != ":paste":
                    self.send("Неизвестная команда терминала. Список — :help.")
                else:
                    if cmd == ":paste":
                        text = self.paste()
                    if text.strip():
                        self.show_reply(self.request(text))
                        self.app.tick()
        except (KeyboardInterrupt, EOFError):
            print()
        return 0

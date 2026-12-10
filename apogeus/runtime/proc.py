"""Единый запуск дочерних процессов и слот фоновых задач.

Убирает расходящиеся копии Popen / taskkill / Thread / Lock по модулям:
- kill_tree: гарантированно завершает процесс вместе с потомками (без всплывающей консоли на Windows);
- run_process: единый запуск с child_env(), таймаутом, отменой через Event, построчным чтением или
  выводом через временный файл (чтобы внуки не вешали pipe) и декодированием консольных кодировок;
- BackgroundSlot: одиночная фоновая задача с защитой от повторного запуска, отменой и режимом
  «подождать N секунд синхронно, иначе уйти в фон и уведомить позже».
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, TypeVar

from . import procout
from .childenv import child_env

T = TypeVar("T")

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def kill_tree(proc: subprocess.Popen, timeout: float = 20) -> None:
    """Убить процесс со всеми потомками. Безопасен для моков без int-pid."""
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, stdin=subprocess.DEVNULL,
                    timeout=timeout, creationflags=NO_WINDOW,
                )
            else:
                import signal
                os.killpg(pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


@dataclass
class ProcResult:
    """Результат запуска дочернего процесса."""
    returncode: int | None
    output: str
    elapsed: float
    status: str  # "ok" | "fail" | "timeout" | "stopped"

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _popen_kwargs(cwd: Path | str, env: dict, new_group: bool) -> dict:
    kw: dict = {"cwd": str(cwd), "env": env, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = NO_WINDOW | (NEW_GROUP if new_group else 0)
    elif new_group:
        kw["start_new_session"] = True
    return kw


def _resolve_cmd(cmd: list[str], env: dict) -> list[str]:
    out = [str(c) for c in cmd]
    if os.name == "nt" and out and not os.path.dirname(out[0]):
        # Windows resolves executables using the parent PATH rather than child env — resolve manually (e.g. .venv first)
        found = shutil.which(out[0], path=env.get("PATH"))
        if found:
            out[0] = found
    return out


def run_process(
    cmd: list,
    cwd: Path | str,
    *,
    env: dict | None = None,
    timeout: float | None = None,
    stop: threading.Event | None = None,
    on_line: Callable[[str], None] | None = None,
    file_output: bool = False,
    new_group: bool = True,
) -> ProcResult:
    """Запустить внешний процесс с чистым окружением, таймаутом и отменой.

    Бросает OSError, если процесс не удалось запустить.
    """
    use_env = child_env() if env is None else env
    argv = _resolve_cmd(cmd, use_env)
    kw = _popen_kwargs(cwd, use_env, new_group)
    t0 = time.monotonic()

    if file_output:
        return _run_file_output(argv, kw, timeout, stop, t0)
    if on_line is not None:
        return _run_streaming(argv, kw, timeout, stop, on_line, t0)
    return _run_pipe(argv, kw, timeout, stop, t0)


def _run_file_output(argv: list[str], kw: dict, timeout: float | None,
                     stop: threading.Event | None, t0: float) -> ProcResult:
    # Redirect output to a temp file instead of a pipe so hung grandchildren cannot hold the pipe open after kill_tree
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, **kw)
        reason = ""
        if stop is None:
            try:
                p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                kill_tree(p)
                reason = "timeout"
        else:
            deadline = (t0 + timeout) if timeout is not None else None
            while p.poll() is None:
                if stop.is_set():
                    kill_tree(p)
                    reason = "stopped"
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    kill_tree(p)
                    reason = "timeout"
                    break
                try:
                    p.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    continue
        elapsed = time.monotonic() - t0
        if reason:
            return ProcResult(None, "", elapsed, reason)
        out.seek(0)
        text = procout.decode(out.read())
        rc = p.returncode
        return ProcResult(rc, text, elapsed, "ok" if rc == 0 else "fail")


def _run_streaming(argv: list[str], kw: dict, timeout: float | None,
                   stop: threading.Event | None, on_line: Callable[[str], None], t0: float) -> ProcResult:
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
    reason: list[str] = []
    done = threading.Event()
    timer: threading.Timer | None = None

    def abort(why: str):
        if not reason:
            reason.append(why)
            kill_tree(p)

    if timeout is not None:
        timer = threading.Timer(timeout, abort, args=("timeout",))
        timer.daemon = True
        timer.start()

    if stop is not None:
        def watch_stop():
            while not done.is_set():
                if stop.is_set():
                    abort("stopped")
                    return
                done.wait(0.2)
        threading.Thread(target=watch_stop, daemon=True, name="proc-stop-watch").start()

    lines: list[str] = []
    try:
        if p.stdout is not None:
            try:
                for raw in p.stdout:
                    line = procout.decode(raw).strip()
                    if line:
                        lines.append(line)
                        on_line(line)
            finally:
                if hasattr(p.stdout, "close"):
                    p.stdout.close()
        rc = p.wait()
    finally:
        done.set()
        if timer is not None:
            timer.cancel()

    elapsed = time.monotonic() - t0
    text = "\n".join(lines)
    if reason:
        return ProcResult(None, text, elapsed, reason[0])
    return ProcResult(rc, text, elapsed, "ok" if rc == 0 else "fail")


def _run_pipe(argv: list[str], kw: dict, timeout: float | None,
              stop: threading.Event | None, t0: float) -> ProcResult:
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
    reason = ""
    raw = b""
    if stop is None:
        try:
            raw, _ = p.communicate(timeout=timeout)
            rc = p.returncode
        except subprocess.TimeoutExpired:
            kill_tree(p)
            try:
                raw, _ = p.communicate(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                raw = b""
            rc = None
            reason = "timeout"
    else:
        box: dict = {}
        reader = threading.Thread(target=lambda: box.setdefault("out", p.communicate()[0]), daemon=True)
        reader.start()
        deadline = (t0 + timeout) if timeout is not None else None
        while reader.is_alive():
            reader.join(0.25)
            if stop.is_set():
                kill_tree(p)
                reason = "stopped"
                break
            if deadline is not None and time.monotonic() >= deadline:
                kill_tree(p)
                reason = "timeout"
                break
        reader.join(5)
        raw = box.get("out") or b""
        rc = None if reason else p.poll()

    elapsed = time.monotonic() - t0
    text = procout.decode(raw)
    if reason:
        return ProcResult(rc, text, elapsed, reason)
    return ProcResult(rc, text, elapsed, "ok" if rc == 0 else "fail")


class BackgroundSlot:
    """Одиночный слот фоновой работы: один запуск за раз, флаг отмены, sync-или-bg режим."""

    def __init__(self, prefix: str):
        self.prefix = prefix
        self._lock = threading.Lock()
        self._label = ""
        self._since = 0.0
        self.stop_event = threading.Event()
        self._closed = False

    @property
    def current(self) -> str:
        with self._lock:
            return self._label

    @property
    def running(self) -> bool:
        return bool(self.current)

    @property
    def since(self) -> float:
        with self._lock:
            return self._since

    def close(self):
        """Retire this slot and cancel any current work when its module is disabled."""
        with self._lock:
            self._closed = True
            self.stop_event.set()

    def request_stop(self) -> str:
        """Попросить текущую задачу остановиться; возвращает её имя или пустую строку, если ничего не идёт."""
        with self._lock:
            if not self._label:
                return ""
            self.stop_event.set()
            return self._label

    def start(self, label: str, fn: Callable[[], None], *, thread_name: str | None = None) -> bool:
        """Запустить задачу в daemon-потоке. False, если слот уже занят."""
        with self._lock:
            if self._closed or self._label:
                return False
            self._label = label
            self._since = time.time()
            self.stop_event.clear()

        def work():
            try:
                fn()
            finally:
                with self._lock:
                    self._label = ""

        try:
            threading.Thread(target=work, daemon=True, name=thread_name or f"{self.prefix}-{label}").start()
        except RuntimeError:
            with self._lock:
                self._label = ""
            raise
        return True

    def run_sync_or_bg(
        self,
        label: str,
        fn: Callable[[], T],
        *,
        wait_s: float,
        on_late: Callable[[T | None, Exception | None], None],
        pending_text: str,
        busy_error: Callable[[str], Exception],
        thread_name: str | None = None,
    ) -> T | str:
        """Выполнить fn, дождавшись до wait_s секунд. Не успело — вернуть pending_text, а итог отдать в on_late."""
        with self._lock:
            if self._closed or self._label:
                raise busy_error(self._label or self.prefix)
            self._label = label
            self._since = time.time()
            self.stop_event.clear()

        box: dict = {}
        state = threading.Lock()

        def work():
            try:
                box["res"] = fn()
            except Exception as e:  # noqa: BLE001 — propagated to caller or on_late
                box["err"] = e
            finally:
                with self._lock:
                    self._label = ""
                with state:
                    box["done"] = True
                    late = box.get("late", False)
                if late:
                    on_late(box.get("res"), box.get("err"))

        t = threading.Thread(target=work, daemon=True, name=thread_name or f"{self.prefix}-{label}")
        try:
            t.start()
        except RuntimeError:
            with self._lock:
                self._label = ""
            raise
        t.join(wait_s)
        with state:
            if not box.get("done"):
                box["late"] = True
                return pending_text
        if "err" in box:
            raise box["err"]
        return box["res"]

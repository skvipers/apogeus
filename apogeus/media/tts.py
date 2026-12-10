"""Ответ голосом — локальный синтез русской речи, текст никуда не уходит.

Движок задаёт владелец в config/apogeus.toml (секция [tts]); без неё ответы остаются текстом:
    [tts]
    command = ["C:/piper/piper.exe", "-m", "C:/piper/ru_RU-irina-medium.onnx", "--output_file", "{out}"]
    ffmpeg = "C:/ffmpeg/bin/ffmpeg.exe"   # обязателен: wav → ogg/opus, другого формата голосового Telegram не принимает
    timeout_s = 60                        # на весь ответ
    max_chars = 600
Текст предложения идёт программе в stdin (UTF-8) либо в файл, если в command есть {text_file}; результат —
wav в {out}. Подойдёт Piper или любой скрипт на Silero с тем же соглашением. Ставит движок владелец после
своего «да»; облачного запасного движка нет (потребовал бы отдельного разрешения).

Озвучивается только короткий ответ без кода, списков, кнопок и файлов. Любой сбой — VoiceFail: вызывающий
шлёт обычный текст, причина остаётся в logs/tts.log (без текста ответа).
"""
from __future__ import annotations

import base64
import io
import os
import re
import shutil
import subprocess
import time
import uuid
import wave
from pathlib import Path

from ..runtime import procout
from ..runtime.childenv import child_env
from .voice import VoiceError, Worker

CHILD_ENV = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
MAX_CHARS = 600
CHUNK_MAX = 250          # Merge sentences up to this length to reduce engine invocations
COOLDOWN_AFTER = 3       # Consecutive failures before backing off (avoids waiting for a timeout on every reply)
COOLDOWN_S = 600
STDERR_TAIL = 160
LOAD_TIMEOUT_S = 180     # Loading torch and the Silero model into the persistent worker (prod benchmark: ~11 s)


class VoiceFail(Exception):
    """Не озвучили; текст — для журнала, не для владельца."""


_CODE = re.compile(r"```|`[^`\n]+`")
_LIST = re.compile(r"^\s*(?:[-*•–]|\d+[.)])\s+", re.M)
_URL = re.compile(r"https?://\S+|www\.\S+")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]")


def why_not_speakable(text: str, limit: int = MAX_CHARS) -> str:
    """Почему это не читается вслух; пусто — можно (коротко, без кода и списков). Для журнала, без текста."""
    t = (text or "").strip()
    if not t:
        return "пустой текст"
    if len(t) > limit:
        return f"длинный ответ ({len(t)} > {limit} симв.)"
    if _CODE.search(t):
        return "в ответе код"
    if _LIST.search(t):
        return "в ответе список"
    return ""


def speakable(text: str, limit: int = MAX_CHARS) -> bool:
    """Можно ли это читать вслух: коротко, без кода и списков."""
    return not why_not_speakable(text, limit)


def clean_for_speech(text: str) -> str:
    """Разметка, ссылки и эмодзи не читаются вслух: убираем, оставляя слова."""
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text or "")  # [text](url) -> text
    t = _URL.sub("", t)
    t = re.sub(r"</?[a-zA-Z][^>]*>", "", t)                   # HTML tags
    t = re.sub(r"(\*\*|__|\*|_|~~|`|#+\s*|>\s*)", "", t)     # markdown
    t = _EMOJI.sub("", t)
    t = t.replace("—", " — ").replace("–", "-")
    return " ".join(t.split())


def split_sentences(text: str, chunk_max: int = CHUNK_MAX) -> list[str]:
    parts = [p for p in re.split(r"(?<=[.!?…])\s+", text.strip()) if p]
    out: list[str] = []
    for p in parts:
        if out and len(out[-1]) + 1 + len(p) <= chunk_max:
            out[-1] += " " + p
        else:
            out.append(p)
    return out


def join_wavs(chunks: list[bytes]) -> bytes:
    """Склейка wav-кусков одного формата (stdlib wave)."""
    if not chunks:
        raise VoiceFail("нечего склеивать")
    first, frames = None, []
    for i, raw in enumerate(chunks):
        try:
            with wave.open(io.BytesIO(raw), "rb") as w:
                p = w.getparams()
                if first is None:
                    first = p
                elif p[:3] != first[:3]:
                    raise VoiceFail("куски разного формата")
                frames.append(w.readframes(w.getnframes()))
        except (wave.Error, EOFError) as e:
            raise VoiceFail(f"кусок {i + 1} не wav: {type(e).__name__}")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams(first)
        for f in frames:
            out.writeframes(f)
    return buf.getvalue()


def _tail(raw) -> str:
    """Последняя строка stderr движка/ffmpeg: они пишут в кодировке консоли (cp866/cp1251), не UTF-8."""
    return procout.tail(raw, STDERR_TAIL)


SILERO_VOICES = ("baya", "aidar")


def _usable(cmd) -> bool:
    return bool(cmd) and isinstance(cmd, list) and any("{out}" in str(c) for c in cmd)


def pick_engine(section: dict) -> tuple[str, list | None, str]:
    """Какой движок звучит по [tts] → (имя, command, пометка). Переключатель — строка `engine = "silero"`
    (голос — `voice = "baya"|"aidar"`, команда — `silero_command` с {out} и {voice}); Piper (`command`) —
    запасной: Silero не готов (нет команды, программы или скрипта, чужой голос) — звучит Piper, пометка
    объясняет почему."""
    piper = section.get("command")
    piper = [str(c) for c in piper] if _usable(piper) else None
    selected = str(section.get("engine", "piper")).strip().lower()
    if selected == "cosyvoice":
        server = section.get("cosyvoice_server")
        if piper and isinstance(server, list) and server and all(isinstance(s, str) and s for s in server) and shutil.which(server[0]):
            return "cosyvoice", piper, ""
        return "piper", piper, "[tts]: для CosyVoice нужны cosyvoice_server и запасная command"
    if selected != "silero":
        return "piper", piper, ""
    cmd, voice = section.get("silero_command"), str(section.get("voice", "baya")).strip().lower()
    why = ""
    if not _usable(cmd):
        why = "нет silero_command с {out}"
    elif voice not in SILERO_VOICES:
        why = f"голос {voice!r} не из {', '.join(SILERO_VOICES)}"
    else:
        cmd = [str(c).replace("{voice}", voice) for c in cmd]
        lost = [c for c in cmd[:2] if (c.endswith(".py") or c == cmd[0]) and not (Path(c).is_file() or shutil.which(c))]
        if lost:
            why = "не найдено: " + ", ".join(Path(c).name for c in lost)
        else:
            return "silero", cmd, ""
    if piper:
        return "piper", piper, f"[tts]: Silero не готов ({why}) — отвечаю голосом Piper"
    return "silero", None, f"[tts]: Silero не готов ({why}) — ответы остаются текстом"


def silero_server(cmd: list | None) -> list | None:
    """Команда постоянного процесса Silero из silero_command: `--out {out}` → `--serve` (модель и torch грузятся
    один раз, не на каждую фразу). Команда без `--out {out}` — чужой скрипт: работника нет, запуск на фразу."""
    if not cmd:
        return None
    cmd = [str(c) for c in cmd]
    for i, c in enumerate(cmd[:-1]):
        if c == "--out" and "{out}" in cmd[i + 1]:
            return cmd[:i] + cmd[i + 2:] + ["--serve"]
    return None


class Speaker:
    engine = "piper"

    def __init__(self, command: list, ffmpeg: str, work_dir: Path, timeout_s: int = 60, max_chars: int = MAX_CHARS,
                 log_path: Path | None = None, run=subprocess.run, clock=time.time, server: list | None = None,
                 fallback: list | None = None, popen=subprocess.Popen, load_timeout_s: int = LOAD_TIMEOUT_S):
        self.command = [str(c) for c in command]
        # Persistent worker (Silero): model stays in memory, warmed up once. If startup or synthesis fails,
        # the whole reply falls back to Piper, or to per-phrase command execution if Piper is absent.
        self.worker = Worker(server, Path(work_dir), popen) if server else None
        self.fallback = [str(c) for c in fallback] if fallback else self.command
        self.load_timeout = max(5, int(load_timeout_s))
        self.worker_down_until = 0.0
        self.ffmpeg = str(ffmpeg or "")
        self.work = Path(work_dir)
        self.timeout = max(5, int(timeout_s))
        self.max_chars = int(max_chars)
        self.log_path = log_path
        self._run = run
        self._clock = clock
        self.fails = 0
        self.paused_until = 0.0
        self.trace = None  # (stage: 'synth'|'ffmpeg', seconds, error or '') — per subprocess run (for benchmarking)

    @classmethod
    def from_config(cls, cfg) -> "Speaker | None":
        section = cfg.get("tts")
        section = section if isinstance(section, dict) else {}
        engine, cmd, _ = pick_engine(section)
        if not cmd:
            return None
        server = silero_server(cmd) if engine == "silero" else None
        if engine == "cosyvoice":
            server = section["cosyvoice_server"]
        piper = section.get("command") if server and _usable(section.get("command")) else None
        sp = cls(cmd, cfg.get("tts.ffmpeg", ""), cfg.data_dir / "tmp" / "tts", cfg.get("tts.timeout_s", 60),
                 cfg.get("tts.max_chars", MAX_CHARS), cfg.data_dir / "logs" / "tts.log", server=server, fallback=piper,
                 load_timeout_s=cfg.get("tts.cosyvoice_load_timeout_s", 420) if engine == "cosyvoice" else LOAD_TIMEOUT_S)
        sp.engine = engine
        return sp

    @staticmethod
    def config_problem(cfg) -> str:
        """Что не так с секцией [tts]; пусто — секции нет или всё на месте (проверка при старте)."""
        section = cfg.get("tts")
        if not section:
            return ""
        if not isinstance(section, dict):
            return "[tts]: секция не разобралась — ответы остаются текстом"
        engine, cmd, note = pick_engine(section)
        if note:
            return note        # Silero not ready: falls back to Piper or replies remain text-only
        cmd = cmd or section.get("command")
        if not cmd or not isinstance(cmd, list):
            return "[tts]: command должен быть списком строк — ответы остаются текстом"
        if not any("{out}" in str(c) for c in cmd):
            return "[tts]: в command нет {out} — ответы остаются текстом"
        if not section.get("ffmpeg"):
            return "[tts]: не указан ffmpeg (нужен для ogg/opus) — ответы остаются текстом"
        missing = [str(x) for x in (cmd[0], section.get("ffmpeg")) if x and not shutil.which(str(x))]
        return "[tts]: программа не найдена: " + ", ".join(missing) if missing else ""

    def _note(self, line: str):
        if not self.log_path:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
        except OSError:  # Intentional: logging is a convenience and must not break replies
            pass

    def _exec(self, args: list, what: str, deadline: float, stdin: bytes | None = None) -> None:
        t0 = self._clock()
        try:
            self._exec_once(args, what, deadline, stdin)
        except VoiceFail as e:
            self._traced(what, self._clock() - t0, str(e))
            raise
        self._traced(what, self._clock() - t0, "")

    def _traced(self, what: str, sec: float, err: str):
        if self.trace:
            try:
                self.trace(what, sec, err)
            except Exception as e:  # Intentional: trace observer must not break synthesis; error is logged to tts.log
                self._note(f"trace: {type(e).__name__}")

    def _exec_once(self, args: list, what: str, deadline: float, stdin: bytes | None = None) -> None:
        left = deadline - self._clock()
        if left <= 0:
            raise VoiceFail(f"{what}: время вышло ({self.timeout} с на ответ)")
        try:
            p = self._run(args, input=stdin, capture_output=True, timeout=left, cwd=str(self.work),
                          env=child_env(extra=CHILD_ENV, bytecode=True),
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise VoiceFail(f"{what}: таймаут")
        except OSError as e:
            raise VoiceFail(f"{what}: не запустилась ({type(e).__name__})")
        if p.returncode != 0:
            tail = _tail(getattr(p, "stderr", b""))
            raise VoiceFail(f"{what}: код {p.returncode}" + (f" — {tail}" if tail else ""))

    def _worker_ready(self, deadline: float) -> bool:
        """Работник Silero жив или поднялся сейчас. После неудачного подъёма COOLDOWN_S не пробуем: иначе каждый
        ответ ждал бы загрузку модели и всё равно звучал запасным голосом."""
        if not self.worker or self._clock() < self.worker_down_until:
            return False
        t0 = self._clock()
        try:
            if self.worker.ensure(max(1.0, min(self.load_timeout, deadline - t0))):
                self._note(f"worker loaded sec={self._clock() - t0:.1f} load_s={self.worker.load_s:.1f}")
            return True
        except VoiceError as e:
            self.worker_down_until = self._clock() + COOLDOWN_S
            self._note(f"worker fail {e}")
            return False

    def _worker_chunk(self, text: str, deadline: float, on_audio=None) -> bytes:
        out = self.work / (uuid.uuid4().hex + ".wav")
        t0 = self._clock()
        try:
            left = deadline - t0
            if left <= 0:
                raise VoiceFail(f"синтез: время вышло ({self.timeout} с на ответ)")
            try:
                job = {"text": text, "out": str(out)}
                if on_audio is None:
                    self.worker.request(job, left)
                else:
                    self.worker.request(dict(job, stream=True), left, on_audio=on_audio)
                    if not out.exists():  # streaming worker; older workers write a complete WAV
                        return b""
            except VoiceError as e:
                raise VoiceFail(f"синтез: {e}")
            if not out.exists() or out.stat().st_size < 100:
                raise VoiceFail("синтез: пустой результат")
            data = out.read_bytes()
        except VoiceFail as e:
            self._traced("синтез", self._clock() - t0, str(e))
            raise
        finally:
            try:
                out.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                self._note(f"не удалён временный файл: {type(e).__name__}")
        self._traced("синтез", self._clock() - t0, "")
        return data

    def stream_wav(self, text, emit):
        """Publish independently playable WAV packets, encoded for the owner channel."""
        if self.engine != "cosyvoice" or not self.worker:
            emit(base64.b64encode(self.speak(text, wav=True)).decode("ascii"))
            return
        if self._clock() < self.paused_until:
            raise VoiceFail("движок временно отключён")
        start = self._clock()
        first = None

        def fragment(audio):
            nonlocal first
            if first is None:
                first = self._clock() - start
            emit(audio)

        clean = clean_for_speech(text)
        self.work.mkdir(parents=True, exist_ok=True)
        ready = self._worker_ready(start + self.load_timeout)
        deadline = self._clock() + self.timeout
        data = None
        if ready:
            try:
                data = self._worker_chunk(clean, deadline, fragment)
                if not data and first is None:
                    raise VoiceFail("пустой поток")
            except VoiceFail as exc:
                self._note(f"stream fail: {exc}")
                if first is not None:
                    raise
        if data is None:
            data = self._synth_chunk(clean, deadline, self.fallback)
        if data:
            fragment(base64.b64encode(data).decode("ascii"))
        self._note(f"stream ok first_s={first:.2f} total_s={self._clock()-start:.2f}")

    def _synth_all(self, chunks: list, deadline: float) -> list:
        """Все куски одного ответа одним движком: работник Silero, а если он недоступен или сбился посреди
        ответа — весь ответ запасным (голоса в одном голосовом не смешиваются)."""
        if self.worker:
            if self._worker_ready(deadline):
                try:
                    return [self._worker_chunk(s, deadline) for s in chunks]
                except VoiceFail as e:
                    self._note(f"worker fail {e} — ответ запасным движком")
            what = "piper" if self.fallback is not self.command else "синтез"
            return [self._synth_chunk(s, deadline, self.fallback, what) for s in chunks]
        return [self._synth_chunk(s, deadline) for s in chunks]

    def _synth_chunk(self, text: str, deadline: float, command: list | None = None, what: str = "синтез") -> bytes:
        base = self.work / uuid.uuid4().hex
        out, txt = base.with_suffix(".wav"), base.with_suffix(".txt")
        try:
            args, stdin = [], text.encode("utf-8")
            for c in command or self.command:
                if "{text_file}" in c:
                    txt.write_text(text, encoding="utf-8")
                    stdin = None
                args.append(c.replace("{out}", str(out)).replace("{text_file}", str(txt)))
            self._exec(args, what, deadline, stdin)
            if not out.exists() or out.stat().st_size < 100:
                raise VoiceFail("синтез: пустой результат")
            return out.read_bytes()
        finally:
            for f in (out, txt):
                try:
                    f.unlink()
                except FileNotFoundError:
                    pass
                except OSError as e:
                    self._note(f"не удалён временный файл: {type(e).__name__}")

    def warm(self) -> bool:
        """Прогрев при старте (в потоке): первый запуск подтягивает модель в кэш системы, а главное — сразу
        показывает, что движок не работает. Итог в журнал."""
        try:
            self.work.mkdir(parents=True, exist_ok=True)
            t0 = self._clock()
            if self.worker:   # Persistent Silero: load model + synthesize one phrase; failure to start fails warmup
                if not self._worker_ready(t0 + self.load_timeout):
                    return False
                if self.engine == "cosyvoice":
                    return True  # 'ready' arrives after model load and speaker profile preparation
                self._worker_chunk("Привет.", self._clock() + self.timeout)
                self._note(f"warm ok sec={self._clock() - t0:.1f} worker load_s={self.worker.load_s:.1f}")
                return True
            self._synth_chunk("Привет.", t0 + self.timeout)
            self._note(f"warm ok sec={self._clock() - t0:.1f}")
            return True
        except (VoiceFail, OSError) as e:
            self._note(f"warm fail {e}")
            return False

    def speak(self, text: str, *, wav: bool = False) -> bytes:
        """Очищенный текст → ogg/opus. Предложения синтезируются по очереди, куски склеиваются в одно голосовое.
        Любой сбой — VoiceFail (текст ответа уйдёт обычным сообщением)."""
        if self._clock() < self.paused_until:
            raise VoiceFail("движок отключён после повторных сбоев, пробуем позже")
        t0 = self._clock()
        clean = clean_for_speech(text)
        base = self.work / uuid.uuid4().hex
        wav_path, ogg = base.with_suffix(".all.wav"), base.with_suffix(".ogg")
        try:
            if not clean:
                raise VoiceFail("после очистки текста не осталось")
            self.work.mkdir(parents=True, exist_ok=True)
            if self.engine == "cosyvoice" and self.worker:
                self._worker_ready(t0 + self.load_timeout)
            deadline = self._clock() + self.timeout if self.engine == "cosyvoice" else t0 + self.timeout
            wavs = self._synth_all(split_sentences(clean), deadline)
            pcm = join_wavs(wavs)
            if wav:
                self.fails = 0
                return pcm
            wav_path.write_bytes(pcm)
            self._exec([self.ffmpeg, "-y", "-loglevel", "error", "-i", str(wav_path), "-c:a", "libopus", "-b:a", "32k",
                        "-ar", "48000", "-ac", "1", str(ogg)], "ffmpeg", deadline)
            if not ogg.exists() or ogg.stat().st_size < 100:
                raise VoiceFail("ffmpeg: пустой результат")
            data = ogg.read_bytes()
            self.fails = 0
            self._note(f"ok chars={len(clean)} bytes={len(data)} sec={self._clock() - t0:.1f}")
            return data
        except (VoiceFail, OSError) as e:
            self.fails += 1
            if self.fails >= COOLDOWN_AFTER:
                self.paused_until = self._clock() + COOLDOWN_S
                self.fails = 0
            self._note(f"fail chars={len(clean)} {e}")
            if isinstance(e, VoiceFail):
                raise
            raise VoiceFail(f"{type(e).__name__}: {e}")
        finally:
            for f in (wav_path, ogg):
                try:
                    f.unlink()
                except FileNotFoundError:
                    pass
                except OSError as e:
                    self._note(f"не удалён временный файл: {type(e).__name__}")

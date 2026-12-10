"""Модуль «Установка озвучки»: `/ttsetup` ставит локальный Piper, русский голос и ffmpeg пошагово.

Каждый шаг с последствиями (скачивание, запись [tts] в config/apogeus.toml, замер с запуском программ) идёт
через ASK: сначала вопрос с кнопкой, делается только после «да». Всё лежит в рабочей папке модуля
(data/modules/ttsetup/engine), сеть — через шлюз, у каждой операции таймаут и запись в ttsetup.log (адреса,
размеры, sha256; текста и секретов нет). Секреты не нужны. Замер — tools/tts_bench.py, вердикт по скорости
считает модуль. Silero (`/ttsetup silero`) — альтернатива: окружение Python с torch, модель и скрипт синтеза
лежат в engine/silero (откат `/ttsetup piper` — снос этой папки и engine = "piper"); каждый шаг тоже через ASK.
pip и скачивание модели (silero_fetch.py из того же окружения, torch.hub) ходят в сеть сами, мимо шлюза — это
сказано в вопросе владельцу; итог и причина сбоя с адресом — ещё и в logs/service.log («ttsetup silero model: …»).
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from apogeus.runtime import procout
from apogeus.media.tts import pick_engine
from apogeus.runtime.childenv import child_env
from apogeus.runtime.proc import run_process

REPO = Path(__file__).resolve().parents[3]
BENCH = REPO / "tools" / "tts_bench.py"

# URLs can be overridden in data/modules/ttsetup/config.json ('sources'). Not verified online:
# if a URL moves, the step fails cleanly with the HTTP status instead of installing garbage.
SOURCES = {
    "piper": "https://github.com/rhasspy/piper/releases/download/2023.11.14-2/piper_windows_amd64.zip",
    "voice": "https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU/irina/medium/ru_RU-irina-medium.onnx",
    "voice_json": "https://huggingface.co/rhasspy/piper-voices/resolve/main/ru/ru_RU/irina/medium/ru_RU-irina-medium.onnx.json",
    "ffmpeg": "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
    "silero_model": "https://models.silero.ai/models/tts/ru/v4_ru.pt",
}
VOICE_NAME = "ru_RU-irina-medium.onnx"
LIMITS_MB = {"piper": 150, "voice": 200, "voice_json": 5, "ffmpeg": 400, "silero_model": 200}
SILERO_SCRIPT = Path(__file__).resolve().parent / "silero_tts.py"
SILERO_FETCH = Path(__file__).resolve().parent / "silero_fetch.py"   # Downloads the model from the Silero venv, bypassing the gateway
SILERO_MODEL = "v4_ru.pt"
SILERO_VOICES = {"baya": "Baya", "aidar": "Aidar"}
# pip accesses the network directly (bypassing gateway), disclosed to the owner; index/packages in config.json ('silero')
SILERO_PIP = {"index": "https://download.pytorch.org/whl/cpu", "extra_index": "https://pypi.org/simple",
              "packages": ["torch", "numpy"]}
SILERO_STEPS = ("venv", "pkgs", "model", "config")
SILERO_ASK_MODEL = ("Скачать модель Silero v4 (около 40 МБ, голоса Baya и Aidar) в рабочую папку озвучки? Качает python "
                    "из окружения Silero, он сам ходит в {host} мимо шлюза, как pip. До 15 минут.")
SILERO_TITLE = {"venv": "окружение Python", "pkgs": "пакеты torch и numpy", "model": "модель Silero v4",
                "config": "[tts] переключён на Silero"}
SILERO_LABEL = {"venv": "Создать окружение", "pkgs": "Поставить пакеты", "model": "Скачать модель",
                "config": "Включить Silero"}
VENV_TIMEOUT_S = 300
PIP_TIMEOUT_S = 1800
CHECK_TIMEOUT_S = 120
SILERO_BUTTONS = [("/ttsetup keep", "Оставить Silero"), ("/ttsetup piper", "Вернуть Piper")]
DOWNLOAD_TIMEOUT_S = 900
BENCH_TIMEOUT_S = 180
TTS_TIMEOUT_S = 60
FAST_ENOUGH_S = 20       # Slower than this for a 600-char reply (TTS limit) feels too sluggish
MAX_REPLY_CHARS = 600
STEP_TITLE = {"piper": "движок Piper", "voice": "русский голос Irina", "ffmpeg": "ffmpeg"}
BENCH_LINE = re.compile(r"^\s*(\d+) симв (?:->|→) (\d+) КБ за ([\d.]+) с", re.M)  # Arrow glyph was used in output prior to v0.8.79
WARM_LINE = re.compile(r"прогрев: (\S+) ([\d.]+) с")
FAIL_LINE = re.compile(r"^фраза \d+/\d+: сбой за ", re.M)
START_ONE = re.compile(r"^фраза (\d+)/\d+: старт, (\d+) симв")
FAIL_ONE = re.compile(r"^фраза (\d+)/\d+: сбой за ([\d.]+) с — (.*)$")
OK_ONE = re.compile(r"^\s*(\d+) симв (?:->|→) \d+ КБ за ([\d.]+) с")
STEP_ONE = re.compile(r"^фраза (\d+)/\d+: (\S+) ([\d.]+) с — ok$")  # Single subprocess timing (piper, ffmpeg)
REASON_MAX = 160
LOG_LINE_MAX = 300


class SetupError(Exception):
    """Шаг не удался; текст — владельцу (без путей и адресов с секретами; секретов здесь нет)."""


def safe_extract(data: bytes, dest: Path) -> int:
    """Распаковка zip в dest; пути вне dest и абсолютные отклоняются. → число файлов."""
    dest = dest.resolve()
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise SetupError("скачался не архив (возможно, адрес переехал)")
    n = 0
    with zf:
        for info in zf.infolist():
            target = (dest / info.filename).resolve()
            if target != dest and dest not in target.parents:
                raise SetupError("в архиве путь за пределами папки, не распаковываю")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(info))
            n += 1
    return n


def find_file(root: Path, name: str) -> Path | None:
    if not root.is_dir():
        return None
    for p in sorted(root.rglob(name)):
        if p.is_file():
            return p
    return None


def toml_str(s: str) -> str:
    return json.dumps(s)      # JSON string with \uXXXX escapes is a valid TOML basic string


def tts_section(piper: Path, model: Path, ffmpeg: Path) -> str:
    cmd = ", ".join(toml_str(x) for x in (piper.as_posix(), "-m", model.as_posix(), "--output_file", "{out}"))
    return ("\n[tts]\n"
            f"command = [{cmd}]\n"
            f"ffmpeg = {toml_str(ffmpeg.as_posix())}\n"
            f"timeout_s = {TTS_TIMEOUT_S}\n"
            f"max_chars = {MAX_REPLY_CHARS}\n")


def set_tts_keys(text: str, values: dict) -> str:
    """Правка строк внутри [tts]: values — {ключ: готовое TOML-значение или None (удалить строку)}. Остальное в
    файле не трогается; ключа нет — строка дописывается в конец секции. Итог проверяется tomllib (ValueError)."""
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip() == "[tts]"), None)
    if start is None:
        raise ValueError("нет секции [tts]")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    body = lines[start + 1:end]
    for key, val in values.items():
        pat = re.compile(rf"^\s*{re.escape(key)}\s*=")
        idx = [i for i, ln in enumerate(body) if pat.match(ln)]
        if val is None:
            body = [ln for i, ln in enumerate(body) if i not in idx]
        elif idx:
            body[idx[0]] = f"{key} = {val}"
        else:
            last = max((i for i, ln in enumerate(body) if ln.strip()), default=-1)
            body.insert(last + 1, f"{key} = {val}")
    new = "\n".join(lines[:start + 1] + body + lines[end:]) + "\n"
    tomllib.loads(new)
    return new


def silero_command(python: Path, script: Path, model: Path) -> str:
    """silero_command для [tts]: то же соглашение, что у Piper ({out}, текст в stdin), голос — {voice}."""
    return "[" + ", ".join(toml_str(x) for x in (python.as_posix(), script.as_posix(), "--model", model.as_posix(),
                                                   "--speaker", "{voice}", "--out", "{out}")) + "]"


def verdict(output: str, timeout_s: int = TTS_TIMEOUT_S, limit_s: float = FAST_ENOUGH_S) -> dict:
    """Разбор вывода tts_bench → {rows, warm, est, ok}. est — оценка секунд на ответ в 600 знаков по худшей
    скорости; ok — укладывается в limit_s и в половину таймаута."""
    rows = [(int(c), int(kb), float(s)) for c, kb, s in BENCH_LINE.findall(output)]
    failed = len(FAIL_LINE.findall(output))
    wm = WARM_LINE.search(output)
    warm = (wm.group(1) == "ok", float(wm.group(2))) if wm else (False, 0.0)
    phrases = phrase_results(output)
    if not rows:
        return {"rows": [], "warm": warm, "est": 0.0, "ok": False, "failed": failed, "phrases": phrases}
    est = max(s / c for c, _, s in rows) * MAX_REPLY_CHARS
    return {"rows": rows, "warm": warm, "est": est, "failed": failed, "phrases": phrases,
            "ok": warm[0] and not failed and est <= min(limit_s, timeout_s / 2)}


def phrase_results(output: str) -> list[dict]:
    """Итог по каждой фразе в порядке вывода: {n, chars, sec, err, steps} (err пустой — озвучилась;
    steps — [(программа, секунды)] удачных запусков piper/ffmpeg этой фразы)."""
    out, cur, steps = [], None, {}
    for ln in output.splitlines():
        if m := START_ONE.match(ln):
            cur = (int(m.group(1)), int(m.group(2)))
        elif m := STEP_ONE.match(ln):
            steps.setdefault(int(m.group(1)), []).append((m.group(2), float(m.group(3))))
        elif m := FAIL_ONE.match(ln):
            n = int(m.group(1))
            chars = cur[1] if cur and cur[0] == n else 0
            out.append({"n": n, "chars": chars, "sec": float(m.group(2)), "err": m.group(3).strip()})
            cur = None
        elif m := OK_ONE.match(ln):
            out.append({"n": cur[0] if cur else len(out) + 1, "chars": int(m.group(1)), "sec": float(m.group(2)),
                        "err": ""})
            cur = None
    for p in out:
        p["steps"] = steps.get(p["n"], [])
    return out


def reason_text(err: str) -> str:
    """Причина сбоя для владельца: без символов-заменителей и не длиннее строки."""
    err = err.replace("�", "?").strip().rstrip(".") or "без объяснения"
    return err if len(err) <= REASON_MAX else err[:REASON_MAX - 1] + "…"


def bench_message(v: dict, timeout_s: int = TTS_TIMEOUT_S, voice: str = "") -> str:
    """Итог замера. voice — голос Silero (baya/aidar): пусто — замерялся Piper."""
    phrases = v.get("phrases") or []
    if not v["rows"] and not phrases:
        return "Замер не получился: движок не выдал ни одной фразы. Подробности в logs/service.log."
    silero = bool(voice)
    lines = [f"Замер Silero, голос {SILERO_VOICES.get(voice, voice)}." if silero else "Замер Piper, русский голос Irina."]
    lines.append(f"Прогрев: {v['warm'][1]:.1f} с" + ("" if v["warm"][0] else " (сбой)") + ".")
    if not phrases:
        phrases = [{"n": i, "chars": c, "sec": s, "err": ""} for i, (c, _, s) in enumerate(v["rows"], 1)]
    for p in phrases:
        size = f" ({p['chars']} симв.)" if p["chars"] else ""
        if p["err"]:
            lines.append(f"Фраза {p['n']}{size}: не озвучилась за {p['sec']:.1f} с, {reason_text(p['err'])}.")
        else:
            parts = ", ".join(f"{name} {sec:.1f} с" for name, sec in p.get("steps") or [])
            lines.append(f"Фраза {p['n']}{size}: {p['sec']:.1f} с" + (f" ({parts})" if parts else "") + ".")
    if not v["rows"]:
        lines.append("Вывод: озвучка не работает, ни одна фраза не получилась. Подробности в logs/service.log.")
        return "\n".join(lines)
    lines.append(f"На самый длинный ответ ({MAX_REPLY_CHARS} знаков) уйдёт около {v['est']:.0f} с.")
    if silero:
        lines.append("Вывод: " + ("Silero сбоит, лучше вернуть Piper." if v.get("failed") or not v["warm"][0] else
                                  "по скорости годится. Оставишь Silero — после перезапуска сервиса ответы пойдут "
                                  "этим голосом, Piper остаётся запасным." if v["ok"] else
                                  "по скорости не годится (ответ голосом будет слишком долгим), лучше вернуть Piper."))
    elif v.get("failed"):
        lines.append("Вывод: озвучка сбоит, полагаться на неё пока нельзя.")
    elif v["ok"]:
        lines.append("Вывод: по скорости годится. Качество — на слух: пришли голосовое, ответ придёт голосом, "
                     "текст будет в подписи. Не понравится голос, предложу Silero отдельным шагом (/ttsetup silero).")
    else:
        lines.append("Вывод: по скорости не годится (ответ голосом будет слишком долгим). "
                     "Можно попробовать Silero отдельным шагом: /ttsetup silero.")
    return "\n".join(lines)


def clean_env() -> dict:
    return child_env()


def setup(api):
    engine = api.data_dir / "engine"
    log_path = api.data_dir / "ttsetup.log"
    home = api.data_dir.parents[2]
    conf_path = home / "config" / "apogeus.toml"

    def journal(line: str):
        try:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        except OSError:
            pass  # Intentional: auxiliary log; step does not depend on it

    def sources() -> dict:
        out = dict(SOURCES)
        try:
            extra = json.loads((api.data_dir / "config.json").read_text(encoding="utf-8")).get("sources", {})
            out.update({k: v for k, v in extra.items() if k in SOURCES and str(v).startswith("https://")})
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            journal(f"config.json не прочитан: {type(e).__name__}")
        return out

    def paths() -> dict:
        return {"piper": find_file(engine / "piper", "piper.exe") or find_file(engine / "piper", "piper"),
                "voice": engine / "voice" / VOICE_NAME,
                "ffmpeg": find_file(engine / "ffmpeg", "ffmpeg.exe") or find_file(engine / "ffmpeg", "ffmpeg")}

    def have(key: str) -> bool:
        p = paths()[key]
        return bool(p and Path(p).is_file() and (key != "voice" or (engine / "voice" / (VOICE_NAME + ".json")).is_file()))

    def tts_in_config() -> bool:
        try:
            return "tts" in tomllib.loads(conf_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return True      # Leave corrupted config untouched

    def fetch(key: str, url: str) -> bytes:
        try:
            status, body = api.http("GET", url, timeout=DOWNLOAD_TIMEOUT_S)
        except Exception as e:  # Blocked/GatewayError/network: step reports error, log keeps exception type
            journal(f"{key}: запрос не прошёл: {type(e).__name__}")
            raise SetupError(f"{STEP_TITLE.get(key, key)}: не скачалось ({type(e).__name__})")
        if status != 200 or len(body) > LIMITS_MB[key] * 1024 * 1024 or len(body) < 100:
            journal(f"{key}: ответ {status}, {len(body)} байт — отклонён")
            raise SetupError(f"{STEP_TITLE.get(key, key)}: сервер ответил {status}, {len(body) // 1024} КБ — не принимаю")
        journal(f"{key}: скачано {len(body)} байт sha256={hashlib.sha256(body).hexdigest()}")
        return body

    def do_get(key: str) -> str:
        src = sources()
        try:
            if key == "voice":
                voice = fetch("voice", src["voice"])
                meta = fetch("voice_json", src["voice_json"])
                try:
                    json.loads(meta.decode("utf-8"))
                except ValueError:
                    raise SetupError("описание голоса не разобралось, голос не ставлю")
                d = engine / "voice"
                d.mkdir(parents=True, exist_ok=True)
                (d / VOICE_NAME).write_bytes(voice)
                (d / (VOICE_NAME + ".json")).write_bytes(meta)
                n = f"{len(voice) // (1024 * 1024)} МБ"
            else:
                data = fetch(key, src[key])
                d = engine / key
                if d.exists():
                    shutil.rmtree(d, ignore_errors=True)
                d.mkdir(parents=True, exist_ok=True)
                safe_extract(data, d)
                if not have(key):
                    raise SetupError(f"{STEP_TITLE[key]}: в архиве нет нужной программы")
                n = f"{len(data) // (1024 * 1024)} МБ"
        except (SetupError, OSError) as e:
            journal(f"{key}: сбой: {e}")
            return str(e) if isinstance(e, SetupError) else f"{STEP_TITLE[key]}: не записалось на диск ({type(e).__name__})"
        journal(f"{key}: поставлено")
        return f"Готово: {STEP_TITLE[key]} ({n}). " + next_hint()

    def next_hint() -> str:
        for k in ("piper", "voice", "ffmpeg"):
            if not have(k):
                return f"Дальше: /ttsetup get {k}."
        if not tts_in_config():
            return "Дальше: /ttsetup config."
        return "Дальше: /ttsetup bench."

    def do_config() -> str:
        p = paths()
        if not all(have(k) for k in ("piper", "voice", "ffmpeg")):
            return "Сначала нужны все три части, смотри /ttsetup."
        if tts_in_config():
            return "В config/apogeus.toml секция [tts] уже есть (или файл не читается), её не трогаю."
        section = tts_section(Path(p["piper"]), p["voice"], Path(p["ffmpeg"]))
        try:
            old = conf_path.read_text(encoding="utf-8") if conf_path.exists() else ""
            new = old + ("" if old.endswith("\n") or not old else "\n") + section
            tomllib.loads(new)            # Validate TOML before writing
            conf_path.parent.mkdir(parents=True, exist_ok=True)
            if old:
                shutil.copyfile(conf_path, conf_path.with_suffix(".toml.bak"))
            tmp = conf_path.with_suffix(".toml.tmp")
            tmp.write_text(new, encoding="utf-8")
            os.replace(tmp, conf_path)
        except (OSError, ValueError) as e:
            journal(f"config: сбой {type(e).__name__}")
            return f"Конфиг не записался ({type(e).__name__}), ничего не менял."
        journal("config: секция [tts] дописана")
        return ("Готово: секция [tts] дописана в config/apogeus.toml (прежний файл — рядом, .bak). "
                "Сервис читает её при старте: чтобы голос заработал, перезапусти его — /restart. Замер: /ttsetup bench.")

    service_path = api.data_dir.parents[1] / "logs" / "service.log"
    bench_slot = api.background("bench")

    def service(line: str, tag: str = "bench"):
        """Строка шага в logs/service.log (там же тайминги голосовых; читает инструмент logs service)."""
        try:
            service_path.parent.mkdir(parents=True, exist_ok=True)
            with service_path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} ttsetup {tag}: {line[:LOG_LINE_MAX]}\n")
        except OSError as e:
            journal(f"service.log не записан: {type(e).__name__}")

    def run_bench(voice: str = "") -> str:
        """Сам замер (фоновый поток): строки tts_bench по мере появления — в service.log. → текст итога.
        voice — голос Silero, если по [tts] звучит он (пусто — Piper)."""
        out_dir = engine / "bench"
        if voice:
            refresh_silero_script()
        cmd = [sys.executable, "-I", str(BENCH), "--home", str(home), "--out", str(out_dir)]
        service(f"старт, таймаут {BENCH_TIMEOUT_S} с")
        try:
            r = run_process(cmd, api.data_dir, env=clean_env(), timeout=BENCH_TIMEOUT_S, on_line=service)
        except OSError as e:
            service(f"сбой: не запустился ({type(e).__name__})")
            journal(f"bench: не запустился {type(e).__name__}")
            return "Не получилось запустить замер."
        out = r.output
        lines = out.splitlines()
        if r.status == "timeout":
            service(f"сбой: таймаут {BENCH_TIMEOUT_S} с, замер оборван")
            journal(f"bench: таймаут {BENCH_TIMEOUT_S} с")
            if voice:
                return f"Замер Silero не уложился в {BENCH_TIMEOUT_S} с: для этого ПК он слишком медленный, лучше вернуть Piper."
            return f"Замер не уложился в {BENCH_TIMEOUT_S} с: Piper для этого ПК слишком медленный. Можно попробовать Silero: /ttsetup silero."
        if r.returncode != 0 and not BENCH_LINE.search(out) and not FAIL_LINE.search(out):  # Per-phrase failures are reported in the per-phrase summary
            last = (lines or ["без вывода"])[-1][:200]
            service(f"сбой: код {r.returncode}: {last}")
            journal(f"bench: код {r.returncode}: {last}")
            return f"Замер не прошёл: {last}"
        v = verdict(out)
        service(f"итог за {r.elapsed:.1f} с: на 600 знаков {v['est']:.1f} с, годится={v['ok']}, "
                f"фраз удачно {len(v['rows'])}, сбоев {v['failed']}")
        journal(f"bench: engine={'silero' if voice else 'piper'} est600={v['est']:.1f}s ok={v['ok']} "
                f"rows={len(v['rows'])} failed={v['failed']}")
        return bench_message(v, voice=voice)

    def bench_thread(voice: str):
        try:
            text = run_bench(voice)
        except Exception as e:  # Thread must not die silently: log reason and notify owner
            service(f"сбой: {type(e).__name__}: {e}")
            text = f"Замер упал ({type(e).__name__}). Подробности в logs/service.log."
        # No image: route through outbox so main loop sends immediately; Silero adds engine-choice buttons
        api.report(text, "", "", SILERO_BUTTONS if voice else None)
        service("итог передан на отправку")

    def do_bench() -> str:
        voice = silero_voice()
        try:
            if not bench_slot.start("run", lambda: bench_thread(voice), thread_name="ttsetup-bench"):
                return "Замер уже идёт, итог придёт отдельным сообщением."
        except RuntimeError as e:
            service(f"сбой: поток не запустился ({e})")
            return "Не получилось запустить замер."
        return f"Замеряю, это до {BENCH_TIMEOUT_S // 60} минут. Итог пришлю отдельным сообщением."

    # ---- Silero: everything under engine/silero (venv, model, script) — rollback is deleting this folder ----
    sdir = engine / "silero"
    venv = sdir / "venv"
    vpy = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    smodel = sdir / "model" / SILERO_MODEL
    sscript = sdir / SILERO_SCRIPT.name
    pkgs_ok = sdir / "packages.ok"
    job_busy = threading.Lock()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    def tts_now() -> dict:
        try:
            t = tomllib.loads(conf_path.read_text(encoding="utf-8")).get("tts")
            return t if isinstance(t, dict) else {}
        except (OSError, ValueError):
            return {}

    def silero_voice() -> str:
        """Голос Silero, если по [tts] звучит он (как решит ядро: pick_engine), иначе пусто."""
        t = tts_now()
        engine_name, _, _ = pick_engine(t)
        return str(t.get("voice", "baya")).lower() if engine_name == "silero" else ""

    def refresh_silero_script() -> bool:
        """Копия silero_tts.py в engine/silero/ — из релиза: старая копия не знает --serve (постоянный процесс),
        и сервис звучал бы запасным Piper. Обновляется только уже поставленная копия (шагом config, после «да»)."""
        try:
            if not sscript.is_file() or sscript.read_bytes() == SILERO_SCRIPT.read_bytes():
                return False
            shutil.copyfile(SILERO_SCRIPT, sscript)
        except OSError as e:
            service(f"скрипт Silero не обновлён: {type(e).__name__}")
            journal(f"silero script: не обновлён {type(e).__name__}")
            return False
        service("скрипт Silero обновлён: постоянный процесс, модель грузится один раз")
        journal("silero script: обновлён (--serve)")
        return True

    def silero_has(step: str) -> bool:
        if step == "venv":
            return vpy.is_file()
        if step == "pkgs":
            return vpy.is_file() and pkgs_ok.is_file()
        if step == "model":
            return smodel.is_file()
        return str(tts_now().get("engine", "")).lower() == "silero"

    def pip_conf() -> dict:
        out = dict(SILERO_PIP)
        try:
            extra = json.loads((api.data_dir / "config.json").read_text(encoding="utf-8")).get("silero", {})
            for k in ("index", "extra_index"):
                if str(extra.get(k, "")).startswith("https://"):
                    out[k] = extra[k]
            if isinstance(extra.get("packages"), list) and all(isinstance(p, str) for p in extra["packages"]):
                out["packages"] = extra["packages"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            journal(f"config.json не прочитан: {type(e).__name__}")
        return out

    def run_prog(step: str, args: list, timeout: int) -> str:
        """Запуск программы шага (таймаут, журнал). → пусто или причина сбоя (последняя строка вывода)."""
        journal(f"silero {step}: запуск {Path(args[0]).name} {' '.join(str(a) for a in args[1:4])}")
        t0 = time.time()
        try:
            p = subprocess.run([str(a) for a in args], cwd=str(sdir), env=clean_env(), stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=timeout, creationflags=flags)
        except subprocess.TimeoutExpired:
            journal(f"silero {step}: таймаут {timeout} с")
            return f"не уложилось в {timeout // 60} мин"
        except OSError as e:
            journal(f"silero {step}: не запустилось {type(e).__name__}")
            return f"не запустилось ({type(e).__name__})"
        tail = procout.tail(p.stderr or b"", 200) or procout.tail(p.stdout or b"", 200)
        journal(f"silero {step}: код {p.returncode} за {time.time() - t0:.0f} с" + (f": {tail}" if tail else ""))
        return "" if p.returncode == 0 else reason_text(f"код {p.returncode}" + (f" — {tail}" if tail else ""))

    def silero_do(step: str) -> str:
        """Шаг Silero (фоновый поток). → текст итога; пусто — сделано."""
        sdir.mkdir(parents=True, exist_ok=True)
        if step == "venv":
            if venv.exists():
                shutil.rmtree(venv, ignore_errors=True)
            return run_prog("venv", [sys.executable, "-m", "venv", venv], VENV_TIMEOUT_S) or \
                ("" if vpy.is_file() else "окружение создалось без python")
        if step == "pkgs":
            pc = pip_conf()
            pkgs_ok.unlink(missing_ok=True)
            err = run_prog("pkgs", [vpy, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
                                    "--index-url", pc["index"], "--extra-index-url", pc["extra_index"],
                                    *pc["packages"]], PIP_TIMEOUT_S)
            err = err or run_prog("check", [vpy, "-c", "import torch, numpy"], CHECK_TIMEOUT_S)
            if not err:
                pkgs_ok.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
            return err
        if step == "model":
            return silero_model()
        # config: copy script to workdir and set engine/voice/silero_command in [tts]; leave Piper command intact
        shutil.copyfile(SILERO_SCRIPT, sscript)
        voice = str(tts_now().get("voice", "baya"))
        return edit_tts({"engine": toml_str("silero"), "voice": toml_str(voice if voice in SILERO_VOICES else "baya"),
                         "silero_command": silero_command(vpy, sscript, smodel)})

    def model_problem(f: Path) -> str:
        """Проверка скачанного файла модели. → пусто или причина (журнал — с sha256)."""
        size = f.stat().st_size if f.is_file() else 0
        if size < 100 or size > LIMITS_MB["silero_model"] * 1024 * 1024:
            journal(f"silero model: {size} байт — отклонено")
            return f"скачалось {size // 1024} КБ, это не модель, не принимаю"
        with f.open("rb") as fh:
            head = fh.read(2)
            if head != b"PK":                        # torch.package models are zip archives
                journal("silero model: не zip, отклонено")
                return "скачался не файл модели (возможно, адрес переехал)"
            fh.seek(0)
            digest = hashlib.sha256()
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        journal(f"silero_model: скачано {size} байт sha256={digest.hexdigest()}")
        return ""

    def silero_model() -> str:
        """Модель качает python из venv Silero (silero_fetch.py, torch.hub) — шлюз бота не участвует, как у pip.
        Файл сначала .part, в model/ — только после проверки. Итог и причина сбоя с адресом — в service.log."""
        url = sources()["silero_model"]
        tag = "silero model"
        tmp = smodel.with_name(SILERO_MODEL + ".part")
        fetcher = sdir / SILERO_FETCH.name
        service(f"старт: {url}, мимо шлюза (python окружения Silero), таймаут {DOWNLOAD_TIMEOUT_S} с", tag)
        t0 = time.time()
        try:
            smodel.parent.mkdir(parents=True, exist_ok=True)
            tmp.unlink(missing_ok=True)
            shutil.copyfile(SILERO_FETCH, fetcher)
            err = run_prog("model", [vpy, "-I", fetcher, url, tmp], DOWNLOAD_TIMEOUT_S) or model_problem(tmp)
            if not err:
                size = tmp.stat().st_size
                os.replace(tmp, smodel)
        except OSError as e:
            err = f"не записалось на диск ({type(e).__name__})"
            journal(f"silero model: {err}: {e}")
        if err:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass  # Intentional: incomplete .part file will be overwritten on retry
            service(f"сбой за {time.time() - t0:.0f} с: {err}; адрес {url}", tag)
            return err
        service(f"скачано {size // (1024 * 1024)} МБ за {time.time() - t0:.0f} с", tag)
        return ""

    def edit_tts(values: dict) -> str:
        """Правка строк [tts] с копией .bak. → пусто или причина."""
        try:
            old = conf_path.read_text(encoding="utf-8")
            new = set_tts_keys(old, values)
            shutil.copyfile(conf_path, conf_path.with_suffix(".toml.bak"))
            tmp = conf_path.with_suffix(".toml.tmp")
            tmp.write_text(new, encoding="utf-8")
            os.replace(tmp, conf_path)
        except (OSError, ValueError) as e:
            journal(f"config: сбой {type(e).__name__}")
            return f"конфиг не записался ({type(e).__name__}), ничего не менял"
        journal("config: [tts] " + ", ".join(f"{k}={'-' if v is None else v[:40]}" for k, v in values.items()
                                             if k != "silero_command") + (" +silero_command" if values.get("silero_command") else ""))
        return ""

    def silero_next() -> str:
        return next((s for s in SILERO_STEPS if not silero_has(s)), "bench")

    def silero_job(step: str):
        try:
            err = silero_do(step)
        except Exception as e:  # Worker thread must not die silently
            journal(f"silero {step}: упало {type(e).__name__}: {e}")
            err = f"упало ({type(e).__name__})"
        finally:
            job_busy.release()
        if err:
            where = "logs/service.log" if step == "model" else "ttsetup.log"
            text, buttons = f"Не вышло: {SILERO_TITLE[step]}, {err}. Подробности в {where}.", \
                [(f"/ttsetup silero {step}", "Повторить")]
        else:
            nxt = silero_next()
            journal(f"silero {step}: готово")
            text = f"Готово: {SILERO_TITLE[step]}." + (
                " Дальше: замер на трёх фразах." if nxt == "bench" else f" Дальше: {SILERO_TITLE[nxt]}.")
            buttons = [("/ttsetup bench", "Замерить")] if nxt == "bench" else \
                [(f"/ttsetup silero {nxt}", SILERO_LABEL[nxt])]
        api.report(text, "", "", buttons)

    def silero_start(step: str) -> str:
        if not job_busy.acquire(blocking=False):
            return "Предыдущий шаг Silero ещё идёт, итог придёт отдельным сообщением."
        try:
            threading.Thread(target=silero_job, args=(step,), daemon=True, name=f"ttsetup-silero-{step}").start()
        except RuntimeError:
            job_busy.release()
            return "Не получилось запустить шаг."
        return {"venv": "Создаю окружение", "pkgs": "Ставлю пакеты", "model": "Скачиваю модель",
                "config": "Переключаю"}[step] + ", итог пришлю отдельным сообщением."

    SILERO_ASK = {
        "venv": ("создать окружение Python для Silero в рабочей папке озвучки",
                 "Создать окружение Python для Silero в рабочей папке озвучки? Удаляется сносом одной папки, "
                 "сеть не нужна, до 5 минут.", "Создать"),
        "pkgs": ("поставить torch и numpy в окружение Silero (pip, сеть мимо шлюза)",
                 "Поставить в окружение Silero пакеты torch (CPU) и numpy, около 250 МБ? Ставит pip, он сам ходит "
                 "в download.pytorch.org и pypi.org мимо шлюза. До 30 минут.", "Поставить"),
        "model": ("скачать модель Silero v4 (~40 МБ) в рабочую папку озвучки (python окружения, сеть мимо шлюза)",
                  SILERO_ASK_MODEL, "Скачать"),
        "config": ("переключить [tts] на Silero (engine, voice, silero_command; Piper — запасной)",
                   "Переключить озвучку на Silero, голос Baya? В [tts] появятся строки engine, voice и silero_command, "
                   "Piper останется запасным, прежний файл сохраню рядом (.bak).", "Включить"),
    }

    def silero_cmd(a: list):
        if not tts_in_config() or not tts_now().get("ffmpeg"):
            return api.buttons("Сначала нужен Piper: от него ffmpeg и запасной голос.", [("/ttsetup", "К установке Piper")])
        if len(a) == 1:
            lines = ["Silero, локально (окружение в одной папке, откат — сносом её):"]
            lines += [f"{'✓' if silero_has(s) else '·'} {SILERO_TITLE[s]}" for s in SILERO_STEPS]
            nxt = silero_next()
            if nxt == "bench":
                return api.buttons("\n".join(lines + ["Всё стоит. Дальше: замер."]), [("/ttsetup bench", "Замерить")])
            return api.buttons("\n".join(lines + [f"Дальше: {SILERO_TITLE[nxt]}."]),
                               [(f"/ttsetup silero {nxt}", SILERO_LABEL[nxt])])
        step = a[1]
        if step not in SILERO_ASK:
            return "Шаги Silero: venv, pkgs, model, config."
        before = next((s for s in SILERO_STEPS[:SILERO_STEPS.index(step)] if not silero_has(s)), None)
        if before:
            return api.buttons(f"Сначала {SILERO_TITLE[before]}.", [(f"/ttsetup silero {before}", SILERO_LABEL[before])])
        desc, question, yes = SILERO_ASK[step]
        if step == "model":                      # URL may be overridden in config.json — show the actual target host
            question = question.format(host=urlsplit(sources()["silero_model"]).hostname or "сеть")
        return ask(f"silero_{step}", desc, lambda: silero_start(step), question, yes, terse=True)

    def do_rollback() -> str:
        try:
            if sdir.exists():
                shutil.rmtree(sdir)
        except OSError as e:
            journal(f"rollback: папка не удалилась {type(e).__name__}")
            return f"Окружение Silero удалилось не целиком ({type(e).__name__}), конфиг не менял. Повтори после перезапуска сервиса."
        err = edit_tts({"engine": toml_str("piper"), "silero_command": None, "voice": None}) if tts_in_config() else ""
        journal("rollback: окружение Silero удалено" + (f", {err}" if err else ", engine=piper"))
        if err:
            return f"Окружение Silero удалено, но {err}."
        return "Вернул Piper: окружение Silero удалено, в [tts] engine = \"piper\". Перезапусти сервис, чтобы голос сменился: /restart."

    def do_voice(v: str) -> str:
        err = edit_tts({"voice": toml_str(v)})
        return f"Не вышло: {err}." if err else f"Голос Silero — {SILERO_VOICES[v]}. Перезапусти сервис, чтобы он зазвучал: /restart."

    def ask(name: str, desc: str, run, question: str, yes: str, terse: bool = False):
        o = api.submit(name, 2, desc, run, terse=terse)
        return api.confirm(question, o, yes)

    cfg_path = api.data_dir / "config.json"

    def load_cfg_raw() -> dict:
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_cfg_raw(data: dict):
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(cfg_path)

    def editable_cfg() -> dict:
        raw = load_cfg_raw()
        fast = raw.get("fast_enough_s", FAST_ENOUGH_S)
        max_chars = raw.get("max_reply_chars", MAX_REPLY_CHARS)
        fast = int(fast) if isinstance(fast, (int, float)) and not isinstance(fast, bool) and 5 <= fast <= 120 else FAST_ENOUGH_S
        max_chars = int(max_chars) if isinstance(max_chars, int) and not isinstance(max_chars, bool) and 100 <= max_chars <= 3000 else MAX_REPLY_CHARS
        eng = "silero" if silero_voice() else ("piper" if tts_in_config() else "none")
        return {
            "active_engine": eng,
            "silero_voice": silero_voice() or "",
            "configured": tts_in_config(),
            "fast_enough_s": fast,
            "max_reply_chars": max_chars,
            "sources": sources(),
        }

    if hasattr(api, "provide"):
        api.provide("config:ttsetup", editable_cfg)

    @api.command("ttsetup", "озвучка: /ttsetup — состояние, get piper|voice|ffmpeg, config, bench, silero, voice, piper, settings")
    def ttsetup(args):
        a = (args or "").split()
        if a and a[0] in ("settings", "настройки"):
            c = editable_cfg()
            return "\n".join([
                "Настройки озвучки:",
                f"• Активный движок: {c['active_engine']}" + (f" (голос: {c['silero_voice']})" if c["silero_voice"] else ""),
                f"• Секция [tts] в конфиге: {'да' if c['configured'] else 'нет'}",
                f"• Порог скорости замера (fast_enough_s): {c['fast_enough_s']} с",
                f"• Предел длины ответа (max_reply_chars): {c['max_reply_chars']} симв.",
                "Изменить: /ttsetup set fast_enough_s 25 · /ttsetup set max_reply_chars 800",
            ])
        if a and a[0] == "set" and len(a) >= 3:
            k, v = a[1].lower(), a[2]
            if k not in ("fast_enough_s", "max_reply_chars"):
                return "Доступные ключи: fast_enough_s (5..120), max_reply_chars (100..3000)."
            try:
                num = int(v)
            except ValueError:
                return f"Для {k} нужно целое число."
            lo, hi = (5, 120) if k == "fast_enough_s" else (100, 3000)
            if not lo <= num <= hi:
                return f"Для {k} нужно число от {lo} до {hi}."
            raw = load_cfg_raw()
            raw[k] = num
            save_cfg_raw(raw)
            return f"Сохранил {k} = {num}."
        if not a:
            lines = ["Озвучка ответов, локально:"]
            for k in ("piper", "voice", "ffmpeg"):
                lines.append(f"{'✓' if have(k) else '·'} {STEP_TITLE[k]}")
            lines.append(f"{'✓' if tts_in_config() else '·'} секция [tts] в конфиге")
            nxt = next_hint()
            lines.append(nxt if not (tts_in_config() and all(have(k) for k in STEP_TITLE)) else "Всё стоит. Замер: /ttsetup bench.")
            cmd = nxt.removeprefix("Дальше: ").rstrip(".") if nxt.startswith("Дальше") else "/ttsetup bench"
            label = {"get": "Скачать", "config": "Прописать [tts]", "bench": "Замерить"}.get(cmd.split()[1], "Дальше")
            return api.buttons("\n".join(lines), [(cmd, label)])
        if a[0] == "silero":
            return silero_cmd(a)
        if a[0] == "keep":
            v = silero_voice()
            if not v:
                return "Сейчас звучит Piper, Silero не включён. Установка: /ttsetup silero."
            other = next(x for x in SILERO_VOICES if x != v)
            return api.buttons(f"Оставил Silero, голос {SILERO_VOICES[v]}. После перезапуска сервиса "
                               "ответы пойдут этим голосом, Piper остаётся запасным.",
                               [("/restart", "Перезапустить сервис"),
                                (f"/ttsetup voice {other}", f"Голос {SILERO_VOICES[other]}")])
        if a[0] == "piper":
            if not sdir.exists() and not silero_has("config"):
                return "Silero не стоит, звучит Piper."
            return ask("rollback", "удалить окружение Silero и вернуть Piper в [tts]", do_rollback,
                       "Вернуть Piper? Удалю окружение Silero с моделью (одна папка), в [tts] поставлю engine = \"piper\", "
                       "прежний конфиг сохраню рядом (.bak).", "Вернуть")
        if a[0] == "voice" and len(a) == 2 and a[1].lower() in SILERO_VOICES:
            v = a[1].lower()
            if not silero_has("config"):
                return "Голос выбирается у Silero, а он не включён. Установка: /ttsetup silero."
            return ask(f"voice_{v}", f"сменить голос Silero на {SILERO_VOICES[v]} (строка voice в [tts])",
                       lambda: do_voice(v), f"Сменить голос Silero на {SILERO_VOICES[v]}? Поменяю строку voice в [tts].",
                       "Сменить")
        if a[0] == "get" and len(a) == 2 and a[1] in STEP_TITLE:
            k = a[1]
            if have(k):
                return f"{STEP_TITLE[k].capitalize()} уже стоит. " + next_hint()
            mb = {"piper": 25, "voice": 60, "ffmpeg": 130}[k]
            return ask(f"get_{k}", f"скачать {STEP_TITLE[k]} (~{mb} МБ) в рабочую папку озвучки", lambda: do_get(k),
                       f"Скачать {STEP_TITLE[k]} (около {mb} МБ) в рабочую папку озвучки? Только эта папка, секреты не нужны.",
                       "Скачать")
        if a[0] == "config":
            return ask("config", "дописать секцию [tts] в config/apogeus.toml", do_config,
                       "Дописать секцию [tts] в config/apogeus.toml? Прежний файл сохраню рядом (.bak), потом перезапуск сервиса — /restart.",
                       "Прописать")
        if a[0] == "bench":
            if not tts_in_config():
                return "Секции [tts] ещё нет, сначала /ttsetup."
            eng = "Silero" if silero_voice() else "Piper"
            return ask("bench", f"замерить скорость озвучки (запуск {eng} и ffmpeg на трёх фразах)", do_bench,
                       f"Замерить озвучку? Запущу {eng} и ffmpeg на трёх коротких фразах, до 3 минут, без сети.", "Замерить",
                       terse=True)
        return ("Команды: /ttsetup, /ttsetup get piper|voice|ffmpeg, /ttsetup config, /ttsetup bench, "
                "/ttsetup silero, /ttsetup voice baya|aidar, /ttsetup piper (вернуть Piper).")

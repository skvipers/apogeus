"""Глаза агента-разработчика и проверка эффекта доработки после выкатки.

Снимок prod (`snapshot`) — в ./.prod/ рабочей копии перед запуском агента: конфиг (секреты скрыты), хвосты
журналов, deploy.json, внешние текстовые файлы, на которые ссылается конфиг. Агенту закрыто чтение дома
экземпляра, поэтому без снимка он чинит поведение prod вслепую (было: №79 — работник распознавания написан
под модель, которой нет в каталоге, и под декодер, несовместимый с установленным PyAV; тесты на заглушках
прошли, эффекта ноль). Каталог secrets/ не читается никогда.

Проверка эффекта: агент пишет строку «ПРОВЕРКА: logs/<файл>.log | <текст>»; после выкатки система ищет текст
в строках журнала, дописанных после выкатки, и говорит владельцу, сработало ли (`effect_seen`).
"""
from __future__ import annotations

import json
import re
import shutil
import tomllib
from pathlib import Path

SNAPSHOT_DIR = ".prod"
PROBES_FILE = "probes.json"   # {name: path} — commands the agent is allowed to run (tools/probe.py)
PROBES_LOG = "probes.log"     # Agent probe run log; _verify counts lines before removing the snapshot
LOG_TAIL_LINES = 80
LOG_TAIL_BYTES = 256 * 1024
EXT_MAX_BYTES = 64 * 1024
TEXT_EXT = {".py", ".toml", ".md", ".txt", ".json", ".ps1", ".bat", ".cmd", ".cfg", ".ini", ".yaml", ".yml"}
CHECK_WAIT_H = 24

# Config line values like token = "...", api_key = ...
SECRET_KEY_RE = re.compile(r"(?im)^(\s*[\w.-]*(?:token|secret|password|passwd|api[_-]?key|bearer|auth)[\w.-]*\s*=\s*).+$")
# Secret values in log text: bot token, sk-... keys, Bearer tokens, ?token=... in URLs
SECRET_VAL_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b|\bsk-[A-Za-z0-9_-]{16,}|(?i:bearer)\s+\S+"
                           r"|(?i:(?:token|key|secret|password)=)[^\s&\"']+")
CHECK_RE = re.compile(r"^ПРОВЕРКА:\s*(\S+)\s*\|\s*(.+?)\s*$", re.MULTILINE)
CHECK_FILE_RE = re.compile(r"^logs/[\w.-]+\.(?:log|jsonl)$")
HIDDEN = "<скрыто>"


def redact(text: str) -> str:
    text = SECRET_KEY_RE.sub(lambda m: m.group(1) + f'"{HIDDEN}"', text)
    return SECRET_VAL_RE.sub(HIDDEN, text)


def _tail(path: Path, lines: int = LOG_TAIL_LINES) -> str:
    with path.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - LOG_TAIL_BYTES))
        raw = f.read()
    rows = raw.decode("utf-8", "replace").splitlines()
    if size > LOG_TAIL_BYTES:
        rows = rows[1:]  # First line was sliced mid-line
    return "\n".join(rows[-lines:]) + "\n"


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def _forbidden(path: Path, home: Path) -> bool:
    """secrets/ дома, .env и всё, что похоже на ключи, — не копируем ни под каким видом."""
    try:
        rp = path.resolve()
    except OSError:
        return True
    if rp.is_relative_to((home / "secrets").resolve()):
        return True
    name = rp.name.lower()
    return name.startswith(".env") or any(w in name for w in ("secret", "token", "key", "password", "wallet"))


def external_files(config_text: str, home: Path) -> list[Path]:
    """Абсолютные пути к текстовым файлам, упомянутые в конфиге (команды [voice], [tts] и т. п.)."""
    try:
        data = tomllib.loads(config_text)
    except tomllib.TOMLDecodeError:
        return []
    out = []
    for s in _strings(data):
        if not (len(s) > 3 and (s[1:3] in (":/", ":\\") or s.startswith("/"))):
            continue
        p = Path(s)
        try:
            ok = p.suffix.lower() in TEXT_EXT and p.is_file() and p.stat().st_size <= EXT_MAX_BYTES
        except OSError:
            ok = False
        if ok and not _forbidden(p, home) and p not in out:
            out.append(p)
    return out


def probes_from_config(config_text: str) -> dict:
    """[dev.probes] имя = "путь или имя программы" → {имя: абсолютный путь или ""}. Список задаёт владелец:
    это программы, которые агенту можно запускать для диагностики (tools/probe.py)."""
    try:
        raw = tomllib.loads(config_text).get("dev", {}).get("probes", {})
    except tomllib.TOMLDecodeError:
        return {}
    out = {}
    for name, target in raw.items() if isinstance(raw, dict) else []:
        if not (isinstance(name, str) and re.fullmatch(r"[\w.-]{1,40}", name) and isinstance(target, str)):
            continue
        p = Path(target)
        found = str(p) if p.is_absolute() and p.is_file() else (shutil.which(target) or "")
        out[name] = found
    return out


def _flat(p: Path) -> str:
    return re.sub(r"[:\\/]+", "_", str(p)).strip("_")


def snapshot(home: Path, data_dir: Path, dst: Path) -> list[str]:
    """Снимок prod в dst. Возвращает строки README (что вошло и что не удалось) — они же уходят в журнал."""
    home = Path(home)
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)
    notes, failed = [], []

    def put(rel: str, text: str):
        f = dst / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        notes.append(rel)

    cfg_text = ""
    cfg = home / "config" / "apogeus.toml"
    try:
        cfg_text = cfg.read_text(encoding="utf-8")
        put("config/apogeus.toml", redact(cfg_text))
    except OSError as e:
        failed.append(f"config/apogeus.toml: {type(e).__name__}")
    try:
        put("deploy.json", (home / "deploy.json").read_text(encoding="utf-8"))
    except OSError as e:
        failed.append(f"deploy.json: {type(e).__name__}")
    logs = Path(data_dir) / "logs"
    for f in sorted(logs.glob("*.log")) if logs.is_dir() else []:
        try:
            put(f"logs/{f.name}", redact(_tail(f)))
        except OSError as e:
            failed.append(f"logs/{f.name}: {type(e).__name__}")
    listed = set()
    index = []
    for p in external_files(cfg_text, home):
        rel = f"external/{_flat(p)}"
        try:
            put(rel, redact(p.read_text(encoding="utf-8")))
            index.append(f"- {rel} ← {p.as_posix()}")
        except (OSError, UnicodeDecodeError) as e:
            failed.append(f"{p.as_posix()}: {type(e).__name__}")
        parent = p.parent
        if parent not in listed and not _forbidden(parent, home):
            listed.add(parent)
            try:
                names = sorted(x.name + ("/" if x.is_dir() else "") for x in parent.iterdir())[:60]
                index.append(f"  содержимое {parent.as_posix()}: {', '.join(names)}")
            except OSError as e:
                failed.append(f"{parent.as_posix()}: {type(e).__name__}")
    probes = probes_from_config(cfg_text)
    (dst / PROBES_FILE).write_text(json.dumps(probes, ensure_ascii=False, indent=1), encoding="utf-8")
    readme = ["# Снимок prod (только чтение)",
              "Сделан системой перед запуском разработки. В git не попадает, правки здесь ни на что не влияют.",
              f"Журналы — последние {LOG_TAIL_LINES} строк. Секреты в конфиге и журналах заменены на {HIDDEN}.",
              "", "Вошло:", *[f"- {n}" for n in notes]]
    if index:
        readme += ["", "Внешние файлы из конфига:", *index]
    ready = [n for n, path in probes.items() if path]
    readme += ["", "Пробные запуски (python tools/probe.py <имя> <аргументы>): "
               + (", ".join(ready) if ready else "нет — владелец не разрешил ни одной программы ([dev.probes])")]
    missing = [n for n, path in probes.items() if not path]
    if missing:
        readme.append("Разрешены, но не найдены на машине: " + ", ".join(missing))
    if failed:
        readme += ["", "Не удалось прочитать:", *[f"- {x}" for x in failed]]
    (dst / "README.md").write_text("\n".join(readme) + "\n", encoding="utf-8")
    return [f"снимок prod: {len(notes)} файлов"] + [f"не прочитан {x}" for x in failed]


def parse_check(result: str) -> dict | None:
    """«ПРОВЕРКА: logs/voice.log | worker ok» → {"file", "pattern"}; иное — None (путь только в data/logs)."""
    m = None
    for m in CHECK_RE.finditer(result or ""):
        pass  # Use the last match: the agent may have revised the marker during development
    if not m:
        return None
    file, pattern = m.group(1).replace("\\", "/"), m.group(2).strip().strip("«»\"'`")
    if not CHECK_FILE_RE.match(file) or not (2 <= len(pattern) <= 200):
        return None
    return {"file": file, "pattern": pattern}


def check_in_patch(diff_text: str, pattern: str) -> bool:
    """Признак должен быть дословно в добавленных строках патча: иначе это строка, которую код писал и раньше
    (она появится и без доработки), или выдуманная. Было: №90 выбрал «cosyvoice hw: итог» — пишется и при провале."""
    p = pattern.lower()
    return any(line.startswith("+") and not line.startswith("+++") and p in line.lower()
               for line in diff_text.splitlines())


def log_size(data_dir: Path, file: str) -> int:
    try:
        return (Path(data_dir) / file).stat().st_size
    except OSError:
        return 0


def effect_seen(data_dir: Path, check: dict) -> bool:
    """Текст признака в строках, дописанных после выкатки (с отметки offset). Журнал пересоздан — весь файл."""
    path = Path(data_dir) / check["file"]
    try:
        size = path.stat().st_size
        start = int(check.get("offset") or 0)
        if size < start:
            start = 0
        with path.open("rb") as f:
            f.seek(start)
            fresh = f.read().decode("utf-8", "replace")
    except OSError:
        return False
    return check["pattern"].lower() in fresh.lower()

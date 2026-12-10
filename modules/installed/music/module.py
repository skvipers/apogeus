"""Модуль «Музыка»: плейлисты владельца и их запуск на компьютере — только после «да».

Настройки — data/modules/music/config.json:
  {"default": "Спокойная", "player": "C:\\...\\player.exe",
   "playlists": {"Спокойная": "https://...", "Бодрая": "D:\\Музыка\\bodro.m3u"}}
Значение плейлиста — ссылка http(s) (откроется в браузере/приложении сервиса) или путь к файлу
(откроется плеером `player`, а без него — программой по умолчанию). Токены в ссылках не логируются.
"""
from __future__ import annotations

from heapq import nsmallest
from itertools import chain, islice
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

_SECRET_WORDS = ("token", "secret", "password", "passwd", "credential", "auth", "cookie", "key", "private", "apogeus")
_SECRET_PREFIXES = ("anthropic", "openai", "claude_code", "aws_", "azure_", "gcp_", "google_application",
                    "github_", "gh_", "telegram", "tmdb")

MAX_OFFERS = 3
START_WAIT_S = 3          # Seconds to wait to see if the launched player exits immediately
MAX_NAME = 40
# File types where 'open with default handler' means execute; never valid as a playlist
RUNNABLE = {".exe", ".bat", ".cmd", ".com", ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".msi",
            ".lnk", ".scr", ".reg", ".hta", ".cpl", ".jar", ".sh"}
MUSIC_WORDS = re.compile(r"музык|плейлист|включи\w*\s+(?:что|песн|трек|мелод)|поставь\w*\s+(?:что|песн|трек|мелод)|"
                         r"послуша|песн[юяи]\b|фон(?:ом)?\s+музык", re.I)


class MusicError(Exception):
    pass


def is_url(s: str) -> bool:
    return s.lower().startswith(("http://", "https://"))


def check_target(target: str, *, en: bool = False) -> str:
    """Проверка значения плейлиста; возвращает его же или бросает MusicError. Никаких схем, кроме http(s)."""
    target = target.strip()
    if not target:
        raise MusicError("empty link or path" if en else "пустая ссылка или путь")
    if is_url(target):
        u = urlparse(target)
        if not u.netloc or "@" in u.netloc:
            raise MusicError(
                "link must be like https://site/playlist without username or password"
                if en else "ссылка должна быть вида https://сайт/плейлист без логина и пароля"
            )
        return target
    if re.match(r"^[a-z][a-z0-9+.-]+:", target, re.I):  # (Single-letter drive 'C:' is not a URI scheme) reject file:, javascript:, ms-settings:, etc.
        raise MusicError(
            "only http(s) links and file paths are supported"
            if en else "поддерживаются только ссылки http(s) и пути к файлам"
        )
    return target


def clean_env() -> dict:
    """Окружение дочернего процесса — без секретов."""
    return {
        k: v for k, v in os.environ.items()
        if not (any(w in k.lower() for w in _SECRET_WORDS) or k.lower().startswith(_SECRET_PREFIXES))
    }


def start_process(cmd: list[str], cwd: Path, wait: float = START_WAIT_S, *, en: bool = False) -> None:
    """Запускает программу отдельно от нас; если она завершилась с ошибкой за `wait` с — MusicError."""
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        p = subprocess.Popen(cmd, cwd=str(cwd), env=clean_env(), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    except OSError as e:
        err = e.strerror or type(e).__name__
        raise MusicError(f"could not start player ({err})" if en else f"не удалось запустить плеер ({err})") from None
    try:
        rc = p.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        return  # Still running — launch succeeded
    if rc != 0:
        raise MusicError(
            f"player exited immediately with error (code {rc})"
            if en else f"плеер сразу закрылся с ошибкой (код {rc})"
        )


def open_default(path: str, *, en: bool = False) -> None:
    if os.name == "nt":
        os.startfile(path)  # noqa: S606 — path is verified to exist and be non-executable
    else:
        start_process(["xdg-open" if sys.platform != "darwin" else "open", path], Path(path).parent, en=en)


def launch(target: str, player: str, workdir: Path, *, en: bool = False) -> None:
    """Запускает плейлист/плеер. Бросает MusicError с понятным текстом."""
    target = check_target(target, en=en)
    if is_url(target):
        if not webbrowser.open(target):
            raise MusicError("could not open link in browser" if en else "не получилось открыть ссылку в браузере")
        return
    p = Path(target)
    if not p.is_file():
        raise MusicError("playlist file not found" if en else "файл плейлиста не найден")
    if player:
        pl = Path(player)
        if not pl.is_file():
            raise MusicError("configured player not found" if en else "плеер из настроек не найден")
        start_process([str(pl), str(p)], workdir, en=en)
        return
    if p.suffix.lower() in RUNNABLE:
        # Launching an executable is only allowed if it is explicitly configured as the player
        raise MusicError(
            "this is a program, not a playlist — set it as the player in settings"
            if en else "это не плейлист, а программа — укажите её как плеер в настройках"
        )
    open_default(str(p), en=en)


def setup(api):
    cfg_path = api.data_dir / "config.json"
    log_path = api.data_dir / "music.log"

    def is_en() -> bool:
        return getattr(api, "ui_language", "ru") == "en"

    def load() -> dict:
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        cfg.setdefault("folders", [])
        cfg.setdefault("spotify_client_id", "")
        pl = cfg.get("playlists")
        cfg["playlists"] = {str(k): str(v) for k, v in pl.items()} if isinstance(pl, dict) else {}
        cfg["player"] = str(cfg.get("player") or "").strip()
        cfg["default"] = str(cfg.get("default") or "")
        return cfg

    api.provide("config:music", load)

    def tracks():
        folders = load()["folders"]
        if not isinstance(folders, list):
            return
        for raw in folders:
            if not isinstance(raw, str) or not Path(raw).is_absolute():
                continue
            root = Path(raw).resolve()
            for parent, dirs, names in os.walk(root):
                dirs[:] = sorted(d for d in dirs if not Path(parent, d).is_symlink()
                                 and Path(parent, d).resolve() == Path(parent, d))
                for name in sorted(names):
                    path = Path(parent, name)
                    if path.suffix.lower() not in {".mp3", ".ogg", ".wav", ".flac"}:
                        continue
                    try:
                        resolved = path.resolve(strict=True)
                        if not resolved.is_relative_to(root) or not path.is_file() or path.stat().st_size > 64 * 1024**2:
                            continue
                    except OSError:
                        continue
                    track_id = hashlib.sha256(os.fsencode(str(resolved))).hexdigest()
                    yield track_id, resolved

    def track_path(track_id):
        return next((path for key, path in tracks() if key == track_id), None)

    api.expose("music.track", track_path)

    remote_sources = {}

    def set_source(machine, items):
        if items:
            remote_sources[machine] = items
        else:
            remote_sources.pop(machine, None)

    api.expose("music.sources", set_source)

    def matching_tracks(query, limit):
        words = set(re.findall(r"[^\W_]+", query.casefold()))
        local = ({"id": key, "title": path.stem, "album": path.parent.name}
                 for key, path in tracks())
        catalog = chain(local, *remote_sources.copy().values())
        wanted = query.strip().casefold()
        if not wanted:
            return list(islice(catalog, limit))
        matches = (item for item in catalog if words and words.issubset(
            re.findall(r"[^\W_]+", (item["title"] + " " + item["album"]).casefold())))
        return nsmallest(limit, matches, key=lambda item: item["title"].casefold() != wanted)

    @api.tool("music_search", "Поиск доступных треков по словам названия и альбома. Без запроса — примеры из каталога.")
    def music_search(query):
        matches = matching_tracks(query, 12)
        return json.dumps([t["title"] for t in matches], ensure_ascii=False)

    def player_card(query):
        en = is_en()
        queue = matching_tracks(query, 50)
        class PlayerCard(str):
            rich_cards = [{"type": "music_player", "tracks": queue, "spotify_client_id": load()["spotify_client_id"]}]
        if not queue and query.strip() and PlayerCard.rich_cards[0]["spotify_client_id"]:
            PlayerCard.rich_cards[0]["spotify_query"] = query.strip()[:200]
            return PlayerCard("Searching in connected Spotify." if en else "Поищу в подключённом Spotify.")
        if queue:
            prefix = "First track: " if en else "Первый трек: "
            return PlayerCard(prefix + queue[0]["title"])
        if query.strip():
            return PlayerCard("No matches in the library." if en else "В каталоге нет совпадений.")
        return PlayerCard("Select music on this device." if en else "Выберите музыку на этом устройстве.")

    @api.directive("musicplayer", r"^@musicplayer(?:[ \t]+([^\n]*))?$",
                   "Перед выбором песни вызови music_search. В @musicplayer укажи точное название из результата. "
                   "Называй только подтверждённый трек. Если локальный поиск пуст, укажи в @musicplayer "
                   "запрошенное название или исполнителя для поиска в подключённом Spotify. "
                   "Не придумывай исполнителя для жанровой просьбы. "
                   "Треки на устройстве могут быть недоступны, не обещай, что воспроизведение уже началось.")
    def player_directive(matches):
        query = (matches[0] or "").strip()
        if not query:
            return ["No track selected to play." if is_en() else "Трек для воспроизведения не выбран."]
        card = player_card(query)
        return card if card.rich_cards[0]["tracks"] or "spotify_query" in card.rich_cards[0] else [str(card)]

    @api.directive("musicguide", r"^@musicguide[ \t]+([^\n]+)$",
                   "Если просят познакомить с музыкой или составить авторский плейлист, подготовь весь маршрут "
                   "сразу: от 2 до 12 строк @musicguide Исполнитель - Композиция | короткая реплика. "
                   "После | реплику можно опустить. Для локальных файлов сверяй названия через music_search. "
                   "Используй оригинальные названия для Spotify. Не добавляй @musicplayer. "
                   "В обычном тексте кратко представь тему, не объявляй, что конкретный трек уже играет. "
                   "Каждая реплика появится после окончания своей композиции. "
                   "Расскажи одну деталь о том, что слушатель только что услышал.")
    def guide(matches):
        en = is_en()
        if not 2 <= len(matches) <= 12:
            return [
                "A music tour needs between 2 and 12 tracks."
                if en else "Для музыкальной экскурсии нужно от 2 до 12 композиций."
            ]
        steps = []
        for line in matches:
            query, _, comment = line.partition("|")
            query = query.strip()
            if not query or len(query) > 200 or len(comment) > 600:
                return ["Could not read the track list." if en else "Не удалось прочитать список композиций."]
            steps.append({"query": query, "comment": comment.strip()})
        local = [matching_tracks(step["query"], 1) for step in steps]
        client = load()["spotify_client_id"]
        if not all(local) and not client:
            return [
                "Not all tour tracks were found in the library."
                if en else "Не все композиции экскурсии найдены в библиотеке."
            ]
        class Guide(str):
            rich_cards = [{"type": "music_player", "guide": steps, "spotify_client_id": client,
                           "tracks": [items[0] for items in local] if all(local) else []}]
        return Guide("Music tour" if en else "Музыкальная экскурсия")

    def save(cfg: dict):
        tmp = cfg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, cfg_path)

    def journal(name: str, result: str):
        # Log title and outcome only: URLs may contain tokens
        try:
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {name!r}: {result}\n")
        except OSError:
            pass

    class PlayerHelp(str):
        pass

    def find(cfg: dict, name: str) -> str | None:
        want = name.strip().lower()
        for k in cfg["playlists"]:
            if k.lower() == want:
                return k
        return None

    def pick(cfg: dict, query: str) -> list[str]:
        """Названия для кнопок: подходящие запросу, затем предпочитаемый, затем остальные; до MAX_OFFERS."""
        names = list(cfg["playlists"])
        words = [w[:5] for w in re.findall(r"\w+", query.lower()) if len(w) > 2]
        hit = [n for n in names if any(w in n.lower() for w in words)]
        first = find(cfg, cfg["default"]) if cfg["default"] else None
        order = hit or ([first] if first else [])
        order += [n for n in names if n not in order]
        return order[:MAX_OFFERS]

    def offers(names: list[str]) -> list:
        prefix = "Play: " if is_en() else "Включить: "
        return [(f"/music play {n}", f"{prefix}{n}") for n in names]

    def play(name: str) -> str:
        en = is_en()
        cfg = load()
        key = find(cfg, name)
        if key is None:
            return "No such playlist. /music to list." if en else "Такого плейлиста нет. /music — список."
        target = cfg["playlists"][key]
        try:
            check_target(target, en=en)
        except MusicError as e:
            return f'Playlist "{key}" is not configured: {e}.' if en else f"Плейлист «{key}» не настроен: {e}."

        def run() -> str:
            run_en = is_en()
            try:
                launch(target, cfg["player"], api.data_dir, en=run_en)
            except MusicError as e:
                journal(key, f"ошибка: {e}")
                return f"Could not start: {e}." if run_en else f"Не запустил: {e}."
            except Exception as e:  # Unexpected OS error — report it without exposing raw paths
                journal(key, f"сбой: {type(e).__name__}")
                return f"Could not start: {type(e).__name__}." if run_en else f"Не запустил: {type(e).__name__}."
            journal(key, "запущено")
            return "Started." if run_en else "Запустил."

        summary = f"play music: {key}" if en else f"включить музыку: {key}"
        return api.submit("play", 2, summary, run, external=True, terse=True).text

    def add(rest: str) -> str:
        en = is_en()
        name, sep, target = rest.partition("|")
        name, target = name.strip(), target.strip()
        if not sep or not name or not target:
            return (
                "Example: /music add Calm | https://playlist-link"
                if en else "Пример: /music add Спокойная | https://ссылка-на-плейлист"
            )
        if len(name) > MAX_NAME or "\n" in name:
            return (
                f"Name must be up to {MAX_NAME} characters, single line."
                if en else f"Название — до {MAX_NAME} символов, одной строкой."
            )
        try:
            check_target(target, en=en)
        except MusicError as e:
            return f"Could not add: {e}." if en else f"Не добавил: {e}."

        def run() -> str:
            run_en = is_en()
            cfg = load()
            cfg["playlists"][find(cfg, name) or name] = target
            if not cfg["default"]:
                cfg["default"] = name
            save(cfg)
            return f'Playlist "{name}" saved.' if run_en else f"Плейлист «{name}» сохранён."

        summary = f'save playlist "{name}"' if en else f"сохранить плейлист «{name}»"
        return api.submit("add", 2, summary, run, external=True, terse=True).text

    @api.command("music", "музыка: /music [запрос] — кнопки плейлистов; /music add Название | ссылка")
    def music(args):
        en = is_en()
        args = args.strip()
        head, _, rest = args.partition(" ")
        if head == "play" and rest.strip():
            return play(rest)
        if head == "player":
            return player_card(rest)
        if head == "add":
            return add(rest)
        cfg = load()
        if cfg["folders"] or remote_sources:
            return player_card(args)
        if not cfg["playlists"]:
            help_text = PlayerHelp(
                "No playlists yet. Add one: /music add Calm | https://playlist-link\n"
                "Set the player and music folders in module settings."
                if en else
                "Плейлистов пока нет. Добавь: /music add Спокойная | https://ссылка-на-плейлист\n"
                "Плеер и путь к файлам — в настройках модуля."
            )
            help_text.rich_cards = [{"type": "music_player", "tracks": [], "spotify_client_id": cfg["spotify_client_id"]}]
            return help_text
        names = pick(cfg, args)
        return api.buttons("What would you like to play?" if en else "Что включить?", offers(names))

    def label(rest: str) -> str | None:
        head, _, name = rest.partition(" ")
        if head != "play":
            return None
        key = find(load(), name)
        if not key:
            return None
        return f"Play: {key}" if is_en() else f"Включить: {key}"

    api.offer_label("music", label)

    @api.context
    def ctx(question):
        if not MUSIC_WORDS.search(question):
            return None
        cfg = load()
        if not cfg["playlists"] or cfg["folders"] or remote_sources:
            return ("Проверь локальный каталог через music_search. Если совпадений нет и Spotify настроен, "
                    "передай в @musicplayer название или исполнителя в оригинальном написании для поиска на устройстве. "
                    + ("Spotify настроен." if cfg["spotify_client_id"] else "Spotify не настроен."))
        names = pick(cfg, question)
        return ("Музыка: плейлисты владельца — " + ", ".join(cfg["playlists"]) + ". Сам не запускаешь: "
                "ответь одной короткой фразой и добавь в конец строки (до трёх) вида "
                + " ".join(f"«@offer /music play {n}»" for n in names[:1])
                + " — подходящие под просьбу плейлисты. Пути и ссылки не показывай.")

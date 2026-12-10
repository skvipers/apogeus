"""Каталог пакетов скиллов и создание самодостаточной папки проекта."""
from __future__ import annotations

import ctypes
import errno
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache


SKILL_ID = re.compile(r"[a-z0-9][a-z0-9_-]{1,31}")


class TemplateError(ValueError):
    pass


def parse_front(text: str) -> tuple[dict, str]:
    """Фронтматтер в формате key: value, затем текст."""
    meta, body = {}, text
    if text.startswith("---"):
        head, sep, rest = text[3:].partition("\n---")
        if sep:
            body = rest.lstrip("\n")
            for line in head.splitlines():
                k, s, v = line.partition(":")
                if s and k.strip():
                    meta[k.strip()] = v.strip()
    return meta, body.strip()


def _ordinary(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise TemplateError(f"Ссылка в пакете не поддерживается: {path.name}")
    return info


@dataclass(frozen=True)
class SkillRef:
    id: str
    path: Path
    origin: str
    description: str

    def copy_to(self, dest: Path):
        if dest.resolve().is_relative_to(self.path.parent.resolve()):
            raise TemplateError(f"Назначение находится внутри исходного пакета «{self.id}».")
        try:
            copy_folder(self.path.parent, dest)
        except OSError as exc:
            raise TemplateError(f"Не удалось скопировать скилл «{self.id}» ({type(exc).__name__}).") from exc


def copy_folder(folder: Path, target: Path):
    _ordinary(folder)
    target.mkdir(parents=True)
    for entry in folder.iterdir():
        mode = _ordinary(entry).st_mode
        if stat.S_ISDIR(mode):
            copy_folder(entry, target / entry.name)
        elif stat.S_ISREG(mode):
            shutil.copy2(entry, target / entry.name)
        else:
            raise TemplateError(f"В пакете есть специальный файл {entry.name}.")


class SkillCatalog:
    def __init__(self, home: Path, release: Path):
        self.home = home / "skills"
        self.release = release / ".claude" / "skills"

    @staticmethod
    @lru_cache(maxsize=16)
    def _read_references(path: Path, modified: int, size: int, inode: int) -> dict:
        # Stat values in the cache key include both in-place edits and atomic replacement.
        try:
            with path.open("rb") as f:
                data = tomllib.load(f).get("references", {})
        except ValueError:
            return {}  # Cache parsing failures until the file is corrected as well.
        return data if isinstance(data, dict) else {}

    def _references(self) -> dict:
        path = self.home / "catalog.toml"
        try:
            _ordinary(self.home)
            info = _ordinary(path)
            if stat.S_ISREG(info.st_mode):
                return self._read_references(path, info.st_mtime_ns, info.st_size, info.st_ino)
        except (OSError, ValueError):
            pass  # An unreadable index does not disable home or release packages.
        return {}

    def _external(self, value) -> Path | None:
        if not isinstance(value, str) or not value.strip() or "://" in value:
            return None
        if value.replace("\\", "/").startswith("//"):  # Explicit filesystem references are local.
            return None
        path = Path(value)
        if path.drive and not path.is_absolute():
            return None
        path = self.home / path
        path = path if path.name == "SKILL.md" else path / "SKILL.md"
        try:
            package = path.parent.resolve(strict=True)
        except RuntimeError:
            return None  # pathlib reports a symlink loop this way on Python 3.11/3.12
        secrets = (self.home.parent / "secrets").resolve()
        if package.is_relative_to(secrets) or secrets.is_relative_to(package):
            return None
        return path

    @staticmethod
    @lru_cache(maxsize=512)
    def _description(path: Path, modified: int, size: int, inode: int) -> str:
        meta, _ = parse_front(path.read_text(encoding="utf-8"))
        return " ".join(meta.get("description", "").split())

    def resolve(self, skill_id: str) -> SkillRef | None:
        if not SKILL_ID.fullmatch(skill_id):
            return None
        try:
            path = self.home / skill_id / "SKILL.md"
            if os.path.lexists(path):
                origin = "home"
                _ordinary(self.home)
            else:
                references = self._references()
                if skill_id in references:
                    origin = "reference"
                    path = self._external(references[skill_id])
                    if path is None:
                        return None
                else:
                    origin = "release"
                    path = self.release / skill_id / "SKILL.md"
                    _ordinary(self.release)
            if path.is_file():
                _ordinary(path.parent)
                info = _ordinary(path)
                description = self._description(path, info.st_mtime_ns, info.st_size, info.st_ino)
                return SkillRef(skill_id, path, origin, description)
        except (OSError, ValueError):
            pass  # A single broken package must not interrupt unrelated conversations.
        return None

    def list(self) -> list[SkillRef]:
        ids = {}
        for root in (self.home, self.release):
            try:
                if stat.S_ISDIR(_ordinary(root).st_mode):
                    ids.update(dict.fromkeys(sorted(p.name for p in root.iterdir())))
            except (OSError, TemplateError):
                pass
            if root == self.home:
                ids.update(dict.fromkeys(sorted(self._references())))
        return [ref for name in ids if (ref := self.resolve(name))]


def skill_index(refs: list[SkillRef]) -> str:
    lines = ["## Скиллы проекта", "",
             "Выбери скилл по задаче и прочитай его SKILL.md. Ссылки на ресурсы внутри пакета относительны к нему.", ""]
    for ref in refs:
        path = f".claude/skills/{ref.id}/SKILL.md"
        origin, source = {"home": ("дом экземпляра", f"skills/{ref.id}/SKILL.md"),
                          "reference": ("ссылка каталога", f"skills/catalog.toml#{ref.id}"),
                          "release": ("релиз", path)}[ref.origin]
        lines.append(f"- [{ref.id}]({path}) — {ref.description}. Источник — {origin}, `{source}`.")
    return "\n".join(lines) + "\n"


def publish_new_directory(source: Path, dest: Path):
    """Atomic rename without clobbering even an empty directory created by another process."""
    if os.name == "nt":
        source.rename(dest)  # Windows rename fails if dest already exists.
        return
    lib = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux") and hasattr(lib, "renameat2"):
        result = lib.renameat2(-100, os.fsencode(source), -100, os.fsencode(dest), 1)  # RENAME_NOREPLACE
    elif sys.platform == "darwin" and hasattr(lib, "renamex_np"):
        result = lib.renamex_np(os.fsencode(source), os.fsencode(dest), 4)  # RENAME_EXCL
    else:
        raise TemplateError("Файловая система не поддерживает атомарное создание папки без перезаписи.")
    if result:
        code = ctypes.get_errno()
        if code in (errno.ENOTEMPTY, errno.EEXIST):
            raise FileExistsError(str(dest))
        raise OSError(code, os.strerror(code), str(dest))


def staged_identity(stage: Path) -> dict:
    info = stage.lstat()
    return {"folder": stage.parent.name, "device": info.st_dev, "inode": info.st_ino}


def recover_template_projects(projects: dict) -> bool:
    """Finish a published registration or a staged rename interrupted by process exit."""
    changed = False
    for pid, project in list(projects.items()):
        saved = project.get("template_stage")
        if not saved:
            continue
        dest = Path(project["bindings"]["main"]["path"])
        if not re.fullmatch(r"\.apogeus-[a-zA-Z0-9_-]+", saved["folder"]):
            raise TemplateError("Некорректная запись о подготовке шаблона.")
        stage = dest.parent / saved["folder"] / "project"

        def matches(path):
            try:
                info = path.lstat()
            except FileNotFoundError:
                return False
            return stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == (saved["device"], saved["inode"])

        if not matches(dest) and matches(stage) and not os.path.lexists(dest):
            try:
                publish_new_directory(stage, dest)
            except FileExistsError:
                pass  # Concurrent folder contention is checked below.
        if matches(dest):
            del project["template_stage"]
        else:
            del projects[pid]  # Leave the other process's working directory untouched.
        changed = True
        try:
            stage.parent.rmdir()  # Only remove an empty staging directory; preserve any newly added files
        except OSError:
            pass
    return changed


class ProjectTemplates:
    def __init__(self, home: Path, release: Path):
        self.roots = (home / "templates", release / "templates")
        self.skills = SkillCatalog(home, release)

    def get(self, name: str):
        if not SKILL_ID.fullmatch(name):
            raise TemplateError(f"Некорректный ID шаблона «{name}».")
        for root in self.roots:
            path = root / (name + ".toml")
            if not path.is_file():
                continue
            _ordinary(root)
            _ordinary(path)
            try:
                data = tomllib.loads(path.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise TemplateError(f"Ошибка шаблона «{name}»: {exc}") from exc
            for field in ("description", "instructions"):
                if not isinstance(data.get(field), str) or not data[field].strip():
                    raise TemplateError(f"В шаблоне «{name}» требуется текстовое поле {field}.")
            refs = data.get("skills")
            if not isinstance(refs, list) or not all(isinstance(s, str) and SKILL_ID.fullmatch(s) for s in refs):
                raise TemplateError(f"В шаблоне «{name}» требуется список идентификаторов skills.")
            return {"id": name, "scaffold": root / name, "description": data["description"], "instructions": data["instructions"],
                    "skills": list(dict.fromkeys(refs))}
        raise TemplateError(f"Нет шаблона «{name}». Посмотри /pm templates.")

    def list(self):
        names = {p.stem for root in self.roots if root.is_dir()
                 for p in root.glob("*.toml") if SKILL_ID.fullmatch(p.stem)}
        return [self.get(name) for name in sorted(names)]

    @contextmanager
    def stage(self, template_id: str, dest: Path, name: str):
        if os.path.lexists(dest):
            raise TemplateError(f"Папка уже существует: {dest}")
        template = self.get(template_id)
        refs = []
        for skill_id in template["skills"]:
            ref = self.skills.resolve(skill_id)
            if not ref:
                raise TemplateError(f"Для шаблона «{template_id}» нужен отсутствующий скилл «{skill_id}».")
            refs.append(ref)
        sources = [template["scaffold"], *(ref.path.parent for ref in refs)]
        if any(dest.parent.resolve().is_relative_to(source.resolve()) for source in sources):
            raise TemplateError("Папка нового проекта находится внутри исходного пакета шаблона или скилла.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".apogeus-", dir=dest.parent) as tmp:
            stage = Path(tmp) / "project"
            scaffold = template["scaffold"]
            if os.path.lexists(scaffold):
                copy_folder(scaffold, stage)
            else:
                stage.mkdir()
            for ref in refs:
                ref.copy_to(stage / ".claude" / "skills" / ref.id)
            guide = stage / "AGENTS.md"
            body = guide.read_text(encoding="utf-8").strip() if guide.exists() else f"# {name}"
            guide.write_text(f"{body}\n\n{template['instructions'].strip()}\n\n" + skill_index(refs), encoding="utf-8")
            for guide_name in ("CLAUDE.md", "GEMINI.md"):
                agent_guide = stage / guide_name
                if not agent_guide.exists():
                    agent_guide.write_text("Правила проекта и список скиллов находятся в [AGENTS.md](AGENTS.md).\n",
                                           encoding="utf-8")
            yield stage, [ref.id for ref in refs]

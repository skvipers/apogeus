"""Проверка актуальности карты проекта в AGENTS.md и docs/PROJECT_MAP.md."""

from __future__ import annotations

import pathlib
import re
import unittest
from urllib.parse import unquote, urlsplit

ROOT = pathlib.Path(__file__).resolve().parent.parent
AGENTS_MD = ROOT / "AGENTS.md"
MAP_MD = ROOT / "docs" / "PROJECT_MAP.md"

_PATH_PREFIXES = (
    "apogeus/",
    "bridge/",
    "modules/",
    "tools/",
    "docs/",
    "personality/",
    "config/",
    "tests/",
    ".claude/",
)

# Legacy paths mentioned in notes for rollback compatibility.
_HISTORICAL_PATHS = {
    "apogeus/providers.py",
}


def _extract_code_paths(text: str) -> list[str]:
    found: list[str] = []
    for token in re.findall(r"`([^`\n]+)`", text):
        token = token.strip()
        if not token.startswith(_PATH_PREFIXES):
            continue
        if any(ch in token for ch in ("*", "<", ">", " ", "(", ")", "|")):
            continue
        found.append(token)
    return found


class ProjectMapFreshnessTest(unittest.TestCase):
    def test_files_exist(self) -> None:
        self.assertTrue(AGENTS_MD.is_file(), "Отсутствует AGENTS.md")
        self.assertTrue(MAP_MD.is_file(), "Отсутствует docs/PROJECT_MAP.md")

    def test_referenced_paths_exist(self) -> None:
        for doc in (AGENTS_MD, MAP_MD):
            text = doc.read_text(encoding="utf-8")
            missing: list[str] = []
            for rel in _extract_code_paths(text):
                if rel in _HISTORICAL_PATHS:
                    continue
                target = ROOT / rel.rstrip("/")
                if not target.exists():
                    missing.append(rel)
            self.assertEqual(
                missing,
                [],
                f"Битые пути в {doc.relative_to(ROOT).as_posix()}: {missing}",
            )

    def test_relative_links_in_agent_guides_resolve(self) -> None:
        guides = (AGENTS_MD, ROOT / "docs/UI.md", ROOT / "docs/RELEASES.md", ROOT / "docs/FEATURES.md")
        for guide in guides:
            links = re.findall(r"\[[^]\n]+\]\(([^()\s]+)\)", guide.read_text(encoding="utf-8"))
            for link in links:
                url = urlsplit(link)
                if url.scheme or url.netloc or not url.path:
                    continue
                with self.subTest(guide=guide.name, link=link):
                    self.assertTrue((guide.parent / unquote(url.path)).exists(), link)

    def test_all_core_and_bridge_modules_listed_in_project_map(self) -> None:
        text = MAP_MD.read_text(encoding="utf-8")
        missing: list[str] = []
        for top in ("apogeus", "bridge"):
            for path in sorted((ROOT / top).rglob("*.py")):
                if path.name == "__init__.py" and path.parent != ROOT / "apogeus" and path.parent != ROOT / "apogeus" / "modsystem":
                    continue
                rel = path.relative_to(ROOT).as_posix()
                if f"`{rel}`" not in text:
                    missing.append(rel)
        self.assertEqual(
            missing,
            [],
            "Новые файлы не отражены в docs/PROJECT_MAP.md — добавь их в карту: "
            + ", ".join(missing),
        )

    def test_all_release_modules_listed_in_project_map(self) -> None:
        text = MAP_MD.read_text(encoding="utf-8")
        missing: list[str] = []
        for tier in ("system", "installed"):
            tier_dir = ROOT / "modules" / tier
            for manifest in sorted(tier_dir.glob("*/module.toml")):
                mod_id = manifest.parent.name
                if f"`{mod_id}`" not in text:
                    missing.append(f"modules/{tier}/{mod_id}")
        self.assertEqual(
            missing,
            [],
            "Модули релиза не отражены в docs/PROJECT_MAP.md — добавь их в карту: "
            + ", ".join(missing),
        )


if __name__ == "__main__":
    unittest.main()

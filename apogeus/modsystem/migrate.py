"""Preserve optional modules from a trusted local release when upgrading an instance."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from .manifest import Manifest
from .registry import PREVIOUS_RELEASE_PLUGINS


# These were the only files shipped in each of the seven packages.
PREVIOUS_MODULES = ("atmosphere", "cinema", "experiments", "leisure", "music", "newspaper", "reminders")
PACKAGE_FILES = ("module.toml", "module.py")


def _package_ids(source: Path) -> list[str]:
    installed = source / "modules" / "installed"
    return [mid for mid in PREVIOUS_MODULES if os.path.lexists(installed / mid)]


def import_release_plugins(home: Path, source: Path) -> list[str]:
    """Publish a complete snapshot once. Existing owner packages keep their own lifecycle."""
    home = home.resolve(strict=True)
    source = source.resolve(strict=True)
    plugins = home / "plugins"
    destination = plugins / PREVIOUS_RELEASE_PLUGINS
    if os.path.lexists(destination):
        return []
    package_ids = _package_ids(source)
    if not package_ids:
        return []
    if plugins.resolve() != plugins:
        raise ValueError(f"Cannot migrate through a linked plugins directory: {plugins}")
    plugins.mkdir(exist_ok=True)
    copied = []
    with tempfile.TemporaryDirectory(dir=plugins, prefix=".migration-") as tmp:
        # Neither the old nor the new registry can discover a half-written package.
        stage = Path(tmp) / "snapshot"
        stage.mkdir()
        for mid in package_ids:
            if os.path.lexists(plugins / mid) or os.path.lexists(home / "modules" / mid):
                continue
            package = source / "modules" / "installed" / mid
            target = stage / mid
            target.mkdir()
            for name in PACKAGE_FILES:
                path = package / name
                if path.resolve() != path or not path.is_file():
                    raise ValueError(f"Expected a regular release file: {path}")
                shutil.copyfile(path, target / name)
            if Manifest.load(target / "module.toml").tier != "installed":
                raise ValueError(f"Expected an installed module in the previous release: {mid}")
            copied.append(mid)
        # Keeps the snapshot nonempty even when every module has a local replacement.
        (stage / ".source").write_text(source.name + "\n", encoding="utf-8")
        try:
            stage.rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
            return []  # Another startup published the snapshot first.
    return copied


def migrate_deployed_plugins(home: Path, release: Path) -> None:
    """During probation current is the fallback; after promotion it is previous."""
    if release.parent != home / "releases" or os.path.lexists(home / "plugins" / PREVIOUS_RELEASE_PLUGINS):
        return
    state_file = home / "deploy.json"
    if not state_file.is_file():
        return
    state = json.loads(state_file.read_text(encoding="utf-8"))
    pending = state.get("pending") or {}
    if release.name == pending.get("tag"):
        tag, launch = state.get("current"), pending.get("fallback")
    elif release.name == state.get("current"):
        tag, launch = state.get("previous"), state.get("previous_launch")
    else:
        return
    if not tag:
        return
    if not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tag):
        raise ValueError("Invalid previous release tag in deploy.json")
    source = home / "releases" / tag
    if not _package_ids(source):
        return
    sha = (launch or {}).get("sha") or ""
    stamp = source / ".commit"
    if (stamp.resolve() != stamp or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", sha)
            or not stamp.is_file() or stamp.read_text(encoding="ascii").strip() != sha):
        raise ValueError(f"Cannot verify previous release {tag} against deploy.json")
    import_release_plugins(home, source)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, type=Path, help="existing instance home")
    parser.add_argument("--from-release", required=True, type=Path, help="trusted previous release or checkout")
    args = parser.parse_args()
    try:
        copied = import_release_plugins(args.home, args.from_release)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print("Imported modules: " + ", ".join(copied) if copied else "No modules to import.")


if __name__ == "__main__":
    main()

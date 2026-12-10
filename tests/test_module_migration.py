import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apogeus.app import App, RELEASE_DIR
from apogeus.llm.providers import EchoProvider
from apogeus.modsystem.manifest import iter_manifest_paths
from apogeus.modsystem.migrate import PREVIOUS_MODULES, import_release_plugins, migrate_deployed_plugins
from apogeus.modsystem.registry import PREVIOUS_RELEASE_PLUGINS


def write_module(root, mid, answer):
    directory = root / mid
    directory.mkdir(parents=True)
    (directory / "module.toml").write_text(
        f'id = "{mid}"\nname = "{mid}"\ntier = "installed"\nstatus = "active"\n'
        'created = 2026-01-01\nhypothesis = "example"\n', encoding="utf-8")
    (directory / "module.py").write_text(
        f'def setup(api):\n    api.command("probe_{mid}", "probe")(lambda args: {answer!r})\n', encoding="utf-8")
    return directory


class ModuleMigrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.old = self.home / "releases" / "v1"
        self.new = self.home / "releases" / "v2"
        self.old.mkdir(parents=True)
        shutil.copytree(RELEASE_DIR / "personality", self.new / "personality")
        self.installed = self.old / "modules" / "installed"
        self.snapshot = self.home / "plugins" / PREVIOUS_RELEASE_PLUGINS
        sha = "a" * 40
        self.launch = {"sha": sha}
        (self.old / ".commit").write_text(sha, encoding="ascii")
        self.set_state(current="v1", launch=self.launch, pending={"tag": "v2", "fallback": self.launch})

    def set_state(self, **state):
        (self.home / "deploy.json").write_text(json.dumps(state), encoding="utf-8")

    def app(self):
        with patch("apogeus.app.RELEASE_DIR", self.new):
            return App(self.home, EchoProvider())

    def test_candidate_loads_previous_packages_with_owner_overrides_and_disabled_state(self):
        for mid in PREVIOUS_MODULES:
            write_module(self.installed, mid, "release")
        write_module(self.installed, "private_module", "private")
        (self.installed / "music" / "session.json").write_text("private data", encoding="utf-8")
        write_module(self.home / "plugins", "cinema", "plugin")
        write_module(self.home / "modules", "leisure", "fork")
        cfg = self.home / "config" / "apogeus.toml"
        cfg.parent.mkdir()
        config = b'[modules]\ndisabled = ["reminders"]\n'
        cfg.write_bytes(config)
        preferences = self.home / "data" / "modules" / "music" / "config.json"
        preferences.parent.mkdir(parents=True)
        preferences.write_bytes(b'{"volume": 4}')

        reg = self.app().registry

        self.assertEqual(reg.errors, [])
        self.assertEqual(reg.run_command("probe_music", ""), "release")
        self.assertEqual(reg.run_command("probe_cinema", ""), "plugin")
        self.assertEqual(reg.run_command("probe_leisure", ""), "fork")
        self.assertNotIn("probe_reminders", reg.commands)
        manifests, errors = reg.discover_manifests()
        self.assertEqual(errors, [])
        self.assertEqual(set(manifests), set(PREVIOUS_MODULES))
        self.assertEqual(manifests["reminders"].origin, "plugins")
        self.assertEqual(manifests["leisure"].origin, "custom")
        self.assertEqual(cfg.read_bytes(), config)
        self.assertEqual(preferences.read_bytes(), b'{"volume": 4}')
        self.assertEqual({p.name for p in (self.snapshot / "reminders").iterdir()}, {"module.toml", "module.py"})
        self.assertFalse((self.snapshot / "music" / "session.json").exists())
        self.assertEqual({p.name for p in self.snapshot.iterdir() if p.is_dir()},
                         set(PREVIOUS_MODULES) - {"cinema", "leisure"})
        # A rollback using the original flat plugin discovery sees only the owner's plugin.
        old_view = iter_manifest_paths(self.home / "plugins", origin="plugins")
        self.assertEqual([path.parent.name for path, _ in old_view], ["cinema"])

    def test_promoted_release_imports_once_and_leaves_deleted_module_absent(self):
        write_module(self.installed, "music", "release")
        self.set_state(current="v2", previous="v1", previous_launch=self.launch)
        migrate_deployed_plugins(self.home, self.new)
        self.assertTrue((self.snapshot / "music" / "module.py").is_file())
        shutil.rmtree(self.snapshot / "music")
        migrate_deployed_plugins(self.home, self.new)
        self.assertFalse((self.snapshot / "music").exists())

    def test_missing_package_file_leaves_no_partial_snapshot_and_retry_succeeds(self):
        write_module(self.installed, "cinema", "release")
        package = write_module(self.installed, "music", "release")
        (package / "module.py").rename(package / "interrupted")
        with self.assertRaises(ValueError):
            import_release_plugins(self.home, self.old)
        self.assertEqual(list((self.home / "plugins").iterdir()), [])
        (package / "interrupted").rename(package / "module.py")
        self.assertEqual(import_release_plugins(self.home, self.old), ["cinema", "music"])
        self.assertEqual(import_release_plugins(self.home, self.old), [])

    def test_first_deploy_and_unmanaged_checkout_do_not_search_for_sources(self):
        write_module(self.installed, "music", "release")
        migrate_deployed_plugins(self.home, RELEASE_DIR)
        self.set_state(pending={"tag": "v2", "fallback": None})
        migrate_deployed_plugins(self.home, self.new)
        self.assertFalse((self.home / "plugins").exists())

    def test_mismatched_deploy_stamp_refuses_import(self):
        write_module(self.installed, "music", "release")
        (self.old / ".commit").write_text("b" * 40, encoding="ascii")
        with self.assertRaisesRegex(ValueError, "verify"):
            migrate_deployed_plugins(self.home, self.new)
        self.assertFalse(self.snapshot.exists())

    def test_linked_source_is_not_copied(self):
        package = write_module(self.installed, "music", "release")
        code = package / "module.py"
        other = self.home / "other.py"
        code.rename(other)
        try:
            code.symlink_to(other)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "regular release file"):
            import_release_plugins(self.home, self.old)
        self.assertFalse(self.snapshot.exists())

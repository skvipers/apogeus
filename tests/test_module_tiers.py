"""Тесты уровней модулей (system / installed / custom), форка и защиты границ."""
import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apogeus.app import App
from apogeus.config import Config
from apogeus.gateway import Gateway
from apogeus.selfdev.improve import Improver, Proposals, protected_edit_violations
from apogeus.modsystem import ConfirmText, Manifest, ManifestError, Registry
from apogeus.permissions import Permissions


def _write_mod(root: Path, mid: str, *, tier: str = "installed", license_name: str = "MIT",
               allow_fork: bool = True, body: str = 'def setup(api):\n    api.command("ping", "p")(lambda a: "pong")\n',
               extra_toml: str = ""):
    d = root / mid
    d.mkdir(parents=True, exist_ok=True)
    toml = (
        f'id = "{mid}"\n'
        f'name = "Модуль {mid}"\n'
        f'status = "active"\n'
        f'tier = "{tier}"\n'
        f'license = "{license_name}"\n'
        f'allow_fork = {"true" if allow_fork else "false"}\n'
        f'hypothesis = "Проверка"\n'
        f'created = 2026-11-20\n'
        f'{extra_toml}\n'
        f'[permissions]\n'
        f'read = []\n'
        f'write = ["data/modules/{mid}"]\n'
        f'network = []\n'
    )
    (d / "module.toml").write_text(toml, encoding="utf-8")
    (d / "module.py").write_text(body, encoding="utf-8")
    return d / "module.toml"


def _make_registry(tmp: Path) -> tuple[Registry, Path, Path, Path]:
    rel = tmp / "release_modules"
    plugins = tmp / "home" / "plugins"
    custom = tmp / "home" / "modules"
    data = tmp / "home" / "data"
    rel.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    perms = Permissions(data / "state" / "perm.json")
    gw = Gateway({}, {}, data / "logs" / "gateway.jsonl")
    reg = Registry(rel, data, perms, gw, None, lambda *a, **kw: None,
                   plugins_dir=plugins, custom_dir=custom)
    return reg, rel, plugins, custom


class TestManifestTiers(unittest.TestCase):
    def test_origin_enforces_tier(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            mf = _write_mod(p / "rel", "sysmod", tier="system", allow_fork=False,
                            extra_toml='[permissions]\ncore = ["history"]\n')
            # Remove duplicate [permissions] section
            mf.write_text(
                'id = "sysmod"\nname = "Sys"\nstatus = "active"\ntier = "system"\n'
                'license = "MIT"\nallow_fork = false\nhypothesis = "h"\ncreated = 2026-11-20\n'
                '[permissions]\ncore = ["history"]\nnetwork = []\n',
                encoding="utf-8",
            )
            m_rel = Manifest.load(mf, origin="release")
            self.assertEqual(m_rel.tier, "system")
            self.assertFalse(m_rel.modifiable)
            self.assertFalse(m_rel.forkable)
            self.assertEqual(m_rel.core_permissions, ["history"])

            # Modules in plugins/ and custom/ cannot declare tier='system' or obtain core_permissions
            m_pl = Manifest.load(mf, origin="plugins")
            self.assertEqual(m_pl.tier, "installed")
            self.assertEqual(m_pl.core_permissions, [])
            self.assertFalse(m_pl.modifiable)

            m_cu = Manifest.load(mf, origin="custom")
            self.assertEqual(m_cu.tier, "custom")
            self.assertEqual(m_cu.core_permissions, [])
            self.assertTrue(m_cu.modifiable)
            self.assertFalse(m_cu.forkable)

    def test_forkable_respects_license_and_flag(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            m_ok = Manifest.load(_write_mod(p, "m_ok", tier="installed", license_name="MIT", allow_fork=True))
            m_no = Manifest.load(_write_mod(p, "m_no", tier="installed", license_name="MIT", allow_fork=False))
            m_prop = Manifest.load(_write_mod(p, "m_prop", tier="installed", license_name="Proprietary", allow_fork=True))
            self.assertTrue(m_ok.forkable)
            self.assertFalse(m_no.forkable)
            self.assertFalse(m_prop.forkable)

    def test_repo_manifests_annotated_and_valid(self):
        from apogeus.modsystem import iter_manifest_paths
        repo_mods = Path(__file__).resolve().parent.parent / "modules"
        manifests = [Manifest.load(mf, origin="release") for mf, _ in iter_manifest_paths(repo_mods, origin="release")]
        private_installed = ("cosyvoice", "folders", "recs", "selfreview", "textgrade", "value")
        present_private = [iid for iid in private_installed if (repo_mods / "installed" / iid / "module.toml").is_file()]
        self.assertGreaterEqual(len(manifests), 17 + len(present_private))
        by_id = {m.id: m for m in manifests}
        for sid in ("budget", "calendar", "initiative", "memaudit", "nanobrain", "notes",
                    "subs", "system", "ttsetup"):
            self.assertEqual(by_id[sid].tier, "system", sid)
            self.assertEqual(by_id[sid].path.parent.parent.name, "system", sid)
            self.assertFalse(by_id[sid].forkable, sid)
            self.assertFalse(by_id[sid].modifiable, sid)
            self.assertEqual(by_id[sid].status, "active", sid)
        public_installed = ("cinema", "experiments", "leisure", "music", "newspaper", "reminders")
        for iid in (*public_installed, *present_private):
            self.assertEqual(by_id[iid].tier, "installed", iid)
            self.assertEqual(by_id[iid].path.parent.parent.name, "installed", iid)
            self.assertTrue(by_id[iid].forkable, iid)
            self.assertFalse(by_id[iid].modifiable, iid)
        self.assertEqual(by_id["reminders"].status, "active")
        for eid in ("selfreview", "value"):
            if eid in by_id:
                self.assertEqual(by_id[eid].status, "experimental", eid)


class TestMultiRootAndFork(unittest.TestCase):
    def test_retired_release_fork_is_not_loaded_or_deleted(self):
        with tempfile.TemporaryDirectory() as t:
            registry, _, _, custom = _make_registry(Path(t))
            manifest = _write_mod(custom, "architect", extra_toml='[forked_from]\nid="architect"\norigin="release"')
            report = registry.data_dir / "modules/architect/reports/latest.md"
            report.parent.mkdir(parents=True)
            report.write_text("старый отчёт", encoding="utf-8")
            registry.load_all(enabled=["architect"])
            self.assertEqual(registry.errors, [])
            self.assertNotIn("architect", registry.discover_manifests()[0])
            self.assertNotIn("ping", registry.commands)
            self.assertTrue(manifest.exists())
            self.assertEqual(report.read_text(encoding="utf-8"), "старый отчёт")

    def test_new_instance_loads_editable_defaults_once(self):
        repo_mods = Path(__file__).resolve().parent.parent / "modules"
        ids = {
            mid for mid in ("cosyvoice", "folders", "recs", "selfreview", "textgrade", "value")
            if (repo_mods / "installed" / mid / "module.toml").is_file()
        }
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            app = App(home, provider_kind="echo")
            self.assertEqual(app.registry.errors, [])
            self.assertEqual({m.id for m in app.registry.manifests.values() if m.modifiable}, ids)
            from apogeus.modsystem.api import ModuleAPI
            if "recs" in ids:
                recs = ModuleAPI(app.registry.manifests["recs"], app.registry)
                with self.assertRaises(PermissionError):
                    recs.review_input("history")
            if "value" in ids:
                value = ModuleAPI(app.registry.manifests["value"], app.registry)
                with self.assertRaises(PermissionError):
                    value.review_input("feedback")
            if "recs" in ids:
                source = home / "modules/recs/module.py"
                original = source.read_bytes() + b"\n# owner edit\n"
                source.write_bytes(original)
            again = App(home, provider_kind="echo")
            if "recs" in ids:
                self.assertEqual(again.registry.manifests["recs"].origin, "custom")
                self.assertEqual(source.read_bytes(), original)
            self.assertEqual(again.registry.manifests["experiments"].tier, "installed")

    def test_existing_instance_keeps_release_modules(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t)
            (home / "data/state").mkdir(parents=True)
            app = App(home, provider_kind="echo")
            self.assertEqual(app.registry.manifests["experiments"].tier, "installed")
            self.assertFalse((home / "modules/experiments").exists())
            if "folders" in app.registry.manifests:
                self.assertEqual(app.registry.manifests["folders"].tier, "installed")
                self.assertFalse((home / "modules/folders").exists())

    def test_initialize_custom_modules_skips_missing_private_sources(self):
        from apogeus.modsystem.registry import initialize_custom_modules
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            home_empty = root / "home_empty"
            empty_rel = root / "empty_modules"
            (empty_rel / "installed").mkdir(parents=True)
            initialize_custom_modules(home_empty, empty_rel)
            self.assertFalse((home_empty / "modules").exists())

            home_partial = root / "home_partial"
            partial_rel = root / "partial_modules"
            _write_mod(partial_rel / "installed", "recs", tier="installed", allow_fork=True)
            initialize_custom_modules(home_partial, partial_rel)
            self.assertTrue((home_partial / "modules/recs/module.toml").is_file())
            self.assertFalse((home_partial / "modules/folders").exists())
            self.assertFalse((home_partial / "modules/textgrade").exists())

            # Existing custom files and private data are neither deleted nor overwritten
            custom_note = home_partial / "modules/recs/owner_note.txt"
            custom_note.write_text("keep", encoding="utf-8")
            private_data = home_partial / "data/modules/recs/private.json"
            private_data.parent.mkdir(parents=True)
            private_data.write_text('{"ok": true}', encoding="utf-8")
            initialize_custom_modules(home_partial, empty_rel)
            self.assertEqual(custom_note.read_text(encoding="utf-8"), "keep")
            self.assertEqual(private_data.read_text(encoding="utf-8"), '{"ok": true}')

    def test_system_cannot_be_overridden_by_plugins_or_custom(self):
        with tempfile.TemporaryDirectory() as d:
            reg, rel, plugins, custom = _make_registry(Path(d))
            _write_mod(rel, "coremod", tier="system", allow_fork=False,
                       body='def setup(api):\n    api.command("corecmd", "c")(lambda a: "release")\n')
            _write_mod(plugins, "coremod", tier="installed",
                       body='def setup(api):\n    api.command("corecmd", "c")(lambda a: "plugin")\n')
            _write_mod(custom, "coremod", tier="custom",
                       body='def setup(api):\n    api.command("corecmd", "c")(lambda a: "custom")\n')
            reg.load_all()
            self.assertEqual(reg.manifests["coremod"].tier, "system")
            self.assertEqual(reg.manifests["coremod"].origin, "release")
            self.assertEqual(reg.run_command("corecmd", ""), "release")
            self.assertTrue(any("нельзя перекрыть" in e for e in reg.errors))

    def test_custom_overrides_installed_and_fork_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            reg, rel, plugins, custom = _make_registry(tmp)
            _write_mod(rel, "demo", tier="installed", license_name="MIT", allow_fork=True,
                       body='def setup(api):\n    api.command("demo", "d")(lambda a: "from_release")\n')
            reg.load_all()
            self.assertEqual(reg.run_command("demo", ""), "from_release")
            self.assertEqual(reg.manifests["demo"].tier, "installed")

            forked = reg.fork_module("demo")
            self.assertEqual(forked.tier, "custom")
            self.assertEqual(forked.origin, "custom")
            self.assertTrue(forked.modifiable)
            self.assertFalse(forked.forkable)
            self.assertEqual(forked.forked_from.get("id"), "demo")
            self.assertEqual(forked.forked_from.get("origin"), "release")
            self.assertEqual(forked.forked_from.get("license"), "MIT")

            # Modify the custom copy and verify a fresh Registry loads it instead
            (custom / "demo" / "module.py").write_text(
                'def setup(api):\n    api.command("demo", "d")(lambda a: "from_custom")\n',
                encoding="utf-8",
            )
            reg2 = Registry(rel, tmp / "home" / "data", reg.permissions, reg.gateway, None, lambda *a, **kw: None,
                            plugins_dir=plugins, custom_dir=custom)
            reg2.load_all()
            self.assertEqual(reg2.manifests["demo"].tier, "custom")
            self.assertEqual(reg2.manifests["demo"].origin, "custom")
            self.assertEqual(reg2.run_command("demo", ""), "from_custom")

    def test_fork_refuses_disallowed(self):
        with tempfile.TemporaryDirectory() as d:
            reg, rel, plugins, custom = _make_registry(Path(d))
            _write_mod(rel, "sysm", tier="system", allow_fork=False)
            _write_mod(rel, "closedm", tier="installed", license_name="Proprietary", allow_fork=True)
            _write_mod(rel, "noforkm", tier="installed", license_name="MIT", allow_fork=False)
            _write_mod(custom, "myown", tier="custom", license_name="MIT", allow_fork=False)
            for mid in ("sysm", "closedm", "noforkm", "myown", "missing", "../bad"):
                with self.assertRaises(ManifestError, msg=mid):
                    reg.fork_module(mid)


class TestImproverBoundaryProtection(unittest.TestCase):
    def test_protected_edit_violations(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            _write_mod(repo / "modules", "sysmod", tier="system", allow_fork=False)
            _write_mod(repo / "modules", "instmod", tier="installed", allow_fork=True)

            self.assertEqual(protected_edit_violations(repo, ["apogeus/memory.py", "tests/test_core.py"]), [])
            v_sup = protected_edit_violations(repo, ["tools/supervisor.py"])
            self.assertTrue(v_sup and "supervisor.py" in v_sup[0])
            v_dep = protected_edit_violations(repo, ["tools/deploy.py"])
            self.assertTrue(v_dep and "deploy.py" in v_dep[0])
            v_sys = protected_edit_violations(repo, ["modules/sysmod/module.py"])
            self.assertTrue(v_sys and "системный" in v_sys[0])
            v_inst = protected_edit_violations(repo, ["modules/instmod/module.py"])
            self.assertTrue(v_inst and "подключаемый" in v_inst[0] and "/modules fork instmod" in v_inst[0])
            # Deleting the module together with its manifest still modifies a protected release module.
            for tier in ("system", "installed"):
                self.assertTrue(protected_edit_violations(repo, [f"modules/{tier}/gone/module.toml"]))

    def test_verify_blocks_protected_module_edit(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
            _write_mod(repo / "modules", "cinema", tier="installed", allow_fork=True)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
            base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            # Agent edits an installed module directly
            (repo / "modules" / "cinema" / "module.py").write_text(
                'def setup(api):\n    api.command("ping", "p")(lambda a: "hacked")\n',
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "touch installed module"], cwd=repo, check=True)

            home = root / "home"
            cfg = Config.load(home)
            props = Proposals(cfg.data_dir / "state" / "proposals.json")
            p = props.add("Поправить кино", "что-то", "owner")
            notes = []
            imp = Improver(cfg, props, lambda text, **kw: notes.append(text), lambda text: None)
            imp.repo = repo
            with patch.object(imp, "_run_tests", return_value=(0, "OK")):
                imp._verify(p["id"], repo, base, "main", {"total_cost_usd": 0.1}, "готово", [], 0.0)
            updated = props.get(p["id"])
            self.assertEqual(updated["status"], "failed")
            self.assertIn("подключаемый модуль «cinema»", updated["error"])
            self.assertTrue(any("нарушена граница модулей" in n.lower() for n in notes))
            self.assertNotIn("попробовать ещё раз", notes[-1])


class TestAssistantModulesCommand(unittest.TestCase):
    def test_modules_report_and_fork_confirmation(self):
        with tempfile.TemporaryDirectory() as home:
            pdir = Path(home) / "data" / "modules" / "projects"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "config.json").write_text('{"roots":[]}', encoding="utf-8")
            app = App(home, provider_kind="echo")
            rep = app.assistant.modules_report()
            system, _ = app.assistant.build_prompt("/theme")
            self.assertIn("appearance (system)", system)
            self.assertIn("cinema (installed, форк разрешён)", system)
            self.assertIn("[модуль appearance]", system)
            self.assertIn("(системный)", rep)
            self.assertIn("(подключаемый)", rep)

            # System modules cannot be forked
            self.assertIn("нельзя", app.assistant.modules_command("fork system"))

            # Installed module fork requires confirmation
            out = app.assistant.modules_command("fork cinema")
            self.assertIsInstance(out, ConfirmText)
            self.assertFalse((Path(home) / "modules" / "cinema").exists())

            # Custom copy is created after confirmation
            res = app.permissions.confirm(out.confirm_pid)
            self.assertIn("переведён в самописные", res.text)
            self.assertTrue((Path(home) / "modules" / "cinema" / "module.toml").is_file())
            m = Manifest.load(Path(home) / "modules" / "cinema" / "module.toml", origin="custom")
            self.assertEqual(m.tier, "custom")
            self.assertEqual(m.forked_from.get("id"), "cinema")

            # Config settings for system modules 'system' and 'ttsetup'
            self.assertIn("Настройки мониторинга дисков", app.assistant.handle("/disk config"))
            self.assertIn("40 ГБ", app.assistant.handle("/disk set low_gb 40"))
            self.assertEqual(app.registry.providers["config:system"]()["low_gb"], 40.0)
            self.assertIn("Настройки озвучки", app.assistant.handle("/ttsetup settings"))
            self.assertIn("30", app.assistant.handle("/ttsetup set fast_enough_s 30"))
            self.assertEqual(app.registry.providers["config:ttsetup"]()["fast_enough_s"], 30)


try:
    import aiohttp  # noqa: F401
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
    _HAS_AIOHTTP = True
except ImportError:
    _HAS_AIOHTTP = False


@unittest.skipUnless(_HAS_AIOHTTP, "aiohttp not installed")
class TestBridgeModuleTiers(unittest.IsolatedAsyncioTestCase):
    async def test_music_settings_with_module_allowlist(self):
        with tempfile.TemporaryDirectory() as home:
            config = Path(home) / "config/apogeus.toml"
            config.parent.mkdir()
            config.write_text('[modules]\nenabled = ["system"]\n', encoding="utf-8")
            core = ChannelApp(home, provider_kind="echo")
            try:
                details = {row["id"]: row for row in core._module_details()}
                self.assertFalse(details["music"]["enabled"])
                self.assertFalse(details["music"]["pending_restart"])
                rows = core.module_set_enabled("music", True)["modules"]
                self.assertTrue(next(row for row in rows if row["id"] == "music")["pending_restart"])
                restarted = ChannelApp(home, provider_kind="echo")
                try:
                    details = {row["id"]: row for row in restarted._module_details()}
                    self.assertIn("folders", details["music"]["config"])
                    self.assertFalse(details["music"]["pending_restart"])
                    self.assertFalse(details["cinema"]["enabled"])
                finally:
                    if restarted.memory._db:
                        restarted.memory._db.close()
            finally:
                if core.memory._db:
                    core.memory._db.close()

    async def test_settings_metadata_and_fork_endpoint(self):
        with tempfile.TemporaryDirectory() as home:
            token = "test-only" * 5
            core = ChannelApp(home, provider_kind="echo")
            headers = {"Authorization": "Bearer " + token}
            async with TestClient(TestServer(application(core, token))) as http:
                resp = await http.get("/api/v1/settings", headers=headers)
                self.assertEqual(resp.status, 200)
                data = await resp.json()
                mods = {m["id"]: m for m in data["modules"]}
                self.assertEqual(mods["system"]["tier"], "system")
                self.assertFalse(mods["system"]["forkable"])
                self.assertFalse(mods["system"]["modifiable"])
                self.assertEqual(mods["cinema"]["tier"], "installed")
                self.assertTrue(mods["cinema"]["forkable"])
                self.assertFalse(mods["cinema"]["modifiable"])
                self.assertEqual(mods["initiative"]["status"], "active")
                self.assertIsInstance(mods["initiative"]["config"], dict)
                self.assertIn("night", mods["initiative"]["config"])
                self.assertIn("threshold", mods["initiative"]["config"])
                self.assertEqual(data["quiet_hours"], "01:00-10:00")
                for mid in ("budget", "calendar", "memaudit", "nanobrain", "subs", "system", "ttsetup"):
                    self.assertEqual(mods[mid]["status"], "active", mid)
                    self.assertIsInstance(mods[mid]["config"], dict, mid)
                self.assertEqual(mods["nanobrain"]["tier"], "system")
                self.assertFalse(mods["nanobrain"]["forkable"])
                self.assertFalse(mods["nanobrain"]["modifiable"])
                self.assertTrue(mods["nanobrain"]["can_disable"])
                self.assertEqual(mods["nanobrain"]["config"]["topic_days"], 0)

                async def post(path, payload, key, expected=200):
                    task = asyncio.create_task(
                        http.post(
                            "/api/v1/" + path,
                            json=payload,
                            headers={**headers, "Idempotency-Key": key},
                        )
                    )
                    async with asyncio.timeout(4):
                        while not task.done():
                            core.pump()
                            await asyncio.sleep(0.01)
                    r = task.result()
                    self.assertEqual(r.status, expected, await r.text())
                    return await r.json()

                await post("modules/system/fork", {}, "fork-sys", expected=400)
                await post("modules/nanobrain/fork", {}, "fork-nb", expected=400)
                disabled_nb = await post("modules/nanobrain/enabled", {"enabled": False}, "disable-nb", expected=200)
                self.assertFalse(disabled_nb["enabled"])
                await post("modules/nanobrain/enabled", {"enabled": True}, "enable-nb", expected=200)
                self.assertFalse(mods["notes"]["can_disable"])
                self.assertEqual(mods["notes"]["config"], {"ai_write": True})
                await post("modules/notes/enabled", {"enabled": False}, "disable-notes", expected=409)
                await post("modules/notes/config", {"config": {"ai_write": False}}, "notes-settings")
                project = core.workspace.create_project("Notebook")
                created = await post("notes", {"title": "План", "text": "Начать", "tags": "",
                                               "project_ids": [project["id"]]}, "new-note", expected=201)
                view = await http.get(f"/api/v1/workspace/projects/{project['id']}/resume", headers=headers)
                self.assertEqual((await view.json())["linked_notes"], [created])
                res = await post("modules/cinema/fork", {}, "fork-notes", expected=200)
                self.assertEqual(res["id"], "cinema")
                self.assertEqual(res["tier"], "custom")
                self.assertTrue(res["pending_restart"])
                after = {m["id"]: m for m in res["modules"]}
                self.assertEqual(after["cinema"]["tier"], "custom")
                self.assertEqual(after["cinema"]["origin"], "custom")
                self.assertTrue(after["cinema"]["modifiable"])
                self.assertTrue(after["cinema"]["pending_restart"])
                self.assertEqual(after["cinema"]["forked_from"]["id"], "cinema")


class TestPortableBridgeModules(unittest.TestCase):
    def _make_api(self, tmp: Path, *, copy_plugins=(), disabled=()):
        import json
        import shutil
        from bridge.modules_api import ModulesApiMixin
        from bridge.store import Fault

        repo_installed = Path(__file__).resolve().parent.parent / "modules" / "installed"
        rel = tmp / "empty_release_modules"
        (rel / "installed").mkdir(parents=True, exist_ok=True)
        home = tmp / "home"
        plugins = home / "plugins"
        custom = home / "modules"
        data = home / "data"
        data.mkdir(parents=True, exist_ok=True)
        for mid in copy_plugins:
            shutil.copytree(
                repo_installed / mid,
                plugins / mid,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        perms = Permissions(data / "state" / "perm.json")
        gw = Gateway({}, {}, data / "logs" / "gateway.jsonl")
        reg = Registry(rel, data, perms, gw, None, lambda *a, **kw: None,
                       plugins_dir=plugins, custom_dir=custom)
        reg.load_all(disabled=disabled)

        class DummyCore(ModulesApiMixin):
            def __init__(self, cfg, registry):
                self.cfg = cfg
                self.registry = registry

            @staticmethod
            def _read_json(path: Path):
                try:
                    return json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return None

        return DummyCore(Config.load(home), reg), Fault

    def test_leisure_settings_without_a_file_and_with_saved_preferences(self):
        import json
        with tempfile.TemporaryDirectory() as d:
            core, fault = self._make_api(Path(d), copy_plugins=("leisure",))
            self.assertEqual(core.registry.errors, [])
            path = core.cfg.data_dir / "modules" / "leisure" / "config.json"
            row, = core._module_details()
            self.assertFalse(path.exists())
            config = row["config"]
            self.assertEqual(set(config), set(row["config_descriptions"]))
            self.assertEqual(config["ride"]["hours"], [10, 21])
            self.assertEqual(config["city"], "")
            core.module_save_config("leisure", {**config, "vehicles": ["bike"]})
            run = core.registry.commands
            self.assertIn("bike", run["ride"].handler(""))
            core.registry.gateway.request = lambda *a, **k: (200, json.dumps({"results": [
                {"name": "Example", "latitude": 0.0, "longitude": 5.0}]}).encode())
            run["city"].handler("Example")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["vehicles"], ["bike"])
            path.write_text(json.dumps({"city": "Example", "lat": 0.0, "lon": 5.0,
                                        "ride": {"min_temp": 8}, "legacy_key": 42}), encoding="utf-8")
            config = core._module_details()[0]["config"]
            self.assertEqual((config["city"], config["lat"], config["ride"]["min_temp"]), ("Example", "0.0", 8))
            self.assertEqual(config["ride"]["max_wind"], 8)
            self.assertEqual(config["legacy_key"], 42)
            for changes in ({"lat": ""}, {"ride": {"hours": [22, 6]}}, {"vehicles": "bike"}):
                with self.subTest(changes=changes), self.assertRaises(fault):
                    core.module_save_config("leisure", {**config, **changes})
            self.assertEqual(config, core._module_details()[0]["config"])

    def test_experiments_and_cinema_work_from_plugins_without_release_imports(self):
        import json
        import sys
        with tempfile.TemporaryDirectory() as d:
            core, Fault = self._make_api(Path(d), copy_plugins=("experiments", "cinema"))
            self.assertEqual(core.registry.errors, [])
            self.assertEqual(core.registry.manifests["experiments"].origin, "plugins")
            self.assertEqual(core.registry.manifests["cinema"].origin, "plugins")

            # Block direct imports of release packages modules.installed.* — bridge must go through the registry
            blocked = {
                "modules.installed.experiments": None,
                "modules.installed.experiments.module": None,
                "modules.installed.cinema": None,
                "modules.installed.cinema.module": None,
            }
            with patch.dict(sys.modules, blocked):
                saved = core.module_save_config(
                    "experiments",
                    {"timeout_s": 120, "max_timeout_s": 600, "allow_paid": False, "max_usd": 5},
                )
                self.assertEqual(saved["config"]["timeout_s"], 120)
                with self.assertRaises(Fault) as bad_cfg:
                    core.module_save_config("experiments", {"timeout_s": 99999})
                self.assertEqual(bad_cfg.exception.status, 422)

                watched = core.cinema_mark_watched(
                    {"title": "Матрица", "year": "1999", "tmdb_id": 603, "media_type": "movie"}
                )
                self.assertEqual(watched["item"]["title"], "Матрица")
                self.assertEqual(watched["item"]["tmdb_id"], 603)
                stored = json.loads((core.cfg.data_dir / "modules/cinema/watched.json").read_text(encoding="utf-8"))
                self.assertEqual(len(stored["items"]), 1)
                self.assertEqual(stored["items"][0]["title"], "Матрица")

                with self.assertRaises(Fault) as bool_id:
                    core.cinema_mark_watched({"title": "Матрица", "tmdb_id": True})
                self.assertEqual(bool_id.exception.status, 422)

    def test_experiments_and_cinema_absence_handled_gracefully(self):
        import sys
        with tempfile.TemporaryDirectory() as d:
            # 1. Modules are completely absent from release and plugins
            core, Fault = self._make_api(Path(d), copy_plugins=())
            blocked = {
                "modules.installed.experiments": None,
                "modules.installed.experiments.module": None,
                "modules.installed.cinema": None,
                "modules.installed.cinema.module": None,
            }
            with patch.dict(sys.modules, blocked):
                with self.assertRaises(Fault) as exp_missing:
                    core.module_save_config("experiments", {"timeout_s": 60})
                self.assertEqual(exp_missing.exception.status, 404)
                self.assertEqual(exp_missing.exception.code, "not_found")

                with self.assertRaises(Fault) as cin_missing:
                    core.cinema_mark_watched({"title": "Матрица"})
                self.assertEqual(cin_missing.exception.status, 404)
                self.assertEqual(cin_missing.exception.code, "cinema_unavailable")

        with tempfile.TemporaryDirectory() as d:
            # 2. Modules are installed as plugins but disabled (not loaded)
            core, Fault = self._make_api(Path(d), copy_plugins=("experiments", "cinema"), disabled=("experiments", "cinema"))
            with self.assertRaises(Fault) as exp_disabled:
                core.module_save_config("experiments", {"timeout_s": 60})
            self.assertEqual(exp_disabled.exception.status, 409)
            self.assertEqual(exp_disabled.exception.code, "experiments_unavailable")

            with self.assertRaises(Fault) as cin_disabled:
                core.cinema_mark_watched({"title": "Матрица"})
            self.assertEqual(cin_disabled.exception.status, 404)
            self.assertEqual(cin_disabled.exception.code, "cinema_unavailable")


if __name__ == "__main__":
    unittest.main()

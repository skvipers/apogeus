"""Тесты Stage 2: ModuleAPI SDK, read-only CoreFacade (api.core), контракты, сервисы, топики и AST-проверка границ."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.gateway import Gateway
from apogeus.selfdev.improve import protected_edit_violations
from apogeus.modsystem.modcheck import check_module_boundaries, check_source_boundaries
from apogeus.modsystem import Manifest, ManifestError, ModuleAPI, Registry
from apogeus.permissions import Permissions


def _write_mod(root: Path, mid: str, *, tier: str = "custom", body: str = "def setup(api):\n    pass\n",
               core: list[str] | None = None, contracts: dict[str, list[str]] | None = None):
    d = root / mid
    d.mkdir(parents=True, exist_ok=True)
    lines = [
        f'id = "{mid}"',
        f'name = "Модуль {mid}"',
        'status = "active"',
        f'tier = "{tier}"',
        'license = "MIT"',
        'allow_fork = true',
        'hypothesis = "Тест"',
        'created = 2026-11-26',
        '',
        '[permissions]',
        'network = []',
    ]
    if core:
        lines.append("core = [" + ", ".join(f'"{c}"' for c in core) + "]")
    if contracts:
        lines.append("")
        lines.append("[contracts]")
        for k, vals in contracts.items():
            lines.append(f"{k} = [" + ", ".join(f'"{v}"' for v in vals) + "]")
    (d / "module.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (d / "module.py").write_text(body, encoding="utf-8")
    return d / "module.toml"


def _make_registry(tmp: Path, *, secrets: dict | None = None) -> tuple[Registry, Path, Path, Path]:
    rel = tmp / "release_modules"
    plugins = tmp / "home" / "plugins"
    custom = tmp / "home" / "modules"
    data = tmp / "home" / "data"
    rel.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    perms = Permissions(data / "state" / "perm.json")
    gw = Gateway(secrets or {}, {}, data / "logs" / "gateway.jsonl")
    reg = Registry(rel, data, perms, gw, None, lambda *a, **kw: None,
                   plugins_dir=plugins, custom_dir=custom)
    return reg, rel, plugins, custom


class TestModuleSDK(unittest.TestCase):
    def test_store_item_store_and_path_escape_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            reg, rel, _, _ = _make_registry(Path(d), secrets={"MY_KEY": "supersecretvalue99"})
            mf = _write_mod(rel, "demo", tier="installed")
            m = Manifest.load(mf, origin="release")
            api = ModuleAPI(m, reg)

            st = api.store("state.json", {"count": 0})
            self.assertEqual(st.load(), {"count": 0})
            st.save({"count": 7})
            self.assertEqual(st.load(), {"count": 7})

            items = api.item_store("items.json")
            self.assertEqual(items.load(), {"next": 1, "items": []})

            with self.assertRaises(ValueError):
                api.store("../escape.json", {})
            with self.assertRaises(ValueError):
                api.store(".", {})
            with self.assertRaises(ValueError):
                api.item_store("../../state/proposals.json")

            # daily/weekly state_file and job name are restricted to api.data_dir
            for bad_state in ("../escape.json", str(Path(d) / "abs_schedule.json"), "."):
                with self.assertRaises(ValueError):
                    api.daily(9, "ok", state_file=bad_state)(lambda now: None)
                with self.assertRaises(ValueError):
                    api.weekly(0, 9, "ok", state_file=bad_state)(lambda now: None)
            with self.assertRaises(ValueError):
                api.daily(9, "../escape")(lambda now: None)
            with self.assertRaises(ValueError):
                api.weekly(0, 9, "../escape")(lambda now: None)

            api.daily(9, "ok_daily", state_file="nested/daily.json")(lambda now: {"ran": True})
            api.weekly(0, 9, "ok_weekly", state_file="nested/weekly.json")(lambda now: {"ran": True})
            self.assertEqual([j.name for j in reg.jobs], ["ok_daily", "ok_weekly"])

            # mask_secrets and log
            masked = api.mask_secrets("key=supersecretvalue99 tok=sk-abcdef0123456789xyz")
            self.assertNotIn("supersecretvalue99", masked)
            self.assertNotIn("sk-abcdef0123456789xyz", masked)
            self.assertIn("[скрыто]", masked)

            api.log("checked", secret="supersecretvalue99", ok=True)
            svc = (reg.data_dir / "logs" / "service.log").read_text(encoding="utf-8")
            self.assertIn("[module.demo] checked", svc)
            self.assertNotIn("supersecretvalue99", svc)

            # child_env and run_process
            old = os.environ.get("TEST_SECRET_TOKEN")
            os.environ["TEST_SECRET_TOKEN"] = "do-not-leak"
            try:
                env = api.child_env({"CUSTOM_FLAG": "1"})
                self.assertNotIn("TEST_SECRET_TOKEN", env)
                self.assertEqual(env.get("CUSTOM_FLAG"), "1")
            finally:
                if old is None:
                    os.environ.pop("TEST_SECRET_TOKEN", None)
                else:
                    os.environ["TEST_SECRET_TOKEN"] = old

            res = api.run_process([sys.executable, "-c", "print('sdk-ok')"], timeout=15)
            self.assertTrue(res.ok)
            self.assertIn("sdk-ok", res.output)


class TestCoreFacade(unittest.TestCase):
    def test_partial_history_keeps_rows_and_reports_only_locations(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg, rel, _, _ = _make_registry(Path(tmp))
            state = reg.data_dir / "state"
            state.mkdir(exist_ok=True)
            problems = []
            reg.on_error = lambda where, text: problems.append((where, text))
            manifest = Manifest.load(_write_mod(rel, "sysm", tier="system", core=["history", "proposals"]))
            core = ModuleAPI(manifest, reg).core
            self.assertEqual(core.read_history(), [])
            self.assertEqual(core.read_proposals(), [])
            self.assertFalse(problems)
            history = state / "history.jsonl"
            history.write_bytes(b'old-bad\r\n{"id":1}\r\nprivate-marker\r\n{"text":"\xff"}\r\n{"id":2}\r\n')
            self.assertEqual(core.read_history(limit=4), [{"id": 1}, {"id": 2}])
            self.assertEqual(len(problems), 1)
            source, detail = problems.pop()
            self.assertEqual(source, "core.read")
            for value in ("history.jsonl", "строка 3: JSONDecodeError", "строка 4: UnicodeDecodeError"):
                self.assertIn(value, detail)
            self.assertNotIn("private-marker", detail)
            proposals = state / "proposals.json"
            proposals.write_text('[\nprivate-marker]', encoding="utf-8")
            self.assertEqual(core.read_proposals(), [])
            self.assertIn("JSONDecodeError, строка 2", problems[-1][1])
            self.assertNotIn("private-marker", problems[-1][1])
            proposals.unlink()
            proposals.mkdir()
            self.assertEqual(core.read_proposals(), [])
            self.assertEqual(len(problems), 2)

    def test_core_facade_gated_to_system_and_scopes(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            reg, rel, _, custom = _make_registry(tmp)
            state = reg.data_dir / "state"
            state.mkdir(parents=True, exist_ok=True)
            (state / "history.jsonl").write_text(
                json.dumps({"ts": 100, "role": "owner", "text": "привет"}) + "\n", encoding="utf-8"
            )
            (state / "proposals.json").write_text(
                json.dumps([{"id": 1, "title": "Идея", "status": "new"}]), encoding="utf-8"
            )

            # installed and custom modules do not receive api.core
            m_inst = Manifest.load(_write_mod(rel, "inst", tier="installed"), origin="release")
            with self.assertRaises(PermissionError):
                _ = ModuleAPI(m_inst, reg).core

            m_cust = Manifest.load(_write_mod(custom, "cust", tier="custom", core=["history"]), origin="custom")
            self.assertEqual(m_cust.core_permissions, [])
            with self.assertRaises(PermissionError):
                _ = ModuleAPI(m_cust, reg).core

            # system module with a restricted core permission list
            m_sys = Manifest.load(
                _write_mod(rel, "sysm", tier="system", core=["history", "proposals"]), origin="release"
            )
            api_sys = ModuleAPI(m_sys, reg)
            self.assertEqual(len(api_sys.core.read_history()), 1)
            self.assertEqual(api_sys.core.read_proposals()[0]["title"], "Идея")
            with self.assertRaises(PermissionError):
                api_sys.core.read_failures()

            # Unknown scope in manifest raises ManifestError
            with self.assertRaises(ManifestError):
                Manifest.load(_write_mod(rel, "badsys", tier="system", core=["unknown_scope"]), origin="release")

    def test_initiative_uses_core_facade(self):
        with tempfile.TemporaryDirectory() as home:
            pdir = Path(home) / "data" / "modules" / "projects"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "config.json").write_text('{"roots":[]}', encoding="utf-8")
            app = App(home, provider_kind="echo")
            out = app.registry.run_command("initiative", "")
            self.assertIsInstance(out, str)
            self.assertNotIn("упал на /initiative", out)


class TestServicesTopicsAndContracts(unittest.TestCase):
    def test_services_topics_and_contract_graph(self):
        with tempfile.TemporaryDirectory() as d:
            reg, rel, _, custom = _make_registry(Path(d))
            _write_mod(
                custom, "provider_mod", tier="custom",
                contracts={"provides": ["math.add", "math.boom"], "emits": ["alerts"]},
                body=(
                    "def setup(api):\n"
                    "    api.expose('math.add', lambda a, b: a + b)\n"
                    "    api.expose('math.boom', lambda: 1 / 0)\n"
                    "    api.command('fire', 'f')(lambda a: (api.emit('alerts', {'v': a}, 'k1'), 'sent')[1])\n"
                ),
            )
            _write_mod(
                custom, "consumer_mod", tier="custom",
                contracts={"consumes": ["math.add", "absent_svc"], "subscribes": ["alerts"]},
                body=(
                    "def setup(api):\n"
                    "    got = []\n"
                    "    @api.on('alerts')\n"
                    "    def on_alert(evt):\n"
                    "        got.append(evt)\n"
                    "    api.command('calc', 'c')(lambda a: str(api.call('math.add', 2, 3)))\n"
                    "    api.command('boom', 'b')(lambda a: str(api.call('math.boom', default='safe')))\n"
                    "    api.command('missing', 'm')(lambda a: str(api.call('absent_svc', default='none')))\n"
                    "    api.command('seen', 's')(lambda a: f'{len(got)}:{got[0][\"payload\"][\"v\"] if got else \"\"}')\n"
                    "    api.command('hassub', 'h')(lambda a: str(api.has_subscribers('alerts')))\n"
                ),
            )
            legacy_seen = []
            reg.event_handlers.append(("legacy", lambda batch: legacy_seen.extend(batch)))

            reg.load_all()
            self.assertEqual(reg.errors, [])
            self.assertEqual(reg.run_command("calc", ""), "5")
            self.assertEqual(reg.run_command("boom", ""), "safe")
            self.assertEqual(reg.run_command("missing", ""), "none")
            self.assertEqual(reg.run_command("hassub", ""), "True")

            # failure of math.boom was logged
            self.assertTrue(reg.failures_path.is_file())
            self.assertIn("math.boom", reg.failures_path.read_text(encoding="utf-8"))

            # topic dispatch handles dict payload without breaking legacy string-only handlers
            reg.run_command("fire", "42")
            reg.emit("legacy_evt", "hello", "k2", "core")
            reg.dispatch_events()
            self.assertEqual(reg.run_command("seen", ""), "1:42")
            self.assertEqual(len(legacy_seen), 1)
            self.assertEqual(legacy_seen[0][0], "legacy_evt")

            # contract_graph reports missing consumes cleanly
            graph = reg.contract_graph()
            self.assertEqual(graph["consumer_mod"]["missing"].get("consumes"), ["absent_svc"])
            self.assertEqual(graph["provider_mod"]["missing"], {})


class TestASTBoundaryValidator(unittest.TestCase):
    def test_check_source_boundaries(self):
        bad = (
            "from pathlib import Path\n"
            "import apogeus.memory\n"
            "from apogeus.jsonstore import JsonStore\n"
            "def setup(api):\n"
            "    root = api.data_dir.parent\n"
            "    repo = Path(__file__).resolve().parents[2]\n"
        )
        errs = check_source_boundaries(bad, "module.py", "custom")
        self.assertGreaterEqual(len(errs), 4)
        self.assertEqual(check_source_boundaries(bad, "module.py", "system"), [])

        good = (
            "def setup(api):\n"
            "    st = api.store('state.json', {})\n"
            "    api.command('hi', 'h')(lambda a: str(st.load()))\n"
        )
        self.assertEqual(check_source_boundaries(good, "module.py", "custom"), [])

    def test_registry_blocks_custom_module_with_boundary_violation(self):
        with tempfile.TemporaryDirectory() as d:
            reg, _, plugins, custom = _make_registry(Path(d))
            _write_mod(
                custom, "badcustom", tier="custom",
                body="from apogeus.memory import Memory\ndef setup(api):\n    pass\n",
            )
            _write_mod(
                plugins, "badplugin", tier="installed",
                body="def setup(api):\n    x = api.data_dir.parent\n",
            )
            _write_mod(
                custom, "goodcustom", tier="custom",
                body="def setup(api):\n    api.command('ok', 'ok')(lambda a: 'yes')\n",
            )
            reg.load_all()
            self.assertNotIn("badcustom", reg.manifests)
            self.assertNotIn("badplugin", reg.manifests)
            self.assertIn("goodcustom", reg.manifests)
            self.assertTrue(any("badcustom" in e and "нарушены границы" in e for e in reg.errors))
            self.assertTrue(any("badplugin" in e and "нарушены границы" in e for e in reg.errors))

    def test_improver_blocks_boundary_violation_in_custom_module(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            _write_mod(
                repo / "modules", "mycustom", tier="custom",
                body="import apogeus.config\ndef setup(api):\n    pass\n",
            )
            # Under release/, Manifest.load forces tier='installed' (custom lives in <home>/modules),
            # while check_module_boundaries catches AST violations at any path:
            self.assertTrue(check_module_boundaries(repo / "modules" / "mycustom", "custom"))
            v = protected_edit_violations(repo, ["modules/mycustom/module.py"])
            self.assertTrue(v)


class TestInitiativeSignals(unittest.TestCase):
    def _home_with_config(self, tmp: str, toml_text: str = "") -> Path:
        home = Path(tmp)
        pdir = home / "data" / "modules" / "projects"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "config.json").write_text('{"roots":[]}', encoding="utf-8")
        if toml_text:
            cdir = home / "config"
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / "apogeus.toml").write_text(toml_text, encoding="utf-8")
        return home

    def test_custom_module_signal_flows_into_initiative(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home_with_config(tmp)
            _write_mod(
                home / "modules", "watcher", tier="custom",
                contracts={"emits": ["initiative.signal"]},
                body=(
                    "def setup(api):\n"
                    "    @api.command('ping_init', 'p')\n"
                    "    def ping(args):\n"
                    "        ok = api.signal('alert', f'Важно: {args}', key='watcher:1', weight=2.5, ttl_h=12)\n"
                    "        return 'queued' if ok else 'dropped'\n"
                ),
            )
            app = App(home, provider_kind="echo")
            self.assertEqual(app.registry.errors, [])
            self.assertEqual(app.registry.run_command("ping_init", "тест"), "queued")
            app.registry.dispatch_events()

            st_path = home / "data" / "modules" / "initiative" / "state.json"
            state = json.loads(st_path.read_text(encoding="utf-8"))
            self.assertEqual(len(state["pending"]), 1)
            item = state["pending"][0]
            self.assertEqual(item["key"], "watcher:1")
            self.assertEqual(item["cat"], "alert")
            self.assertEqual(item["source"], "watcher")
            self.assertEqual(item["weight"], 2.5)
            self.assertEqual(item["ttl_h"], 12.0)

            # Duplicate signal with the same key is not added twice
            self.assertEqual(app.registry.run_command("ping_init", "дубль"), "queued")
            app.registry.dispatch_events()
            state2 = json.loads(st_path.read_text(encoding="utf-8"))
            self.assertEqual(len(state2["pending"]), 1)

    def test_signal_drops_cleanly_when_initiative_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home_with_config(tmp, '[modules]\ndisabled = ["initiative"]\n')
            _write_mod(
                home / "modules", "watcher", tier="custom",
                body=(
                    "def setup(api):\n"
                    "    api.command('ping_init', 'p')(lambda a: str(api.signal('news', 'привет', key='w:1')))\n"
                ),
            )
            app = App(home, provider_kind="echo")
            self.assertNotIn("initiative", app.registry.manifests)
            self.assertEqual(app.registry.run_command("ping_init", ""), "False")

    def test_initiative_degrades_when_system_disabled_and_no_core_hardcode(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self._home_with_config(tmp, '[modules]\ndisabled = ["system"]\n')
            app = App(home, provider_kind="echo")
            self.assertNotIn("system", app.registry.manifests)
            self.assertIn("initiative", app.registry.manifests)
            graph = app.registry.contract_graph()
            self.assertIn("system.disk_usage", graph["initiative"]["missing"].get("consumes", []))
            # apogeus/app.py has no hardcoded INITIATIVE_NAME constant
            app_src = (Path(__file__).resolve().parent.parent / "apogeus" / "app.py").read_text(encoding="utf-8")
            self.assertNotIn("INITIATIVE_NAME", app_src)


class TestFailedRegistrationRollback(unittest.TestCase):
    def test_failed_setup_rolls_back_all_registry_state_and_gateway(self):
        with tempfile.TemporaryDirectory() as d:
            reg, _, _, custom = _make_registry(Path(d))
            _write_mod(
                custom, "a_base", tier="custom",
                body=(
                    "def setup(api):\n"
                    "    api.command('basecmd', 'b')(lambda a: 'base')\n"
                    "    api.provide('shared_prov', lambda: 'base')\n"
                    "    api.offer_label('shared_offer', lambda a: 'base')\n"
                ),
            )
            bad_mf = _write_mod(
                custom, "b_broken", tier="custom",
                body=(
                    "def setup(api):\n"
                    "    api.command('leak_cmd', 'l')(lambda a: 'leak')\n"
                    "    api.tool('leak_tool', 'l')(lambda a: 'leak')\n"
                    "    api.every(60, 'leak_job')(lambda: None)\n"
                    "    api.daily(9, 'leak_daily', state_file='d.json')(lambda now: None)\n"
                    "    api.context(lambda q: 'leak')\n"
                    "    api.directive('leak_dir', r'^@leak (.*)$')(lambda m: None)\n"
                    "    api.expose('leak.svc', lambda: 'leak')\n"
                    "    api.provide('leak_prov', lambda: 'leak')\n"
                    "    api.provide('shared_prov', lambda: 'overwritten')\n"
                    "    api.offer_label('leak_offer', lambda a: 'leak')\n"
                    "    api.offer_label('shared_offer', lambda a: 'overwritten')\n"
                    "    api.on_owner(lambda t: None)\n"
                    "    api.on_reaction(lambda e, t: None)\n"
                    "    api.on_event(lambda b: None)\n"
                    "    api.on('alerts')(lambda evt: None)\n"
                    "    api.emit('alerts', 'boom', 'k')\n"
                    "    raise RuntimeError('setup boom')\n"
                ),
            )
            bad_mf.write_text(
                bad_mf.read_text(encoding="utf-8").replace("network = []", 'network = ["example.com"]'),
                encoding="utf-8",
            )

            reg.load_all()
            self.assertIn("a_base", reg.manifests)
            self.assertNotIn("b_broken", reg.manifests)
            self.assertTrue(any("b_broken" in e and "setup boom" in e for e in reg.errors))

            self.assertEqual(set(reg.commands), {"basecmd"})
            self.assertEqual(reg.tools, {})
            self.assertEqual(reg.jobs, [])
            self.assertEqual(reg.contexts, [])
            self.assertEqual(reg.directives, {})
            self.assertEqual(reg.services, {})
            self.assertEqual(reg.owner_hooks, [])
            self.assertEqual(reg.reaction_hooks, [])
            self.assertEqual(reg.event_handlers, [])
            self.assertEqual(reg.topic_handlers, {})
            self.assertEqual(reg.events, [])
            self.assertEqual(set(reg.providers), {"shared_prov"})
            self.assertEqual(reg.providers["shared_prov"](), "base")
            self.assertEqual(set(reg.offer_labels), {"shared_offer"})
            self.assertEqual(reg.offer_labels["shared_offer"]("x"), "base")
            self.assertNotIn("module.b_broken", reg.gateway._allow)

    def test_reserved_command_clash_rolls_back_all_registrations(self):
        with tempfile.TemporaryDirectory() as d:
            reg, _, _, custom = _make_registry(Path(d))
            _write_mod(
                custom, "clashing", tier="custom",
                body=(
                    "def setup(api):\n"
                    "    api.command('safe_cmd', 's')(lambda a: 'ok')\n"
                    "    api.tool('safe_tool', 't')(lambda a: 'ok')\n"
                    "    api.expose('safe.svc', lambda: 'ok')\n"
                    "    api.every(60, 'safe_job')(lambda: None)\n"
                    "    api.command('help', 'h')(lambda a: 'hijack')\n"
                ),
            )
            reg.load_all(reserved={"help"})
            self.assertNotIn("clashing", reg.manifests)
            self.assertEqual(reg.commands, {})
            self.assertEqual(reg.tools, {})
            self.assertEqual(reg.services, {})
            self.assertEqual(reg.jobs, [])
            self.assertTrue(any("clashing" in e and "зарезервированы" in e for e in reg.errors))


if __name__ == "__main__":
    unittest.main()

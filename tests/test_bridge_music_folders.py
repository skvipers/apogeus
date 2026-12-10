"""Onboarding appends a verified music directory using the module's existing config."""
import asyncio
from pathlib import Path
import tempfile
import unittest

try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.core import ChannelApp
    from bridge.server import application
    HAS_BRIDGE = True
except ImportError:
    HAS_BRIDGE = False


@unittest.skipUnless(HAS_BRIDGE, "owner channel dependencies unavailable")
class MusicFolderTests(unittest.IsolatedAsyncioTestCase):
    async def test_server_path_validation_append_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            module = home / "plugins/music"
            module.mkdir(parents=True)
            (module / "module.toml").write_text(
                'id="music"\nname="Test player"\nstatus="active"\nhypothesis="test"\ncreated=2026-12-03\n',
                encoding="utf-8")
            (module / "module.py").write_text(
                'def setup(api):\n    store = api.store("config.json", {"folders": []})\n'
                '    api.provide("config:music", store.load)\n', encoding="utf-8")
            core = ChannelApp(home, provider_kind="echo")
            directory = home / "albums"
            directory.mkdir()
            existing = dict(core.registry.providers["config:music"]())
            existing.update(folders=[str(home)], player="legacy")
            core.module_save_config("music", existing)
            token = "x" * 32
            async with TestClient(TestServer(application(core, token))) as client:
                async def add(key, path):
                    task = asyncio.create_task(client.post(
                        "/api/v1/modules/music/folders", json={"path": str(path)},
                        headers={"Authorization": "Bearer " + token, "Idempotency-Key": key}))
                    async with asyncio.timeout(5):
                        while not task.done():
                            core.pump_calls()
                            await asyncio.sleep(.005)
                    return await task

                settings = await (await client.get("/api/v1/settings",
                    headers={"Authorization": "Bearer " + token})).json()
                music = next(row for row in settings["modules"] if row["id"] == "music")
                self.assertTrue(music["loaded"] and music["enabled"])
                self.assertEqual(music["config"]["folders"], [str(home)])
                self.assertEqual((await add("relative", "relative/path")).status, 422)
                self.assertEqual((await add("missing", home / "missing")).status, 422)
                first = await add("accept", directory)
                self.assertEqual(first.status, 200)
                self.assertEqual((await first.json())["folder"], str(directory))
                self.assertEqual((await add("again", directory)).status, 200)
                config = core.registry.providers["config:music"]()
                self.assertEqual(config["folders"], [str(home), str(directory)])
                self.assertEqual(config["player"], "legacy")
                directory.rmdir()
                self.assertEqual((await add("accept", directory)).status, 200)
                core.module_set_enabled("music", False)
                self.assertEqual((await add("disabled", home)).status, 409)


    def test_manifest_declares_simple_config_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            module = home / "plugins/bootstrap"
            module.mkdir(parents=True)
            (module / "module.toml").write_text(
                'id="bootstrap"\nname="Example"\nstatus="active"\nhypothesis="test"\ncreated=2026-12-03\n'
                '[onboarding]\nfields=["label","limit","flag","nested"]\n'
                '[config_descriptions]\nlimit="Количество"\n', encoding="utf-8")
            (module / "module.py").write_text(
                'def setup(api):\n    store = api.store("config.json", '
                '{"label":"welcome","limit":4,"flag":False,"nested":[],"unchanged":12})\n'
                '    api.provide("config:bootstrap", store.load)\n', encoding="utf-8")
            core = ChannelApp(home, provider_kind="echo")
            row = next(m for m in core._module_details() if m["id"] == "bootstrap")
            self.assertTrue(row["loaded"] and row["enabled"])
            self.assertEqual(row["onboarding_fields"], ["label", "limit", "flag"])
            self.assertEqual(row["config_descriptions"]["limit"], "Количество")
            from bridge.store import Fault
            for changes in ({"unchanged": 0}, {"limit": False}):
                with self.assertRaises(Fault):
                    core.module_save_onboarding("bootstrap", changes)
            core.module_save_onboarding("bootstrap", {"limit": 2})
            config = core.registry.providers["config:bootstrap"]()
            self.assertEqual((config["limit"], config["unchanged"]), (2, 12))

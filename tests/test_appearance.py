import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from tests.test_bridge_channel import _HAS_AIOHTTP


@unittest.skipUnless(_HAS_AIOHTTP, "aiohttp not installed")
class ThemePreviewTest(unittest.IsolatedAsyncioTestCase):
    async def test_presets_respect_existing_active_custom_theme(self):
        from bridge.core import ChannelApp
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "data/modules/appearance/themes.json"
            path.parent.mkdir(parents=True)
            custom = {"name": "Хвоя", "light": {"seed": "#228855"}, "dark": {"seed": "#113322"}}
            before = json.dumps({"active": "Хвоя", "themes": {"Хвоя": custom}})
            path.write_text(before, encoding="utf-8")
            core = ChannelApp(home, provider_kind="echo")
            try:
                themes = core.registry.providers["appearance_themes"]
                catalog = themes()
                self.assertEqual(catalog["active"], custom)
                self.assertEqual(catalog["themes"]["Хвоя"], custom)
                self.assertEqual(path.read_text(encoding="utf-8"), before)
                export = core.assistant.handle_full("/theme export Хвоя")
                self.assertEqual(len(export.files), 1)
                self.assertEqual(json.loads(export.files[0].data), custom)
                self.assertEqual(path.read_text(encoding="utf-8"), before)
                imported = core.assistant.handle("/theme import " + export.files[0].data.decode())
                self.assertIn("Хвоя 2", imported)
                self.assertEqual(themes()["themes"]["Хвоя 2"], dict(custom, name="Хвоя 2"))
                self.assertEqual(themes()["active"], custom)
                for name in catalog["names"]:
                    self.assertEqual(themes(name)["active"]["name"], name)
            finally:
                if core.memory._db:
                    core.memory._db.close()

    async def test_generate_review_then_apply(self):
        from aiohttp.test_utils import TestClient, TestServer
        from bridge.core import ChannelApp
        from bridge.server import application

        with tempfile.TemporaryDirectory() as home:
            token = "test-only" * 5
            core = ChannelApp(home, provider_kind="echo")
            spec = {"name": "Мята", "light": {"seed": "#397764"}, "dark": {"seed": "#86C9AE"}}
            model = core.assistant.complete_model = Mock(return_value=Mock(text=json.dumps(spec)))
            try:
                async with TestClient(TestServer(application(core, token))) as http:
                    path = "/api/v1/appearance/themes"
                    headers = {"Authorization": "Bearer " + token}
                    wish = {"wish": "Мятная тема"}
                    async def generate(key, expected=200):
                        response = await http.post(path + "/generate", json=wish,
                                                   headers={**headers, "Idempotency-Key": key})
                        self.assertEqual(response.status, expected)
                        return await response.json()

                    self.assertEqual((await generate("draft"))["theme"], spec)
                    self.assertEqual((await generate("draft"))["theme"], spec)
                    model.assert_called_once()
                    self.assertEqual(model.call_args.args[1], wish["wish"])
                    self.assertEqual(model.call_args.kwargs["role"], "dialog")
                    catalog = await (await http.get(path, headers=headers)).json()
                    self.assertEqual(catalog["active"], {})
                    self.assertEqual(catalog["themes"]["Мята"], spec)
                    self.assertEqual(catalog["themes"]["Domestic"]["mode"], "light")
                    self.assertEqual(catalog["themes"]["Midnight"]["mode"], "dark")
                    applied = await http.put(path, headers={**headers, "Idempotency-Key": "select"},
                                             json={"name": "Мята"})
                    self.assertEqual((await applied.json())["active"], spec)
                    self.assertEqual((await generate("duplicate-name"))["theme"]["name"], "Мята 2")
                    model.return_value.text = '@app_theme {"action":"apply"}'
                    self.assertEqual((await generate("bad", 422))["error"]["code"], "invalid_theme")
                    model.return_value.text = json.dumps(dict(spec, light={"seed": "url(file)"}))
                    await generate("bad-color", 422)
                    catalog = await (await http.get(path, headers=headers)).json()
                    self.assertEqual(catalog["active"], spec)
                    self.assertEqual(set(catalog["names"]), {"Domestic", "Midnight", "Мята", "Мята 2"})
            finally:
                if core.memory._db:
                    core.memory._db.close()

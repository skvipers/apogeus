import importlib.util
import tempfile
import unittest
from pathlib import Path

from apogeus.modsystem.modcheck import check_module_boundaries
from apogeus.modsystem import CardText, Manifest

MOD_DIR = Path(__file__).resolve().parent.parent / "modules" / "installed" / "newspaper"


def load_newspaper():
    spec = importlib.util.spec_from_file_location("test_newspaper_mod", MOD_DIR / "module.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeApi:
    def __init__(self, data_dir: Path, ui_language: str = "ru"):
        self.data_dir = data_dir
        self.ui_language = ui_language
        self.commands = {}
        self.directives = {}
        self.providers = {}

    def provide(self, key, fn):
        self.providers[key] = fn

    def command(self, name, help_text):
        def deco(fn):
            self.commands[name] = (fn, help_text)
            return fn
        return deco

    def directive(self, name, pattern, prompt, **kwargs):
        def deco(fn):
            self.directives[name] = (fn, pattern, prompt, kwargs)
            return fn
        return deco

    def card(self, text, name, svg):
        return CardText(text, name, svg)


class NewspaperTests(unittest.TestCase):
    def test_manifest_and_boundaries(self):
        m = Manifest.load(MOD_DIR / "module.toml")
        self.assertEqual(m.id, "newspaper")
        self.assertEqual(m.status, "active")
        self.assertEqual(m.tier, "installed")
        self.assertEqual(check_module_boundaries(MOD_DIR, m.tier), [])

    def test_settings_and_directive(self):
        mod = load_newspaper()
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeApi(Path(tmp))
            mod.setup(api)
            cmd = api.commands["newspaper"][0]
            self.assertIn("Apogeus Times", cmd(""))
            self.assertIn("Вечерний Тбилиси", cmd("title Вечерний Тбилиси"))
            self.assertIn("выключен", cmd("bw off"))

            cfg = api.providers["config:newspaper"]()
            self.assertEqual(cfg["title"], "Вечерний Тбилиси")
            self.assertFalse(cfg["grayscale_photos"])

            directive = api.directives["newspaper"][0]
            res = directive([
                "Главная новость | Короткий лид | https://example.com/news/1 | https://example.com/photo.jpg",
                "Вторая новость | Детали второй новости | Хабр",
            ])
            self.assertIsInstance(res, CardText)
            self.assertEqual(res.card_name, "newspaper.svg")
            self.assertIn("Вечерний Тбилиси", res.card_svg)
            self.assertEqual(len(res.rich_cards), 1)
            card = res.rich_cards[0]
            self.assertEqual(card["type"], "newspaper")
            self.assertEqual(card["title"], "Вечерний Тбилиси")
            self.assertFalse(card["grayscale_photos"])
            self.assertEqual(card["issue_number"], 1)
            self.assertEqual(len(card["articles"]), 2)
            self.assertEqual(card["articles"][0]["image_url"], "https://example.com/photo.jpg")
            self.assertEqual(card["articles"][0]["url"], "https://example.com/news/1")
            self.assertEqual(card["articles"][1]["source"], "Хабр")
            self.assertEqual(card["subtitle_key"], "personal_digest")
            self.assertRegex(card["date_iso"], r"^\d{4}-\d{2}-\d{2}$")

            # Custom subtitle clears subtitle_key on re-render.
            cmd("subtitle Моя личная газета")
            res_again = cmd("")
            self.assertIsInstance(res_again, CardText)
            card_again = res_again.rich_cards[0]
            self.assertEqual(card_again["subtitle"], "Моя личная газета")
            self.assertNotIn("subtitle_key", card_again)

    def test_demo_issue_has_locale_neutral_keys(self):
        mod = load_newspaper()
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeApi(Path(tmp))
            mod.setup(api)
            cmd = api.commands["newspaper"][0]

            res = cmd("demo")
            self.assertIsInstance(res, CardText)
            card = res.rich_cards[0]
            self.assertTrue(card["is_demo"])
            self.assertEqual(card["subtitle_key"], "personal_digest")
            self.assertRegex(card["date_iso"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertEqual(
                [a["template_id"] for a in card["articles"]],
                ["demo_intro", "demo_settings", "demo_howto"],
            )
            self.assertEqual(
                [a["source_key"] for a in card["articles"]],
                ["editorial", "guide", "tip"],
            )

    def test_english_ui_language_for_demo_summary_svg_and_user_content(self):
        mod = load_newspaper()
        with tempfile.TemporaryDirectory() as tmp:
            api = _FakeApi(Path(tmp), ui_language="en")
            mod.setup(api)
            cmd = api.commands["newspaper"][0]

            # Empty state in English
            empty_msg = cmd("")
            self.assertIn("No issues yet", empty_msg)
            self.assertIn("B&W photos: on", empty_msg)

            # Demo in English localizes plain summary and SVG while preserving canonical rich card
            demo_res = cmd("demo")
            self.assertIsInstance(demo_res, CardText)
            self.assertIn("Apogeus Times · Issue 1", demo_res)
            self.assertIn("Apogeus can now lay out a personal newspaper [Editorial]", demo_res)
            self.assertNotIn("Выпуск", demo_res)
            self.assertIn("ISSUE 1", demo_res.card_svg)
            self.assertIn("PERSONAL EDITION", demo_res.card_svg)
            self.assertIn("Personal news", demo_res.card_svg)
            self.assertNotIn("ВЫП.", demo_res.card_svg)
            self.assertNotIn("ЛИЧНОЕ ИЗДАНИЕ", demo_res.card_svg)
            # Canonical rich card retains structured keys for dynamic re-rendering
            card = demo_res.rich_cards[0]
            self.assertTrue(card["is_demo"])
            self.assertEqual(card["subtitle_key"], "personal_digest")
            self.assertEqual(card["articles"][0]["template_id"], "demo_intro")

            # Custom title/subtitle and user-supplied articles are NOT translated
            self.assertIn("Newspaper title changed", cmd("title Вечерний Тбилиси"))
            self.assertIn("Newspaper subtitle", cmd("subtitle Новости района"))
            self.assertIn("turned off", cmd("bw off"))

            directive = api.directives["newspaper"][0]
            user_res = directive([
                "Главная новость | Подробный текст статьи | Хабр",
            ])
            self.assertIn("Вечерний Тбилиси · Issue 2", user_res)
            self.assertIn("Главная новость [Хабр]", user_res)
            self.assertIn("Вечерний Тбилиси", user_res.card_svg)
            self.assertIn("Новости района", user_res.card_svg)
            self.assertIn("ISSUE 2", user_res.card_svg)
            self.assertIn("PERSONAL EDITION", user_res.card_svg)


if __name__ == "__main__":
    unittest.main()

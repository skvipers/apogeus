"""Two historical one-file feature increments. Keep check_source private during inference."""

CASES = [
    {
        "id": "postcard_theme",
        "base": "754e1d6766be6abf298c2af18bdf4d046044d362",
        "fixed": "2b9cde40fbb1700d589b81bedae3a3e7075ee1bf",
        "target": "modules/installed/atmosphere/module.py",
        "task": (
            "Extend the existing @postcard directive with an optional leading theme token. The supported "
            "tokens are [neutral], [birthday] and [new_year], case-sensitive and separated from the body "
            "by whitespace. Expose all three choices in the directive's model-facing help. For a known "
            "token, omit it from the card's text. Without a known standalone token, keep the full text "
            "and use neutral. Include the theme name without brackets in the rich card's theme field. "
            "Preserve the existing card type, matching text fallback and 1200-character body limit. "
            "A recognized token without a message produces no card."
        ),
        "skill_id": "directive-rendering",
        "skill_body": (
            "Trace the registered directive from match collection through the handler to both text and "
            "structured output. Check old messages alongside new syntax. Exercise boundaries where "
            "markup can also be literal user text."
        ),
        "check_source": '''import re
import runpy
import unittest
from unittest.mock import Mock


class PostcardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directives = {}
        api = Mock()
        def register(name, pattern, help_text, **opts):
            def decorate(handler):
                directives[name] = (re.compile(pattern, re.M), handler, help_text)
                return handler
            return decorate
        api.directive.side_effect = register
        runpy.run_path("modules/installed/atmosphere/module.py")["setup"](api)
        cls.directive = directives["postcard"]

    def check(self, raw, expected, theme):
        pattern, handler, _ = self.directive
        matches = pattern.findall("@postcard " + raw)
        card = handler(matches) if matches else None
        if expected is None:
            self.assertIsNone(card)
            return
        self.assertIsNotNone(card)
        self.assertEqual(str(card), expected)
        self.assertEqual(card.rich_cards, [{"type":"greeting_postcard", "text":expected, "theme":theme}])

    def test_explicit_and_default(self):
        for token in ("neutral", "birthday", "new_year"):
            self.check("[" + token + "]  Хорошего дня!", "Хорошего дня!", token)
        self.check("В полдень", "В полдень", "neutral")

    def test_literals(self):
        for body in ("[holiday] привет", "[BIRTHDAY] привет", "[birthday]буква", "Внутри [new_year]"):
            self.check(body, body, "neutral")

    def test_only_metadata(self):
        self.check("[new_year]", None, None)

    def test_body_length(self):
        body = "б" * 1199 + "🌿" + "!"
        self.check("[birthday]\\t" + body, body[:1200], "birthday")

    def test_help(self):
        for name in ("neutral", "birthday", "new_year"):
            self.assertIn(name, self.directive[2])

unittest.main()
''',
    },
    {
        "id": "style_directness",
        "base": "f75a95d6cbe60d00938d26ab4a568e13b738c2d3",
        "fixed": "0a4cfb31642445969ab338d617cabe1d30e5fb4e",
        "target": "apogeus/personality.py",
        "task": (
            "Support the directness style preference in the existing Personality class. Accept the levels "
            "0, 1, 2 through its normal validation and persistence APIs. Render a separate '- Прямота: ' "
            "line of human-readable instructions in the style section of system_prompt. For level 0 the "
            "operator wants soft feedback (use the word «мягко»), for 1 straightforward but tactful "
            "feedback («тактично»), for 2 stating conclusions immediately («сразу»). Legacy styles "
            "without a level use 1. In a style preview, a supplied draft level wins; if omitted in a "
            "draft, use the saved effective level. Previewing a style must not save it. Preserve all "
            "other style settings and validate a batch of changes before committing any of it."
        ),
        "skill_id": "preferences-and-previews",
        "skill_body": (
            "Map every preference consumer and keep its normalization consistent across persistence "
            "and presentation. Consider saved state made by earlier versions and compare the results "
            "from ordinary interaction with those from a preview. Test invalid mixed updates and "
            "reuse the existing storage and validation methods."
        ),
        "check_source": '''import json
import tempfile
import unittest
from pathlib import Path
from apogeus.personality import Personality

class DirectnessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.release = root / "release"
        self.release.mkdir()
        self.home = root / "data"
        (self.release / "style.toml").write_text('address="ты"\\nhumor=1\\nverbosity=0\\n', encoding="utf-8")
        self.subject = Personality(self.release, self.home)

    def assert_tone(self, level, draft=None):
        prompt = self.subject.system_prompt(draft_style=draft)
        rules = [s for s in prompt.splitlines() if s.startswith("- Прямота: ")]
        self.assertEqual(len(rules), 1)
        self.assertIn(("мягко", "тактично", "сразу")[level], rules[0].lower())

    def test_old_profile(self):
        self.assert_tone(1)
        self.assertFalse(self.subject.style_path.exists())

    def test_allowed_and_persisted(self):
        for level in (2, 0, 1):
            self.assertEqual(self.subject.set_knob("directness", str(level)), str(level))
            self.assertEqual(Personality(self.release, self.home).style()["directness"], level)
            self.assert_tone(level)

    def test_preview_inheritance(self):
        self.subject.set_knobs({"address":"вы", "directness":2})
        before = self.subject.style_path.read_bytes()
        draft = {"address":"ты", "humor":0, "verbosity":2}
        self.assert_tone(2, draft)
        self.assert_tone(0, {**draft, "directness":0})
        self.assertEqual(self.subject.style_path.read_bytes(), before)
        self.assertEqual(self.subject.style()["address"], "вы")

    def test_mixed_update_atomic(self):
        self.subject.set_knob("directness", "1")
        before = self.subject.style_path.read_bytes()
        for raw in ("-1","3","many"):
            with self.assertRaises(ValueError):
                self.subject.set_knobs({"address":"вы", "directness":raw})
            self.assertEqual(self.subject.style_path.read_bytes(), before)

unittest.main()
''',
    },
]

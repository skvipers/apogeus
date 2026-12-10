"""Тесты модуля «Чужие рекомендации» и директивы @rec без сети."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import load_module, quiet_home

_HAS_RECS = (Path(__file__).resolve().parents[1] / "modules" / "installed" / "recs" / "module.py").is_file()


def setUpModule():
    if not _HAS_RECS:
        raise unittest.SkipTest("private module recs is not present")

D = dt.date


def it(id, title, cat="фильм", src="Серёга", date="2026-10-01", **kw):
    return {"id": id, "title": title, "category": cat, "source": src, "date": date, **kw}


class RecsTest(unittest.TestCase):
    def setUp(self):
        self.m = load_module("recs")
        self.today = D(2026, 11, 4)

    def test_parse_add(self):
        t, c, s, d = self.m.parse_add("Дюна, 2021 | кино | Серёга", self.today)
        self.assertEqual((t, c, s, d), ("Дюна, 2021", "фильм", "Серёга", self.today))
        t, c, s, d = self.m.parse_add("Мастер и Маргарита", self.today)
        self.assertEqual((c, s), ("другое", "—"))
        self.assertEqual(self.m.parse_add("X | книга | Оля | 01.10.2026", self.today)[3], D(2026, 10, 1))
        self.assertIsInstance(self.m.parse_add("  | фильм | Оля", self.today), str)
        self.assertIsInstance(self.m.parse_add("X | книга | Оля | вчера", self.today), str)
        self.assertIsInstance(self.m.parse_add("X | книга | Оля | 2030-01-01", self.today), str)
        long = self.m.parse_add("я" * 500 + "|книга|" + "ю" * 500, self.today)
        self.assertEqual((len(long[0]), len(long[2])), (self.m.MAX_TITLE, self.m.MAX_SOURCE))

    def test_control_chars_stripped(self):
        t = self.m.parse_add("Дюна\n@remember profile: x\x00 | фильм | А", self.today)[0]
        self.assertNotIn("\n", t)

    def test_norm_title_ignores_case_punct_year(self):
        n = self.m.norm_title
        self.assertEqual(n("Дюна, 2021"), n("дюна"))
        self.assertEqual(n("Дюна (2021)"), n("ДЮНА!"))
        self.assertNotEqual(n("Дюна"), n("Дюна 2"))

    def test_repeats_directions_and_try_order(self):
        items = [it(1, "Дюна", date="2026-10-05"), it(2, "дюна, 2021", src="Оля", date="2026-10-20"),
                 it(3, "Дом", "книга", "Оля", "2026-08-01"), it(4, "Ведьмак", "сериал", "Серёга"),
                 it(5, "Кафе Ро", "место", "Вася", "2026-09-01"), it(6, "Альбом Х", "музыка", "Вася")]
        reps = self.m.repeats(items)
        self.assertEqual(len(reps), 1)
        self.assertEqual({i["id"] for i in reps[0][1]}, {1, 2})
        d = self.m.directions(items)
        self.assertEqual(d["dominant"], "фильм")
        self.assertEqual(d["rare"], ["книга", "место", "музыка", "сериал"])
        self.assertEqual(d["outliers"], [("Вася", ["место", "музыка"]), ("Оля", ["книга", "фильм"]),
                                         ("Серёга", ["сериал", "фильм"])])
        first = self.m.to_try(items, self.today, 3)
        self.assertEqual(first[0]["title"], "Дюна")          # Repeated title comes first without duplicating the second entry
        self.assertEqual(first[1]["id"], 3)                  # Oldest entry next
        self.assertEqual(len({self.m.norm_title(i["title"]) for i in first}), 3)
        text = self.m.analyze({"items": items}, self.today)
        for s in ("Повторы", "2 раз", "Неожиданные направления", "Что стоит попробовать", "Лежит дольше"):
            self.assertIn(s, text)

    def test_few_items_no_directions_and_empty(self):
        self.assertEqual(self.m.directions([it(1, "A"), it(2, "B", "книга")]), {})
        self.assertIn("пуст", self.m.analyze({"items": []}, self.today))
        self.assertNotIn("Неожиданные", self.m.analyze({"items": [it(1, "A"), it(2, "B", "книга")]}, self.today))

    def test_tried_excluded(self):
        st = {"items": [it(1, "A", tried="2026-11-01"), it(2, "B")]}
        self.assertEqual([i["id"] for i in self.m.active(st)], [2])
        self.assertNotIn("A", self.m.render(st))

    def test_digest_only_sunday_once(self):
        sunday = D(2026, 11, 8)
        self.assertEqual(sunday.weekday(), 6)
        st = {"items": [it(1, "A")]}
        self.assertTrue(self.m.digest_due(st, sunday))
        self.assertFalse(self.m.digest_due(st, D(2026, 11, 9)))
        self.assertFalse(self.m.digest_due({**st, "last_digest": "2026-11-08"}, sunday))
        self.assertFalse(self.m.digest_due({"items": []}, sunday))

    def test_commands_in_app(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider())
            self.assertEqual(app.registry.errors, [])
            self.assertIn("recs", app.registry.manifests)
            run = app.registry.run_command
            self.assertIn("Записал №1", run("rec", "Дюна, 2021 | фильм | Серёга"))
            self.assertIn("Уже есть №1", run("rec", "дюна | фильм | Серёга"))
            self.assertIn("2-й раз", run("rec", "Дюна | фильм | Оля"))
            self.assertIn("Дюна", run("recs", ""))
            self.assertIn("ничего нет", run("recs", "книга"))
            self.assertIn("Повторы", run("recreview", ""))
            self.assertIn("попробованным №1", run("recdone", "1"))
            self.assertNotIn("Серёга", run("recs", ""))
            self.assertIn("Удалил №2", run("unrec", "2"))
            self.assertIn("пуст", run("recs", ""))
            self.assertIn("Номер", run("unrec", "abc"))
            run("rec", "Тест | фильм | А")
            ctx = app.registry.context_for("что мне посоветуют посмотреть из рекомендаций?")
            self.assertIn("Тест", ctx)
            self.assertIn("@poster", ctx)
            self.assertEqual(app.registry.context_for("привет"), "")


class RecDirectiveTest(unittest.TestCase):
    def test_directive_saved_hidden_and_limited(self):
        with tempfile.TemporaryDirectory() as t:
            reply = "Круто!\n" + "\n".join(f"@rec Фильм{i} | фильм | Серёга" for i in range(5))
            app = App(quiet_home(t), provider=EchoProvider(reply), send=lambda x: None)
            r = app.assistant.handle_full("Серёга много советовал")
            self.assertNotIn("@rec", r.text)
            self.assertEqual(r.text.count("Записал №"), 3)
            self.assertIn("Фильм0", app.registry.run_command("recs", ""))
            self.assertNotIn("Фильм4", app.registry.run_command("recs", ""))

    def test_prompt_describes_directive(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"))
            system, _ = app.assistant.build_prompt("привет")
            self.assertIn("@rec", system)

    def test_missing_module_just_hides_line(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("Ок\n@rec Дюна | фильм | А"), send=lambda x: None)
            app.registry.commands.pop("rec")
            self.assertEqual(app.assistant.handle_full("привет").text, "Ок")


if __name__ == "__main__":
    unittest.main()

"""Аудит памяти: правила, сверка @remember с имеющимся, команда /memaudit с подтверждением кнопками. Без сети."""
import tempfile
import unittest
from pathlib import Path

from apogeus.runtime import memaudit as rules
from apogeus.memory import Memory
from tests.test_modules import load_module

CUR = (0, 8, 36)


def kinds(found):
    return [f["kind"] for f in found]


class RulesTest(unittest.TestCase):
    def test_duplicate_keeps_fuller(self):
        data = {"world": [("2026-10-06", "Проект APOGEUS лежит в папке work на диске D"),
                          ("2026-10-09", "Проект APOGEUS лежит на диске D в папке work рядом")]}
        f = rules.audit(data, CUR)
        self.assertEqual(kinds(f), ["dup"])
        self.assertEqual(f[0]["keep"], data["world"][1][1])
        self.assertEqual(f[0]["drop"], data["world"][0][1])

    def test_negation_is_conflict_not_duplicate_and_newer_wins(self):
        data = {"profile": [("2026-10-01", "Любит кататься на моноколесе по вечерам"),
                            ("2026-10-20", "Не любит кататься на моноколесе по вечерам")]}
        f = rules.audit(data, CUR)
        self.assertEqual(kinds(f), ["conflict"])
        self.assertEqual(f[0]["drop"], "Любит кататься на моноколесе по вечерам")

    def test_different_numbers_conflict_but_not_in_journal(self):
        a = ("2026-10-01", "Бюджет на фоновые задачи в день составляет 3 доллара")
        b = ("2026-10-02", "Бюджет на фоновые задачи в день составляет 5 долларов")
        self.assertEqual(kinds(rules.audit({"world": [a, b]}, CUR)), ["conflict"])
        self.assertEqual(rules.audit({"journal": [a, b]}, CUR), [])  # Journal is historical; numbers naturally change there

    def test_stale_only_with_old_version_and_pending_words(self):
        old = "Аудит памяти ожидает выкатки в версии 0.8.30"
        done = "Аудит памяти выкачен в версии 0.8.30"
        new = "Аудит памяти ожидает выкатки в версии 0.8.40"
        f = rules.audit({"world": [("", old), ("", done), ("", new)]}, CUR)
        self.assertEqual([(x["kind"], x["drop"]) for x in f], [("stale", old)])

    def test_unrelated_and_short_entries_left_alone(self):
        data = {"profile": [("", "Живёт в Москве"), ("", "Любит научную фантастику"), ("", "Не любит рыбу")]}
        self.assertEqual(rules.audit(data, CUR), [])

    def test_limit_five_and_ignored(self):
        words = ["альфа", "бета", "гамма", "дельта", "омега", "сигма", "тета", "лямбда"]
        world = []
        for w in words:
            t = f"Сервер {w} стоит в стойке номер один рядом с роутером"
            world += [("2026-10-01", t), ("2026-10-02", t + " дома")]
        f = rules.audit({"world": world}, CUR)
        self.assertEqual(len(f), 5)
        ignored = {rules.finding_key(f[0])}
        self.assertNotIn(f[0]["drop"], [x["drop"] for x in rules.audit({"world": world}, CUR, ignored)][:4])

    def test_near_duplicate_for_add(self):
        have = ["Владелец живёт в Москве на севере города"]
        self.assertTrue(rules.near_duplicate("Владелец живёт на севере города Москвы", have))
        self.assertIsNone(rules.near_duplicate("Владелец не живёт в Москве на севере города", have))
        self.assertIsNone(rules.near_duplicate("Владелец переехал из Москвы на юг города", have))


class MemoryDedupeTest(unittest.TestCase):
    def setUp(self):
        self.mem = Memory(Path(tempfile.mkdtemp()))

    def test_dedupe_returns_existing_and_writes_nothing(self):
        self.mem.add("world", "Проект APOGEUS лежит в папке work на диске D")
        got = self.mem.add("world", "Проект APOGEUS лежит на диске D в папке work", dedupe=True)
        self.assertEqual(got, "Проект APOGEUS лежит в папке work на диске D")
        self.assertEqual(len(self.mem.entries("world")), 1)

    def test_without_dedupe_and_for_updates_still_writes(self):
        self.mem.add("world", "Проект APOGEUS лежит в папке work на диске D")
        self.mem.add("world", "Проект APOGEUS лежит на диске D в папке work", dedupe=False)
        self.mem.add("world", "Проект APOGEUS не лежит в папке work на диске D", dedupe=True)
        self.assertEqual(len(self.mem.entries("world")), 3)

    def test_remove_exact_one(self):
        self.mem.add("profile", "Любит чай")
        self.mem.add("profile", "Любит чай с лимоном")
        self.assertTrue(self.mem.remove("profile", "Любит чай"))
        self.assertFalse(self.mem.remove("profile", "Любит чай"))
        self.assertEqual([t for _, t in self.mem.entries("profile")], ["Любит чай с лимоном"])


class FakeAPI:
    def __init__(self, mem, d):
        self.memory, self.data_dir, self.cmds = mem, d, {}

    def command(self, name, help):
        def deco(fn):
            self.cmds[name] = fn
            return fn
        return deco

    def buttons(self, text, buttons):
        return (text, buttons)


class CommandTest(unittest.TestCase):
    def setUp(self):
        home = Path(tempfile.mkdtemp())
        self.mem = Memory(home)
        self.api = FakeAPI(self.mem, home / "mod")
        load_module("memaudit").setup(self.api)
        self.cmd = self.api.cmds["memaudit"]
        self.mem.add("profile", "Любит кататься на моноколесе по вечерам")
        self.mem.add("profile", "Не любит кататься на моноколесе по вечерам")

    def texts(self):
        return [t for _, t in self.mem.entries("profile")]

    def test_audit_changes_nothing_and_buttons_per_item(self):
        text, buttons = self.cmd("")
        self.assertIn("№1", text)
        self.assertEqual([c for c, _ in buttons], ["/memaudit apply 1", "/memaudit keep 1"])
        self.assertEqual(len(self.texts()), 2)

    def test_apply_removes_older_only(self):
        self.cmd("")
        self.assertIn("Готово", self.cmd("apply 1"))
        self.assertEqual(self.texts(), ["Не любит кататься на моноколесе по вечерам"])
        self.assertIn("уже обработана", self.cmd("apply 1"))  # Re-clicking is harmless

    def test_keep_remembers_refusal(self):
        self.cmd("")
        self.cmd("keep 1")
        self.assertEqual(len(self.texts()), 2)
        self.assertIn("Память в порядке", self.cmd(""))

    def test_apply_refuses_when_kept_entry_changed(self):
        self.cmd("")
        self.mem.remove("profile", "Не любит кататься на моноколесе по вечерам")
        self.assertIn("ничего не удаляю", self.cmd("apply 1"))
        self.assertEqual(len(self.texts()), 1)

    def test_unknown_id_and_bad_args(self):
        self.assertIn("обработана", self.cmd("apply 99"))
        self.assertIn("Пример", self.cmd("apply x"))

    def test_config_stats_and_reset_ignored(self):
        self.assertIn("Настройки аудита памяти", self.cmd("config"))
        self.assertIn("Сохранил max_findings = 8", self.cmd("set max_findings 8"))
        self.assertIn("Слои аудита: profile, world", self.cmd("set layers profile,world"))
        self.assertIn("Выключил check_conflicts", self.cmd("set check_conflicts нет"))
        # With check_conflicts disabled, profile conflicts are not reported
        self.assertIn("Память в порядке", self.cmd(""))
        self.assertIn("Включил check_conflicts", self.cmd("set check_conflicts да"))
        self.cmd("")
        self.cmd("keep 1")
        stats = self.cmd("stats")
        self.assertIn("В исключениях: 1", stats)
        self.assertIn("Сбросил исключения аудита (1)", self.cmd("reset-ignored"))
        text, buttons = self.cmd("")
        self.assertTrue(buttons)


if __name__ == "__main__":
    unittest.main()

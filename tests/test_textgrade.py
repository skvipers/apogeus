import unittest
from pathlib import Path

_HAS_TEXTGRADE = (Path(__file__).resolve().parents[1] / "modules" / "installed" / "textgrade" / "rules.py").is_file()
if _HAS_TEXTGRADE:
    from modules.installed.textgrade import rules as tg
else:
    tg = None


def setUpModule():
    if tg is None:
        raise unittest.SkipTest("private module textgrade is not present")

CLEAN = "Откройте настройки. Выберите вкладку «Сеть». Нажмите «Сохранить». Проверьте, что адрес не изменился."
DIRTY = (
    "В современном мире каждый знает про заметки — и это важно.\n"
    "Это не просто список, а целая система — мощная и гибкая.\n"
    "Дело не в скорости, а в привычке. Стоит отметить, что всё работает.\n"
    "Здесь — ещё одно тире — и ещё одно — и ещё.\n"
)


class Grade(unittest.TestCase):
    def test_clean_text_ok(self):
        r = tg.grade(CLEAN)
        self.assertTrue(r["ok"], tg.report(r))
        self.assertEqual(r["sentences"], 4)
        self.assertIn("Итого: чисто", tg.report(r))

    def test_dirty_text_flags_everything(self):
        r = tg.grade(DIRTY)
        self.assertEqual(len(r["dashes"]), 5)
        self.assertEqual(len(r["antitheses"]), 2)
        self.assertEqual(len(r["cliches"]), 2)
        self.assertEqual(r["cliches"][0]["line"], 1)
        self.assertEqual(r["cliches"][1]["what"], "стоит отметить")
        self.assertFalse(r["ok"])
        self.assertTrue(r["flags"]["dashes"] and r["flags"]["cliches"] and r["flags"]["antitheses"])

    def test_antithesis_forms(self):
        for s in ("Это не баг, это фича.", "Это не баг — это фича.", "Это не ошибка, а особенность.",
                  "Он не только быстрый, но и точный.", "Не столько скорость, сколько точность.",
                  "Дело не в цене, а в сроках.", "Тест не просто падает, а ломает сборку."):
            self.assertEqual(len(tg.grade(s)["antitheses"]), 1, s)

    def test_plain_negation_is_not_antithesis(self):
        for s in ("Это не работает, потому что нет сети.", "Не нажимайте кнопку.", "Он не пришёл, а я ждал."):
            self.assertEqual(tg.grade(s)["antitheses"], [], s)

    def test_dialogue_dash_and_hyphen_not_counted(self):
        r = tg.grade("— Привет, — сказал он.\nКто-то пришёл из кафе-бара.\n- пункт списка")
        self.assertEqual(len(r["dashes"]), 1)   # Only the inline em-dash, not line-leading dialog dashes

    def test_code_is_skipped_and_lines_kept(self):
        text = "Строка один.\n```\nrun — fast; в современном мире\n```\nЗапустите `a — b`.\nСтоит отметить итог.\n"
        r = tg.grade(text)
        self.assertEqual(r["dashes"], [])
        self.assertEqual([c["line"] for c in r["cliches"]], [6])

    def test_yo_and_case(self):
        self.assertEqual(len(tg.grade("Давайте разберёмся. В СОВРЕМЕННОМ МИРЕ так.")["cliches"]), 2)

    def test_cliche_needs_word_boundary(self):
        self.assertEqual(tg.grade("Нефтепоистине тут нет.")["cliches"], [])

    def test_volume_limits(self):
        self.assertIn("меньше", tg.grade(CLEAN, min_words=50)["volume"])
        self.assertIn("больше", tg.grade(CLEAN, max_words=5)["volume"])
        self.assertTrue(tg.grade(CLEAN, min_words=5, max_words=50)["ok"])
        self.assertIn("✗ Объём", tg.report(tg.grade(CLEAN, max_words=5)))

    def test_long_sentence(self):
        long = " ".join(["слово"] * 40) + "."
        r = tg.grade(long)
        self.assertEqual(r["long_sentences"][0]["words"], 40)
        self.assertFalse(r["ok"])

    def test_one_dash_always_allowed(self):
        self.assertTrue(tg.grade("Коротко — и ясно.")["ok"])

    def test_report_short_and_has_lines(self):
        rep = tg.report(tg.grade(DIRTY))
        self.assertIn("стр. 2:", rep)
        self.assertNotIn("…и ещё", rep)         # All findings are shown
        self.assertEqual(rep.count("стр. 4:"), 3)   # All 5 dashes: lines 1, 2, and 3 on line 4
        self.assertIn("«В современном мире»", rep)  # Just the cliche phrase, without surrounding words
        self.assertIn("«Стоит отметить»", rep)
        self.assertLessEqual(len(rep.splitlines()), 20)

    def test_overlapping_cliches_counted_once(self):
        r = tg.grade("Ни для кого не секрет, что так. В современном мире бесшовная интеграция.")
        self.assertEqual([c["what"] for c in r["cliches"]],
                         ["ни для кого не секрет", "в современном мире", "бесшовная"])
        self.assertEqual(len(tg.grade("В современном мире, в современном мире.")["cliches"]), 2)

    def test_plural_forms(self):
        p = lambda n: tg.plural(n, "слово", "слова", "слов")
        self.assertEqual([p(n) for n in (1, 2, 4, 5, 11, 12, 21, 22, 52, 111)],
                         ["слово", "слова", "слова", "слов", "слов", "слов", "слово", "слова", "слова", "слов"])
        self.assertIn("4 предложения", tg.report(tg.grade(CLEAN)))
        self.assertIn("1 предложение", tg.report(tg.grade("Один раз.")))

    def test_empty_text(self):
        r = tg.grade("")
        self.assertEqual(r["words"], 0)
        self.assertTrue(r["ok"])
        tg.report(r)


if __name__ == "__main__":
    unittest.main()

"""Тесты модуля «Польза бота»: эпизоды, затраты, вычистка, оценка, калибровка, карточка, команды."""
import json
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import load_module, quiet_home

_HAS_VALUE = (Path(__file__).resolve().parents[1] / "modules" / "installed" / "value" / "module.py").is_file()
m = load_module("value") if _HAS_VALUE else None


def setUpModule():
    if m is None:
        raise unittest.SkipTest("private module value is not present")
T0 = 1_700_000_000  # Arbitrary anchor timestamp; 'now' in tests is one day later


def h(dt_s, role, text):
    return {"ts": T0 + dt_s, "role": role, "text": text}


class SanitizeTests(unittest.TestCase):
    def test_secrets_urls_contacts_removed(self):
        s = m.Sanitizer()
        text = ("токен 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw_x, ключ sk-ant-api03-abcdefghijkl, "
                "https://api.example.com/v1?key=SECRET123 почта ivan@mail.ru тел +7 (916) 123-45-67 "
                "api_key=abc123 Bearer abcdefghijklmnop1234")
        out = s(text)
        for bad in ("AAHdqTcv", "sk-ant", "SECRET123", "api.example", "ivan@", "916", "abc123", "abcdefghijklmnop"):
            self.assertNotIn(bad, out)

    def test_dates_and_plain_numbers_survive(self):
        self.assertIn("2026-11-05 12:00", m.Sanitizer()("встреча 2026-11-05 12:00, 25 минут"))

    def test_names_become_people_consistently(self):
        s = m.Sanitizer(["Дмитрий"])
        out = s("Напиши Ивану про встречу, позвони с Анной, Дмитрию тоже, Анна опоздает")
        for bad in ("Дмитри", "Анн", "Ива"):
            self.assertNotIn(bad, out)
        import re
        found = re.findall(r"человек \d", out)
        self.assertEqual(len(found), 4)           # 4 inflected person name occurrences
        self.assertEqual(len(set(found)), 3)      # Inflected forms of the same name map to the same 'person N'

    def test_name_pair_and_handle(self):
        out = m.Sanitizer()("Спроси, что думают Иван Петров и @vasya_pupkin")
        self.assertNotIn("Петров", out)
        self.assertNotIn("vasya", out)

    def test_film_title_after_neutral_word_kept(self):
        self.assertIn("Матрица", m.Sanitizer()("Найди фильм Матрица на вечер"))


class EpisodeTests(unittest.TestCase):
    def test_gap_splits_episodes_and_assistant_replies_attach(self):
        hist = [h(0, "owner", "Найди рецепт борща"), h(5, "assistant", "Вот рецепт борща: свёкла, капуста…"),
                h(60, "owner", "а без мяса?"), h(70, "assistant", "Без мяса — так: …"),
                h(4000, "owner", "Напомни завтра про звонок"), h(4010, "assistant", "Напомню.")]
        eps = m.group_episodes(hist)
        self.assertEqual(len(eps), 2)
        self.assertEqual(len(eps[0]["owner"]), 2)
        self.assertEqual(len(eps[0]["replies"]), 2)

    def test_new_topic_within_gap_starts_new_episode(self):
        hist = [h(0, "owner", "Какая погода в субботу для катания?"), h(5, "assistant", "Сухо, +7."),
                h(100, "owner", "Запиши в заметки идею про отчёты по бюджету"), h(105, "assistant", "Записал.")]
        self.assertEqual(len(m.group_episodes(hist)), 2)

    def test_costs_by_rules(self):
        text = "x" * 30                      # 30 chars -> 10 s typing
        hist = [h(0, "owner", text), h(5, "assistant", "y" * 300)]  # 300 chars -> 20 s reading
        r = m.measure(m.group_episodes(hist)[0])
        self.assertEqual((r["typed_s"], r["read_s"], r["tap_s"], r["spent_s"]), (10, 20, 0, 30))

    def test_button_tap_is_three_seconds(self):
        hist = [h(0, "event", "владелец: /weather → Сегодня сухо")]
        r = m.measure(m.group_episodes(hist)[0])
        self.assertEqual((r["tap_s"], r["typed_s"]), (3, 0))

    def test_corrections_and_repeat_break_first_try(self):
        hist = [h(0, "owner", "Найди фильм про космос"), h(5, "assistant", "Вот: Интерстеллар."),
                h(30, "owner", "нет, не то, я же говорил про старые фильмы"), h(35, "assistant", "Тогда 2001."),
                h(60, "owner", "Найди фильм про космос")]
        r = m.measure(m.group_episodes(hist)[0])
        self.assertEqual(r["corr"], 2)
        self.assertFalse(r["first_try"])

    def test_clarification_is_not_correction_and_bot_question_not_counted(self):
        hist = [h(0, "owner", "Заведи напоминание про встречу"), h(5, "assistant", "На какое время?"),
                h(20, "owner", "завтра в 15:00"), h(25, "assistant", "Готово."),
                h(40, "owner", "добавь в напоминание про встречу ещё документы")]
        r = m.measure(m.group_episodes(hist)[0])
        self.assertEqual((r["corr"], r["clar"]), (0, 1))
        self.assertTrue(r["first_try"])

    def test_value_command_and_initiative_ignored(self):
        hist = [h(0, "event", "владелец: /value list → Эпизоды"), h(5, "assistant", "[написал сам] Доброе утро"),
                {**h(10, "assistant", "Пора на встречу"), "source": {"kind": "module"}, "unsolicited": True}]
        self.assertEqual(m.group_episodes(hist), [])

    def test_only_closed_episodes_stored_once(self):
        hist = [h(0, "owner", "Найди рецепт"), h(5, "assistant", "Вот.")]
        st = {}
        self.assertEqual(m.new_episodes(hist, st, T0 + 100, ()), 0)   # Still in progress
        self.assertEqual(m.new_episodes(hist, st, T0 + 5000, ()), 1)
        self.assertEqual(m.new_episodes(hist, st, T0 + 6000, ()), 0)  # Not added a second time
        self.assertEqual(st["next"], 2)

    def test_record_is_sanitized(self):
        hist = [h(0, "owner", "Отправь отчёт на ivan@mail.ru"), h(5, "assistant", "Ключ sk-abcdefghijklmnop1234")]
        rec = m.new_episodes(hist, st := {}, T0 + 5000, ()) and st["eps"]["1"]
        self.assertNotIn("ivan@", rec["req"])
        self.assertNotIn("sk-abc", rec["reply"])


class EstimateTests(unittest.TestCase):
    def test_parse_validates_and_clamps(self):
        txt = ('Вот: [{"id": 1, "minutes": 500, "category": "поиск", "confidence": 2},'
               '{"id": 2, "minutes": "x"}, {"id": 99, "minutes": 5}, {"id": 3, "minutes": 7, "category": "?"}]')
        out = m.parse_estimates(txt, {"1", "2", "3"})
        self.assertEqual(out["1"], {"est": 180.0, "cat": "поиск", "conf": 1.0})
        self.assertEqual(out["3"]["cat"], "ответ")
        self.assertNotIn("2", out)
        self.assertNotIn("99", out)

    def test_parse_garbage_raises(self):
        with self.assertRaises(ValueError):
            m.parse_estimates("не знаю", {"1"})

    def test_estimate_prompt_has_only_sanitized_text(self):
        st = {"eps": {"1": {"ts": T0, "spent_s": 40, "req": "Найди [скрыто]", "reply": "ок"}}}
        seen = []
        m.run_estimate(lambda s, p: seen.append(p) or '[{"id":1,"minutes":10,"category":"поиск","confidence":0.8}]',
                       st, T0 + 3600)
        self.assertIn("Найди [скрыто]", seen[0])
        self.assertEqual(st["eps"]["1"]["est"], 10.0)

    def test_conservative_weight_and_calibration(self):
        e = {"est": 20.0, "conf": 0.5}
        self.assertAlmostEqual(m.saved_min(e, 1.0), 15.0)           # 20 × (0.5 + 0.25)
        eps = {"1": {"est": 20.0, "conf": 1.0, "user_min": 10.0}}
        k = m.calibration_k(eps)
        self.assertTrue(0.25 <= k < 1.0)                             # Model overestimated -> calibrated downward
        self.assertAlmostEqual(m.saved_min({"est": 20.0, "conf": 1.0}, k), 20 * k)
        self.assertEqual(m.saved_min({"est": 20.0, "conf": 1.0, "user_min": 5}, k), 5.0)  # Owner's estimate takes precedence
        self.assertIsNone(m.saved_min({}, 1.0))
        self.assertEqual(m.calibration_k({}), 1.0)

    def test_minutes_parse(self):
        self.assertEqual(m.parse_minutes("20"), 20.0)
        self.assertEqual(m.parse_minutes("20 мин"), 20.0)
        self.assertEqual(m.parse_minutes("1,5 часа"), 90.0)
        self.assertIsNone(m.parse_minutes("много"))


def sample_eps(now):
    import datetime as dt
    day = dt.date.fromtimestamp(now)
    ts = time.mktime(dt.datetime.combine(day, dt.time(12)).timetuple())
    base = {"end": ts + 60, "typed_s": 10, "read_s": 20, "tap_s": 0, "spent_s": 30, "clar": 0, "turns": 1,
            "req": "Найди фильм", "reply": "…"}
    return {"1": {**base, "ts": round(ts), "corr": 0, "first_try": True, "est": 30.0, "conf": 1.0, "cat": "поиск"},
            "2": {**base, "ts": round(ts) + 100, "corr": 2, "first_try": False, "spent_s": 600},
            "3": {**base, "ts": round(ts) + 200, "corr": 0, "first_try": True, "est": 10.0, "conf": 0.5, "cat": "досуг"}}


class ReportTests(unittest.TestCase):
    now = time.time()

    def test_stats_headline_positive_and_unestimated_counted(self):
        st = m.week_stats(sample_eps(self.now), self.now)
        self.assertEqual((st["n"], st["unest"], st["corr"], st["ok"]), (3, 1, 2, 2))
        self.assertAlmostEqual(st["saved"], 30 + 10 * 0.75)
        self.assertAlmostEqual(st["spent"], (30 + 600 + 30) / 60)
        big, phrase, _ = m.headline(st)
        self.assertTrue(big.startswith("+"))
        self.assertIn("пользы", phrase)

    def test_headline_negative_and_none(self):
        eps = sample_eps(self.now)
        eps["1"]["est"] = eps["3"]["est"] = 1.0
        big, phrase, _ = m.headline(m.week_stats(eps, self.now))
        self.assertTrue(big.startswith("−"))
        self.assertEqual(phrase, "бот съел больше, чем дал")
        for e in eps.values():
            e.pop("est", None)
        big, _, _ = m.headline(m.week_stats(eps, self.now))
        self.assertEqual(big, "Оценок нет")

    def test_caption_three_lines_within_limit_and_marks_estimate(self):
        st = m.week_stats(sample_eps(self.now), self.now)
        text = m.caption(st, {"total": 1.5}, extra="Самоанализ.\n" + "длинно " * 200)
        self.assertLessEqual(len(text), 1024)
        head = text.split("\n\n")[0].split("\n")
        self.assertTrue(head[0].startswith("Польза:") and "оценка" in head[0])
        self.assertTrue(head[1].startswith("Потери:") and "«Найди фильм» ×2" in head[1])
        self.assertTrue(head[2].startswith("Улучшить:"))
        self.assertIn("Самоанализ", text)

    def test_card_is_valid_svg_escaped_and_small_text_ok(self):
        eps = sample_eps(self.now)
        st = m.week_stats(eps, self.now)
        svg = m.report_card(st, {"total": 12.3456})
        root = ET.fromstring(svg)  # Parses as valid XML
        self.assertNotIn("http://", svg.replace("http://www.w3.org/2000/svg", ""))
        self.assertIn("$12,35", svg)
        sizes = [float(t.get("font-size")) for t in root.iter("{http://www.w3.org/2000/svg}text")]
        self.assertGreaterEqual(min(sizes), 28)

    def test_card_single_day_and_empty_week_parse(self):
        ET.fromstring(m.report_card(m.week_stats(sample_eps(self.now), self.now), {"total": 0}))
        ET.fromstring(m.report_card(m.week_stats({}, self.now), {"total": 0}))

    def test_money_sums_sources(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "logs").mkdir()
            (root / "state").mkdir()
            now = time.time()
            (root / "logs" / "model.jsonl").write_text(
                json.dumps({"ts": now - 10, "cost_usd": 0.5}) + "\n" + json.dumps({"ts": now - 99 * 86400, "cost_usd": 9}) + "\n",
                encoding="utf-8")
            (root / "state" / "agent_runs.json").write_text(json.dumps([{"ts": now - 5, "cost_usd": 0.25}]), encoding="utf-8")
            (root / "state" / "proposals.json").write_text(json.dumps([{"ready_ts": now - 5, "cost_usd": 1.0}]), encoding="utf-8")
            from apogeus.llm.modelusage import spend_breakdown
            self.assertAlmostEqual(m.money(lambda since: spend_breakdown(root, since), now)["total"], 1.75)
            self.assertEqual(m.money(lambda since: spend_breakdown(root / "nope", since), now)["total"], 0.0)


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.reply = '[{"id":1,"minutes":20,"category":"поиск","confidence":0.8}]'
        self.app = App(quiet_home(self._t.name), provider=EchoProvider(self.reply), send=lambda x: None)
        self.reports = []
        self.app.registry.report = lambda *a: self.reports.append(a)
        self.assertEqual(self.app.registry.errors, [])
        now = time.time()
        a = self.app.assistant
        for dt_s, role, text in ((-7200, "owner", "Найди рецепт борща"), (-7190, "assistant", "Вот рецепт борща.")):
            a.history_path.parent.mkdir(parents=True, exist_ok=True)
            with a.history_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": round(now + dt_s), "role": role, "text": text}, ensure_ascii=False) + "\n")

    def tearDown(self):
        self._t.cleanup()

    def test_command_card_buttons_estimate_and_calibration(self):
        out = self.app.registry.run_command("value", "")
        self.assertTrue(hasattr(out, "card_svg"))
        self.assertEqual(out.offer_buttons, [("/value list", "Эпизоды недели")])
        self.assertIn("Не оценено: 1", str(out))
        out = self.app.registry.run_command("value", "estimate")
        self.assertNotIn("Не оценено", str(out))
        self.assertIn("Польза: ≈", str(out))
        calls = self.app.provider.calls
        self.assertEqual(len(calls), 1)  # Model called once with redacted text
        self.assertIn("Найди рецепт борща", calls[0][1])
        self.assertIn("№1", self.app.registry.run_command("value", "list"))
        self.assertIn("Запомнил", self.app.registry.run_command("value", "1 10"))
        self.assertIn("ты: 10 мин", self.app.registry.run_command("value", "list"))
        self.assertIn("Эпизода №9 нет", self.app.registry.run_command("value", "9 10"))
        self.assertIn("Минуты", self.app.registry.run_command("value", "1 много"))

    def test_model_failure_is_reported_not_silent(self):
        def boom(system, prompt):
            raise RuntimeError("нет сети")
        self.app.provider.complete = boom
        out = self.app.registry.run_command("value", "estimate")
        self.assertIn("модель не ответила", str(out))
        state = json.loads((self.app.registry.data_dir / "modules" / "value" / "state.json").read_text(encoding="utf-8"))
        self.assertIn("нет сети", state["last_error"])
        self.assertIn("оценка не удалась", (self.app.registry.data_dir / "modules" / "value" / "value.log").read_text(encoding="utf-8"))

    def test_weekly_report_one_message_with_selfreview_merged(self):
        sr = self.app.registry.providers["selfreview_digest"]
        self.assertIsNone(sr())  # No review run yet
        sdir = self.app.registry.data_dir / "modules" / "selfreview"
        (sdir / "state.json").write_text(json.dumps({"last_run": round(time.time()) - 60,
                                                     "last_digest": "Недельный самоанализ: пробелов не нашёл."}), encoding="utf-8")
        self.assertTrue(self.app.registry.providers["value_weekly"]())
        import datetime as dt
        from unittest import mock
        sunday = dt.datetime.now()
        sunday += dt.timedelta(days=(6 - sunday.weekday()) % 7)
        sunday = sunday.replace(hour=max(12, sunday.hour))
        job = next(j for j in self.app.registry.jobs if j.module_id == "value")
        with mock.patch("time.time", return_value=sunday.timestamp()):
            job.fn()
            job.fn()  # Second tick on the same Sunday produces no duplicate report
        self.assertEqual(len(self.reports), 1)
        text, name, svg, buttons = self.reports[0]
        self.assertEqual((name, buttons), ("value.svg", [("/value list", "Эпизоды недели")]))
        self.assertIn("Самоанализ", text)
        self.assertIn("пробелов не нашёл", text)
        self.assertTrue(text.startswith("Польза: ≈"))
        ET.fromstring(svg)

    def test_report_due_rules(self):
        import datetime as dt
        sun = dt.datetime(2026, 11, 8, 12).timestamp()   # Sunday
        self.assertEqual(dt.datetime.fromtimestamp(sun).weekday(), 6)
        self.assertTrue(m.report_due({}, sun))
        self.assertFalse(m.report_due({}, sun - 86400))                               # Saturday
        self.assertFalse(m.report_due({}, dt.datetime(2026, 11, 8, 8).timestamp()))   # Too early
        self.assertFalse(m.report_due({"last_report": sun - 3600}, sun))              # Already sent
        self.assertTrue(m.report_due({"last_report": sun - 10 * 86400}, sun - 86400))  # Missed report -> catch up

    def test_selfreview_digest_not_sent_separately_when_value_present(self):
        sdir = self.app.registry.data_dir / "modules" / "selfreview"
        (sdir / "state.json").write_text(json.dumps({"last_run": round(time.time()) - 8 * 86400}), encoding="utf-8")
        sent = []
        self.app.registry.notify = lambda text, urgent=False: sent.append(text)
        job = next(j for j in self.app.registry.jobs if j.module_id == "selfreview" and j.name == "tick")
        job.fn()
        self.assertEqual(sent, [])  # Digest waits for the Sunday value report
        self.assertTrue(self.app.registry.providers["selfreview_digest"]()["digest"])
        del self.app.registry.providers["value_weekly"]  # Without the value module, sends as a standalone message as before
        (sdir / "state.json").write_text(json.dumps({"last_run": round(time.time()) - 8 * 86400}), encoding="utf-8")
        job.fn()
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()

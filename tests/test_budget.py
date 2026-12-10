"""Бюджет: реестр, расход, перенос, карточка недели, настройки; запрос бюджета инициативой."""
import datetime as dt
import json
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import load_module, quiet_home

m = load_module("budget")
ini = load_module("initiative")
CFG = m.load_config({})
NOW = dt.datetime(2026, 11, 6, 14, 0)  # Friday
TODAY = NOW.date()


def snap(spent=None, building=(), cfg=None):
    return m.snapshot(cfg or CFG, spent or {}, NOW, list(building))


class ConfigTests(unittest.TestCase):
    def test_overrides_and_garbage(self):
        cfg = m.load_config({"daily_budget": 5, "carry_max_days": "много", "history_days": 999,
                             "tasks": {"dev": {"est": 2.5, "label": " Своя "}, "new": {"est": 0.3},
                                       "ab": {"est": -1, "hour": 99, "weekday": True}, "bad": 5}})
        self.assertEqual(cfg["daily_budget"], 5)
        self.assertEqual(cfg["carry_max_days"], 1.0)      # Non-numeric falls back to default
        self.assertEqual(cfg["history_days"], 60)         # Upper cap
        self.assertEqual((cfg["tasks"]["dev"]["est"], cfg["tasks"]["dev"]["label"]), (2.5, "Своя"))
        self.assertEqual(cfg["tasks"]["new"]["est"], 0.3)
        self.assertEqual(cfg["tasks"]["ab"]["est"], 3.0)  # Negative value is ignored
        self.assertNotIn("hour", cfg["tasks"]["ab"])
        self.assertNotIn("weekday", cfg["tasks"]["ab"])
        self.assertNotIn("bad", cfg["tasks"])
        self.assertEqual(m.load_config("мусор")["daily_budget"], 2.0)


class SpendTests(unittest.TestCase):
    def test_reads_all_journals_by_day(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "logs").mkdir()
            (root / "state").mkdir()
            ts = time.time() - 3600
            old = time.time() - 90 * 86400
            (root / "logs" / "model.jsonl").write_text(
                json.dumps({"ts": ts, "cost_usd": 0.1}) + "\nне json\n" + json.dumps({"ts": old, "cost_usd": 9}) + "\n",
                encoding="utf-8")
            (root / "state" / "agent_runs.json").write_text(json.dumps([{"ts": ts, "cost_usd": 0.2}, 5]), encoding="utf-8")
            (root / "state" / "proposals.json").write_text(
                json.dumps([{"ready_ts": ts, "cost_usd": 0.3}, {"id": 1, "cost_usd": 7}]), encoding="utf-8")
            got = m.spend_by_day(root)
            self.assertAlmostEqual(sum(got.values()), 0.6)    # Old and undated entries are excluded

    def test_missing_files_are_empty(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(m.spend_by_day(Path(t)), {})

    def test_ledger_keeps_bigger_value(self):
        d = TODAY.isoformat()
        got = m.merge_spend({d: 1.0, "не дата": 5, "2026-01-01": "x"}, {TODAY: 0.4})
        self.assertEqual(got, {TODAY: 1.0, dt.date(2026, 1, 1): 0.0})  # Logs were pruned, but spend persisted
        self.assertEqual(m.merge_spend({d: 1.0}, {TODAY: 1.5})[TODAY], 1.5)


class BudgetTests(unittest.TestCase):
    def test_unspent_carries_up_to_cap(self):
        s = snap()  # Two weeks with zero spend: rollover hits the cap (1 day)
        self.assertEqual(s["carry"], 2.0)
        self.assertEqual(s["days"][0]["allow"], 4.0)
        self.assertEqual(s["available"], 4.0)

    def test_partial_carry(self):
        spent = {TODAY - dt.timedelta(days=i): 2.0 for i in range(2, 15)}
        spent[TODAY - dt.timedelta(days=1)] = 0.5      # Spent 0.5 of 2 yesterday (no rollover)
        s = snap(spent)
        self.assertAlmostEqual(s["carry"], 1.5)

    def test_overspend_becomes_debt_limited_to_one_day(self):
        spent = {TODAY - dt.timedelta(days=i): 50.0 for i in range(1, 15)}
        s = snap(spent)
        self.assertEqual(s["carry"], -2.0)
        self.assertEqual(s["days"][0]["allow"], 0.0)
        self.assertEqual(s["available"], 0.0)

    def test_today_is_actual_plus_remaining_planned(self):
        s = snap({TODAY: 0.35}, building=[33])
        t = s["days"][0]
        self.assertEqual(t["actual"], 0.35)
        self.assertEqual(t["planned"], 1.5)
        self.assertAlmostEqual(s["free"], t["allow"] - 1.85)
        self.assertAlmostEqual(s["available"], t["allow"] - 0.35)
        self.assertEqual(t["labels"], ["Разработка №33"])

    def test_future_days_use_plan_and_roll_carry(self):
        s = snap({}, building=[33])
        self.assertEqual(s["days"][1]["carry"], 2.0)          # 4 - 1.5 = 2.5 -> capped at 2
        cfg = m.load_config({"carry_max_days": 3})
        s2 = snap({}, building=[33], cfg=cfg)
        self.assertEqual(s2["days"][1]["carry"], 6.0)         # 8 - 1.5 = 6.5, capped at 3 days = 6
        self.assertEqual(s2["days"][1]["actual"], 0.0)

    def test_weekly_task_on_its_day_and_past_hour(self):
        sunday = dt.datetime(2026, 11, 8, 9, 0)
        before = m.scheduled(CFG, sunday.date(), sunday, [])
        self.assertEqual([l for l, _ in before], ["Итоги недели", "Самоанализ"])
        after = m.scheduled(CFG, sunday.date(), sunday.replace(hour=11), [])
        self.assertEqual(after, [])                            # Already passed — spend is in actuals
        self.assertEqual(m.scheduled(CFG, TODAY, None, [5]), [])  # Development runs only count for today

    def test_zero_budget_does_not_divide(self):
        s = snap(cfg=m.load_config({"daily_budget": 0}))
        m.week_card(s)
        self.assertEqual(m.headline(s)[0], "Бюджет на сегодня исчерпан")


class TextTests(unittest.TestCase):
    def test_usd(self):
        self.assertEqual(m.usd(1.5), "$1,50")
        self.assertEqual(m.usd(-0.25), "−$0,25")
        self.assertEqual(m.usd(0), "$0,00")

    def test_headline_three_states(self):
        self.assertEqual(m.headline(snap())[0], "Сегодня свободно $4,00")
        self.assertEqual(m.headline(snap({TODAY: 3.9}))[1], m.AMBER)
        self.assertEqual(m.headline(snap({TODAY: 4.5}))[0], "Бюджет на сегодня исчерпан")
        self.assertEqual(m.headline(snap({TODAY: 3.0}, building=[1]))[0], "Задачи съедят весь бюджет дня")

    def test_caption_short_russian_no_tech_names(self):
        c = m.caption(snap({TODAY: 0.35}, building=[33]))
        self.assertLessEqual(len(c), 400)
        self.assertIn("потрачено $0,35", c)
        self.assertIn("Перенесено со вчера: $2,00", c)
        self.assertIn("сегодня — Разработка №33; воскресенье — Итоги недели, Самоанализ", c)
        for tech in (".json", "summary", "selfreview", "est", "weekday"):
            self.assertNotIn(tech, c)


class CardTests(unittest.TestCase):
    def test_svg_valid_no_external_and_min_font(self):
        s = snap({TODAY: 0.35}, building=[33])
        svg = m.week_card(s)
        root = ET.fromstring(svg)
        self.assertNotIn("http://", svg.replace('xmlns="http://www.w3.org/2000/svg"', ""))
        self.assertNotIn("$0,00", svg)                          # Zero spend — no label rendered
        self.assertEqual(root.get("width"), "1080")
        self.assertLessEqual(int(root.get("height")), 1350)
        sizes = [float(e.get("font-size")) for e in root.iter("{http://www.w3.org/2000/svg}text")]
        self.assertGreaterEqual(min(sizes), 28)
        self.assertEqual(svg.count('rx="32"'), 7)               # Seven days

    def test_escaping_and_long_labels(self):
        cfg = m.load_config({"tasks": {"x": {"label": "<b>&Очень длинная подпись задачи недели</b>", "est": 0.1,
                                                "weekday": TODAY.weekday(), "hour": 23}}})
        svg = m.week_card(snap(cfg=cfg))
        ET.fromstring(svg)
        self.assertNotIn("<b>", svg)
        self.assertIn("…", svg)

    def test_over_budget_is_red(self):
        svg = m.week_card(snap({TODAY: 9.0}))
        self.assertIn(m.RED, svg)


class InitiativeBudgetTests(unittest.TestCase):
    def test_budget_allows(self):
        self.assertTrue(ini.budget_allows(None))
        self.assertTrue(ini.budget_allows("мусор"))
        self.assertTrue(ini.budget_allows({"available": 1.0, "estimates": {"initiative": 0.5}}))
        self.assertFalse(ini.budget_allows({"available": 0.0, "estimates": {}}))
        self.assertFalse(ini.budget_allows({"available": 0.2, "estimates": {"initiative": 0.5}}))
        self.assertTrue(ini.budget_allows({"available": "x"}))

    def test_decide_blocks_on_budget(self):
        cfg = ini.load_config({})
        day = dt.datetime(2026, 11, 4, 15, 0)
        s = ini.fresh_state({}, "2026-11-04")
        s["pending"] = [{"key": "disk:C", "text": "t", "cat": "disk", "ts": day.timestamp()}]
        self.assertTrue(ini.decide(s, cfg, day)["send"])
        d = ini.decide(s, cfg, day, budget_ok=False)
        self.assertFalse(d["send"])
        self.assertEqual(d["block"], "budget")
        self.assertIn("бюджет", ini.status_text(cfg, d, 0))


class AppTests(unittest.TestCase):
    def app(self, t):
        return App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)

    def test_retired_task_keeps_spending_without_reserving_future_budget(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            budget = app.registry.providers["budget"]
            before = budget()["available"]
            root = app.registry.data_dir / "modules"
            (root / "architect").mkdir(exist_ok=True)
            (root / "architect/state.json").write_text(json.dumps({"runs": [{"ts": time.time(), "cost_usd": 0.3}]}))
            (root / "budget/config.json").write_text(json.dumps({"tasks": {"architect": {"est": 0.8, "weekday": 5}}}))
            after = budget()
            self.assertNotIn("architect", after["estimates"])
            self.assertAlmostEqual(after["available"], before - 0.3)

    def test_command_gives_one_card_with_caption_and_config(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            self.assertEqual([e for e in app.registry.errors if "budget" in e], [])
            out = app.registry.commands["budget"].handler("")
            self.assertEqual(out.card_name, "budget.svg")
            ET.fromstring(out.card_svg)
            self.assertIn("Бюджет", out)
            self.assertIn("Настройки бюджета", app.registry.commands["budget"].handler("config"))
            self.assertIn("3.5", app.registry.commands["budget"].handler("set daily_budget 3.5"))
            self.assertEqual(app.registry.providers["config:budget"]()["daily_budget"], 3.5)

    def test_provider_budget_and_initiative_not_gated_by_it(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            app.registry.reflect = None
            b = app.registry.providers["budget"]()
            self.assertGreater(b["available"], 0)
            self.assertIn("initiative", b["estimates"])
            sent = []
            app.registry.notify = lambda text, urgent=False: sent.append(text)
            d = app.registry.data_dir / "modules"
            (d / "initiative" / "config.json").write_text(
                '{"night": "00:00-00:00", "day_factor": {}, "low_gb": 99999999}', encoding="utf-8")
            (d / "budget" / "config.json").write_text('{"daily_budget": 0}', encoding="utf-8")
            job = next(j for j in app.registry.jobs if j.module_id == "initiative")
            job.fn()
            self.assertEqual(len(sent), 1)
            state = json.loads((d / "initiative" / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["pending"], [])

    def test_ledger_job_writes_snapshot(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            job = next(j for j in app.registry.jobs if j.module_id == "budget")
            job.fn()
            self.assertTrue((app.registry.data_dir / "modules" / "budget" / "ledger.json").exists())


if __name__ == "__main__":
    unittest.main()

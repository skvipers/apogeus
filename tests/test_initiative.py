"""Инициатива по внутреннему состоянию: вес против порога, предохранители, лог исходов, CSV."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import load_module, quiet_home

m = load_module("initiative")
CFG = m.load_config({})
DAY = dt.datetime(2026, 11, 4, 15, 0)


def st(*cats, **extra):
    s = m.fresh_state({}, "2026-11-04")
    s["pending"] = [{"key": f"{c}:{i}", "text": f"текст {c}", "cat": c, "ts": DAY.timestamp()}
                    for i, c in enumerate(cats)]
    s.update(extra)
    return s


class DecisionTests(unittest.TestCase):
    def test_weight_over_threshold_sends(self):
        self.assertTrue(m.decide(st("disk"), CFG, DAY)["send"])           # Weight 2 > threshold
        self.assertFalse(m.decide(st("news"), CFG, DAY)["send"])          # Weight 0.5 < 0.8
        self.assertTrue(m.decide(st("news", "news"), CFG, DAY)["send"])   # Accumulated 1.0
        self.assertFalse(m.decide(st(), CFG, DAY)["send"])                # Empty

    def test_unknown_category_uses_default_weight(self):
        self.assertEqual(m.score(CFG, {"zzz": 2}), 2 * CFG["default_weight"])

    def test_owner_silence_raises_threshold(self):
        s = st("stale", owner_ts=DAY.timestamp() - 60 * 3600)
        base = m.decide(st("stale"), CFG, DAY)["threshold"]
        quiet = m.decide(s, CFG, DAY)
        self.assertAlmostEqual(quiet["threshold"], base * (1 + CFG["silence_gain"]))
        self.assertFalse(quiet["send"])   # Single weight 1.0 vs 1.2

    def test_time_of_day_factor(self):
        late = dt.datetime(2026, 11, 4, 23, 0)
        self.assertGreater(m.threshold(CFG, late, 0), m.threshold(CFG, DAY, 0))

    def test_night_is_hard_even_for_huge_weight(self):
        night = dt.datetime(2026, 11, 4, 3, 0)
        d = m.decide(st(*["disk"] * 50), CFG, night)
        self.assertEqual(d["block"], "night")
        self.assertFalse(d["send"])

    def test_explicit_mute_is_hard(self):
        cfg = m.load_config({"mute_until": "2026-11-05T09:00"})
        d = m.decide(st("disk"), cfg, DAY)
        self.assertEqual((d["block"], d["send"]), ("mute", False))
        self.assertTrue(m.decide(st("disk"), cfg, dt.datetime(2026, 11, 5, 12, 0))["send"])
        broken = m.load_config({"mute_until": "завтра"})  # Unparseable value — stay silent
        self.assertEqual(m.decide(st("disk"), broken, DAY)["block"], "mute")

    def test_min_gap(self):
        d = m.decide(st("disk", last_sent=DAY.timestamp() - 3600), CFG, DAY)
        self.assertEqual(d["block"], "gap")
        self.assertTrue(m.decide(st("disk", last_sent=DAY.timestamp() - 3 * 3600), CFG, DAY)["send"])

    def test_night_wraps_midnight(self):
        cfg = m.load_config({"night": "22:00-07:00"})
        self.assertTrue(m.in_range(cfg["night"], dt.datetime(2026, 11, 4, 23, 30)))
        self.assertTrue(m.in_range(cfg["night"], dt.datetime(2026, 11, 4, 6, 59)))
        self.assertFalse(m.in_range(cfg["night"], dt.datetime(2026, 11, 4, 7, 0)))

    def test_config_wrong_types_fall_back(self):
        cfg = m.load_config({"threshold": "много", "weights": [1], "max_items": True, "min_gap_h": 5,
                             "неизвестное": 1})
        self.assertEqual(cfg["threshold"], m.DEFAULTS["threshold"])
        self.assertEqual(cfg["weights"], m.DEFAULTS["weights"])
        self.assertEqual(cfg["max_items"], m.DEFAULTS["max_items"])
        self.assertEqual(cfg["min_gap_h"], 5)
        self.assertNotIn("неизвестное", cfg)

    def test_no_personal_data_in_defaults(self):
        blob = str(m.DEFAULTS).lower()
        for word in ("апостол", "dmitr", "skvip", "d:\\"):
            self.assertNotIn(word, blob)

    def test_compose_and_pick(self):
        s = st("news", "disk", "stale", "news", "ride")
        items, rest = m.pick_items(CFG, s["pending"])
        self.assertEqual(len(items), CFG["max_items"])
        self.assertEqual(len(rest), 2)
        self.assertEqual(m.top_category(CFG, items), "disk")
        self.assertTrue(m.compose(items).startswith("Накопилось:"))
        self.assertEqual(m.compose(items[:1]), items[0]["text"])

    def test_run_triggers_queues_with_category_and_no_duplicates(self):
        s = m.fresh_state({}, "2026-11-04")
        m.run_triggers(s, [("disk:C", "x"), ("news:1", "y")], DAY)
        m.run_triggers(s, [("disk:C", "x")], DAY)
        self.assertEqual([p["cat"] for p in s["pending"]], ["disk", "news"])

    def test_pending_expires(self):
        s = st("news")
        m.expire_pending(s, CFG, DAY + dt.timedelta(hours=CFG["pending_ttl_h"] + 1))
        self.assertEqual(s["pending"], [])


class OutcomeLogTests(unittest.TestCase):
    def entry(self, now=DAY):
        d = m.decide(st("disk", "news"), CFG, now)
        return m.new_entry("abc123def456", now, d, "disk")

    def test_entry_has_no_text_only_counters(self):
        e = self.entry()
        self.assertEqual(set(e), {"ts", "hour", "counters", "score", "threshold", "category", "outcome", "source"})
        self.assertEqual(e["counters"], {"disk": 1, "news": 1})
        self.assertEqual(e["outcome"], "pending")

    def test_outcomes(self):
        t = DAY.timestamp()
        self.assertEqual(m.classify(CFG, "ок", t, t + 600, True), "fast")
        self.assertEqual(m.classify(CFG, "ок", t, t + 3 * 3600, True), "late")
        self.assertEqual(m.classify(CFG, "ок", t, t + 20 * 3600, True), "none")
        self.assertEqual(m.classify(CFG, "пиши реже", t, t + 600, True), "asked_less")
        self.assertEqual(m.classify(CFG, "пиши реже", t, t + 20 * 3600, True), "none")  # Not a reply to that message

    def test_resolve_by_owner_and_by_expiry(self):
        a = self.entry()
        e = [a]
        self.assertTrue(m.resolve_log(e, CFG, DAY + dt.timedelta(minutes=5), "привет"))
        self.assertEqual(a["outcome"], "fast")
        b = self.entry()
        self.assertFalse(m.resolve_log([b], CFG, DAY + dt.timedelta(hours=1), None))
        self.assertTrue(m.resolve_log([b], CFG, DAY + dt.timedelta(hours=13), None))
        self.assertEqual(b["outcome"], "none")

    def test_only_latest_can_be_asked_less(self):
        old, new = self.entry(), self.entry(DAY + dt.timedelta(hours=3))
        m.resolve_log([old, new], CFG, DAY + dt.timedelta(hours=3, minutes=1), "хватит")
        self.assertEqual((old["outcome"], new["outcome"]), ("late", "asked_less"))


class CsvTests(unittest.TestCase):
    def rows(self, src="aaaaaa111111"):
        out = []
        for i, o in enumerate(("fast", "none", "asked_less")):
            out.append({"ts": f"2026-11-0{i + 1}T12:00", "hour": 12, "counters": {"disk": 1, **({"news": i} if i else {})},
                        "score": 2.0, "threshold": 0.8, "category": "disk", "outcome": o, "source": src})
        return out

    def test_roundtrip(self):
        text = m.entries_to_csv(self.rows())
        self.assertTrue(text.startswith("ts,hour,score,threshold,category,outcome,source,n_disk,n_news\n"))
        back, bad = m.parse_csv(text)
        self.assertEqual(bad, 0)
        self.assertEqual(back, self.rows())

    def test_merge_dedupes_and_sorts(self):
        a, b = self.rows("aaaaaa111111"), self.rows("bbbbbb222222")
        merged = m.merge_entries(a, b, a)
        self.assertEqual(len(merged), 6)
        self.assertEqual([e["ts"] for e in merged], sorted(e["ts"] for e in merged))

    def test_untrusted_rows_are_dropped(self):
        good = m.entries_to_csv(self.rows()[:1]).splitlines()
        bad = ["=HYPERLINK(),12,1,1,disk,fast,aaaaaa111111,1,0",       # Formula injection in ts
               "2026-11-01T12:00,12,1,1,disk,fast,../../etc,1,0",      # source
               "2026-11-01T12:00,99,1,1,disk,fast,aaaaaa111111,1,0",   # hour
               "2026-11-01T12:00,12,nan,1,disk,fast,aaaaaa111111,1,0",
               "2026-11-01T12:00,12,1,1,disk,взломал,aaaaaa111111,1,0"]
        rows, n_bad = m.parse_csv("\n".join(good + bad) + "\n")
        self.assertEqual((len(rows), n_bad), (1, 5))
        self.assertEqual(m.parse_csv("a,b\n1,2\n"), ([], 1))  # Foreign CSV schema


class AppTests(unittest.TestCase):
    def app(self, t):
        app = App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)
        app.registry.reflect = None  # Tests rules and templates here; model-driven reflection is covered in test_reflect.py
        return app

    def mod_dir(self, app):
        return app.registry.data_dir / "modules" / "initiative"

    def test_status_text_and_button(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            self.assertEqual(app.registry.errors, [])
            r = app.assistant.handle_full("/initiative")
            self.assertIn("Копится: ничего.", r.text)
            self.assertIn("Записей в логе: 0.", r.text)
            self.assertIn("при пороге", r.text)
            self.assertEqual(len(r.buttons), 1)
            self.assertEqual(r.buttons[0][0][0], "Выгрузить данные")
            self.assertNotIn("\\", r.text)
            self.assertNotIn(".csv", r.text)

    def test_export_is_one_file_with_short_caption(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            self.assertIn("нечего", app.assistant.handle_full("/initiative export").text)
            d = self.mod_dir(app)
            e = dict(ts="2026-11-01T12:00", hour=12, counters={"disk": 1}, score=2.0, threshold=0.8,
                     category="disk", outcome="fast", source="aaaaaa111111")
            m.write_log(d / "log.jsonl", [e, {**e, "ts": "2026-11-02T12:00", "outcome": "pending"}])
            r = app.assistant.handle_full("/initiative export")
            self.assertEqual(r.text, "Данные инициативы: 1 записей.")
            self.assertEqual(len(r.files), 1)
            self.assertTrue(r.file_caption)
            self.assertIn(b"2026-11-01T12:00", r.files[0].data)
            self.assertNotIn(b"2026-11-02", r.files[0].data)  # Disallowed entry is not exported
            self.assertIn("Записей в логе: 2.", app.assistant.handle_full("/initiative").text)

    def test_deliver_sends_file_with_caption_in_one_message(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            e = dict(ts="2026-11-01T12:00", hour=12, counters={"disk": 1}, score=2.0, threshold=0.8,
                     category="disk", outcome="late", source="aaaaaa111111")
            m.write_log(self.mod_dir(app) / "log.jsonl", [e])
            calls = []

            class TG:
                def send_file(self, name, data, caption=""):
                    calls.append(("file", name, caption))

                def send(self, *a, **k):
                    calls.append(("text",))
            app.deliver(TG(), app.assistant.handle_full("/initiative export"))
            self.assertEqual(calls, [("file", "initiative.csv", "Данные инициативы: 1 записей.")])

    def test_import_needs_confirmation_and_merges(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            d = self.mod_dir(app)
            self.assertIn("нечего", app.assistant.handle("/initiative import"))
            (d / "import").mkdir()
            (d / "import" / "a.csv").write_text(
                m.entries_to_csv(CsvTests().rows("bbbbbb222222")) + "мусор,строка\n", encoding="utf-8")
            r = app.assistant.handle_full("/initiative import")
            self.assertTrue(app.assistant.permissions.pending)  # Nothing written before confirmation
            self.assertFalse((d / "dataset.csv").exists())
            self.assertTrue(r.buttons)
            n = next(iter(app.assistant.permissions.pending))
            out = app.assistant.handle(f"/yes {n}")
            self.assertIn("новых записей 3", out)
            self.assertIn("отброшено 1", out)
            self.assertTrue((d / "dataset.csv").exists())
            self.assertTrue((d / "journal.log").exists())
            again = app.assistant.handle_full("/initiative export")
            self.assertEqual(again.text, "Данные инициативы: 3 записей.")

    def test_owner_message_resolves_pending_outcome(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            d = self.mod_dir(app)
            now = dt.datetime.now()
            e = dict(ts=(now - dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M"), hour=now.hour,
                     counters={"disk": 1}, score=2.0, threshold=0.8, category="disk", outcome="pending",
                     source="aaaaaa111111")
            m.write_log(d / "log.jsonl", [e])
            app.assistant.handle("привет")
            self.assertEqual(m.read_log(d / "log.jsonl")[0]["outcome"], "fast")
            self.assertTrue(m.load_json(d / "state.json", {}).get("owner_ts"))

    def test_job_sends_once_and_logs_without_text(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            sent = []
            app.registry.notify = lambda text, urgent=False: sent.append(text)
            d = self.mod_dir(app)
            (d / "config.json").write_text('{"night": "00:00-00:00", "day_factor": {}, "low_gb": 99999999}',
                                           encoding="utf-8")
            job = next(j for j in app.registry.jobs if j.module_id == "initiative")
            job.fn()
            job.fn()
            self.assertEqual(len(sent), 1)  # Second pass: deduplicated and throttled
            log = m.read_log(d / "log.jsonl")
            self.assertEqual(len(log), 1)
            self.assertEqual(log[0]["outcome"], "pending")
            self.assertNotIn("ГБ", (d / "log.jsonl").read_text(encoding="utf-8"))
            self.assertRegex(log[0]["source"], r"^[0-9a-f]{12}$")

    def test_config_set_and_mute_commands(self):
        with tempfile.TemporaryDirectory() as t:
            app = self.app(t)
            cfg_out = app.assistant.handle("/initiative config")
            self.assertIn("Настройки инициативы", cfg_out)
            self.assertIn("01:00-10:00 (системные)", cfg_out)

            # Changing system quiet_hours is picked up automatically by initiative
            app.assistant.handle("/style quiet_hours 02:00-09:00")
            self.assertIn("02:00-09:00 (системные)", app.assistant.handle("/initiative config"))

            # Local override and reset back to system setting
            self.assertIn("23:00-08:30", app.assistant.handle("/initiative set night 23:00-08:30"))
            self.assertIn("23:00-08:30 (переопределено)", app.assistant.handle("/initiative config"))
            self.assertIn("системные", app.assistant.handle("/initiative set night system"))
            self.assertIn("02:00-09:00 (системные)", app.assistant.handle("/initiative config"))
            self.assertIn("23:00-08:30", app.assistant.handle("/initiative set night 23:00-08:30"))
            self.assertIn("1.5", app.assistant.handle("/initiative set threshold 1.5"))
            self.assertIn("2.5", app.assistant.handle("/initiative set weight.disk 2.5"))
            self.assertIn("диапазон", app.assistant.handle("/initiative set night ерунда"))

            saved = m.load_json(self.mod_dir(app) / "config.json", {})
            self.assertEqual(saved["night"], "23:00-08:30")
            self.assertEqual(saved["threshold"], 1.5)
            self.assertEqual(saved["weights"]["disk"], 2.5)

            muted = app.assistant.handle("/initiative mute 3")
            self.assertIn("паузу", muted)
            self.assertTrue(m.load_json(self.mod_dir(app) / "config.json", {}).get("mute_until"))
            unmuted = app.assistant.handle("/initiative mute off")
            self.assertIn("снята", unmuted)
            self.assertEqual(m.load_json(self.mod_dir(app) / "config.json", {}).get("mute_until"), "")


if __name__ == "__main__":
    unittest.main()

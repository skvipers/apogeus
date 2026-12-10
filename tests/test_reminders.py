"""Тесты модуля «Напоминания» без сети."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import zoneinfo

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import load_module, quiet_home

D = dt.date


class RemindersTest(unittest.TestCase):
    def setUp(self):
        self.m = load_module("reminders")
        self.today = D(2026, 11, 4)

    def item(self, date, before=(7, 1), sent=()):
        return {"id": 1, "date": date, "title": "Решение об уходе", "before": list(before), "sent": list(sent)}

    def test_parse_dates(self):
        p = self.m.parse_date
        self.assertEqual(p("2027-01-15", self.today), D(2027, 1, 15))
        self.assertEqual(p("15.01.2027", self.today), D(2027, 1, 15))
        self.assertEqual(p("15.01", self.today), D(2027, 1, 15))   # Year omitted -> nearest future date
        self.assertEqual(p("04.11", self.today), D(2026, 11, 4))   # Today -> current year
        self.assertIsNone(p("31.02.2027", self.today))
        self.assertIsNone(p("завтра", self.today))

    def test_parse_add(self):
        d, title, before = self.m.parse_add("15.01.2027 Решение об уходе за 30,7,1", self.today)
        self.assertEqual((d, title, before), (D(2027, 1, 15), "Решение об уходе", [30, 7, 1]))
        _, title, before = self.m.parse_add("15.01.2027 Срок отработки", self.today)
        self.assertEqual((title, before), ("Срок отработки", [7, 1]))
        self.assertIsInstance(self.m.parse_add("15.01.2027", self.today), str)
        self.assertIsInstance(self.m.parse_add("мусор текст", self.today), str)
        self.assertIsInstance(self.m.parse_add("15.01.2027 x за 0", self.today), str)
        self.assertIsInstance(self.m.parse_add("15.01.2027 x за 9999", self.today), str)

    def test_due_on_offsets_and_day(self):
        st = {"items": [self.item("2026-11-11")]}
        msgs = self.m.due_messages(st, D(2026, 11, 4))          # Exactly 7 days ahead
        self.assertEqual(len(msgs), 1)
        self.assertIn("Через 7 дн.", msgs[0][0])
        self.assertEqual(self.m.due_messages(st, D(2026, 11, 4)), [])  # Do not send twice
        self.assertEqual(self.m.due_messages(st, D(2026, 11, 8)), [])  # Quiet between thresholds
        self.assertEqual(len(self.m.due_messages(st, D(2026, 11, 10))), 1)  # 1 day ahead
        day = self.m.due_messages(st, D(2026, 11, 11))
        self.assertEqual(day[0], ("Сегодня: Решение об уходе", True))
        self.assertTrue(st["items"][0]["done"])
        self.assertEqual(self.m.due_messages(st, D(2026, 11, 12)), [])

    def test_downtime_gives_one_message(self):
        st = {"items": [self.item("2026-11-11", before=(30, 7, 1))]}
        msgs = self.m.due_messages(st, D(2026, 11, 10))  # Service was down: 30-day and 7-day thresholds were missed
        self.assertEqual(len(msgs), 1)
        self.assertEqual(self.m.due_messages(st, D(2026, 11, 10)), [])

    def test_missed_day_reported_once(self):
        st = {"items": [self.item("2026-11-01")]}
        msgs = self.m.due_messages(st, self.today)
        self.assertIn("Срок прошёл 3 дн.", msgs[0][0])
        self.assertEqual(self.m.due_messages(st, self.today), [])

    def test_prune_and_plural(self):
        st = {"items": [{**self.item("2026-01-01"), "done": "2026-01-01"},
                        {**self.item("2026-11-01"), "id": 2, "done": "2026-11-01"}, self.item("2027-01-01")]}
        self.m.prune(st, self.today)
        self.assertEqual(len(st["items"]), 2)
        self.assertEqual([self.m.plural_days(n) for n in (1, 2, 5, 11, 21)],
                         ["1 день", "2 дня", "5 дней", "11 дней", "21 день"])

    # --- timed reminders ---
    def now(self, h=12, m=0, day=10):
        return dt.datetime(2026, 11, day, h, m, tzinfo=self.m.owner_tz("Europe/Minsk", 3))

    def test_owner_tz_explicit_and_system_default(self):
        self.assertEqual(self.m.utc_label(self.now()), "UTC+3")
        sys_off = dt.datetime.now().astimezone().utcoffset()
        self.assertEqual(dt.datetime.now(self.m.owner_tz()).utcoffset(), sys_off)
        self.assertEqual(dt.datetime.now(self.m.owner_tz("local")).utcoffset(), sys_off)

    def test_owner_tz_portable_offsets_without_tzdata(self):
        with patch.object(zoneinfo, "ZoneInfo", side_effect=zoneinfo.ZoneInfoNotFoundError("no tzdata")), \
                patch.object(zoneinfo, "available_timezones", return_value=set()):
            self.assertEqual(self.m.utc_label(dt.datetime(2026, 11, 10, 12, tzinfo=self.m.owner_tz("UTC"))), "UTC+0")
            self.assertEqual(self.m.utc_label(dt.datetime(2026, 11, 10, 12, tzinfo=self.m.owner_tz("UTC+03:00"))), "UTC+3")
            self.assertEqual(self.m.utc_label(dt.datetime(2026, 11, 10, 12, tzinfo=self.m.owner_tz("UTC-05:30"))), "UTC-5:30")
            self.assertEqual(self.m.utc_label(dt.datetime(2026, 11, 10, 12, tzinfo=self.m.owner_tz("Etc/GMT-3"))), "UTC+3")
            self.assertEqual(self.m.utc_label(dt.datetime(2026, 11, 10, 12, tzinfo=self.m.owner_tz("Etc/GMT+5"))), "UTC-5")
            self.assertEqual(self.m.utc_label(dt.datetime(2026, 11, 10, 12, tzinfo=self.m.owner_tz("Etc/GMT-14"))), "UTC+14")
            with self.assertRaises(ValueError):
                self.m.owner_tz("UTC+25:00")
            # Explicit offset in config.json still works as a fallback for an IANA name
            fb = self.m.owner_tz("America/New_York", -5)
            self.assertEqual(self.m.utc_label(dt.datetime(2026, 11, 10, 12, tzinfo=fb)), "UTC-5")

    def test_owner_tz_unresolved_iana_reports_actionable_error(self):
        with patch.object(zoneinfo, "ZoneInfo", side_effect=zoneinfo.ZoneInfoNotFoundError("no tzdata")), \
                patch.object(zoneinfo, "available_timezones", return_value=set()):
            with self.assertRaises(ValueError) as ctx:
                self.m.owner_tz("America/New_York")
            msg = str(ctx.exception)
            self.assertIn("America/New_York", msg)
            self.assertIn("tzdata", msg)
            self.assertIn("UTC+03:00", msg)
            self.assertIn("utc_offset_hours", msg)

            with tempfile.TemporaryDirectory() as t:
                cfg = Path(t) / "config" / "apogeus.toml"
                cfg.parent.mkdir(parents=True, exist_ok=True)
                cfg.write_text('[instance]\ntimezone = "America/New_York"\n', encoding="utf-8")
                app = App(quiet_home(t), provider=EchoProvider())
                rem_errors = [e for e in app.registry.errors if e.startswith("reminders:")]
                self.assertEqual(len(rem_errors), 1)
                self.assertIn("America/New_York", rem_errors[0])
                self.assertIn("tzdata", rem_errors[0])
                self.assertNotIn("remind", app.registry.commands)

            with tempfile.TemporaryDirectory() as t:
                home = Path(t) / "data" / "modules" / "reminders"
                home.mkdir(parents=True, exist_ok=True)
                (home / "config.json").write_text(
                    json.dumps({"tz": "America/New_York", "utc_offset_hours": -5}), encoding="utf-8"
                )
                app = App(quiet_home(t), provider=EchoProvider())
                self.assertEqual([e for e in app.registry.errors if e.startswith("reminders:")], [])
                r = app.registry.commands["remind"].handler("завтра 18:00 Отчёт")
                self.assertIn("в 18:00 (UTC-5, America/New_York)", r)

        with patch.object(zoneinfo, "ZoneInfo", side_effect=zoneinfo.ZoneInfoNotFoundError("unknown")), \
                patch.object(zoneinfo, "available_timezones", return_value={"UTC"}):
            with self.assertRaises(ValueError) as ctx:
                self.m.owner_tz("Invalid/Zone")
            self.assertIn("Неизвестный часовой пояс", str(ctx.exception))

    def test_parse_timed_forms(self):
        p = self.m.parse_timed
        r = p("18:00 Отправить Тёме трекер", self.now(12))          # Still ahead -> today
        self.assertEqual((r["date"], str(r["time"]), r["repeat"]), (D(2026, 11, 10), "18:00:00", None))
        self.assertEqual(p("18:00 x", self.now(19))["date"], D(2026, 11, 11))   # Already passed -> tomorrow
        self.assertEqual(p("завтра в 9:30 x", self.now())["date"], D(2026, 11, 11))
        self.assertEqual(p("15.01.2027 18:00 x", self.now())["date"], D(2027, 1, 15))
        self.assertIn("уже прошло", p("сегодня 11:00 x", self.now(12)))
        self.assertIn("Формат ЧЧ:ММ", p("25:00 x", self.now()))
        self.assertIn("Нужен текст", p("18:00", self.now()))
        self.assertIsNone(p("15.01.2027 Решение об уходе за 30,7,1", self.now()))  # Legacy date-only format — not matched here
        self.assertIsNone(p("мусор", self.now()))

    def test_parse_repeat(self):
        p = self.m.parse_timed
        r = p("каждый день 18:00 x", self.now(12))
        self.assertEqual((r["date"], r["repeat"]), (D(2026, 11, 10), list(range(7))))
        r = p("по будням 9:00 x", self.now(12, day=13))             # Fri 13.11 past 9:00 -> Mon 16.11
        self.assertEqual((r["date"], r["repeat"]), (D(2026, 11, 16), list(range(5))))
        r = p("каждый вторник 18:00 x", self.now())                 # 2026-11-10 is Tuesday
        self.assertEqual(r["date"], D(2026, 11, 10))
        self.assertEqual(p("каждую пятницу 18:00 x", self.now())["repeat"], [4])
        self.assertIn("Нужно время", p("каждый день x", self.now()))
        self.assertIn("день недели", p("каждый абв 18:00 x", self.now()))
        self.assertEqual(self.m.repeat_label([2]), "каждую среду")

    def timed_item(self, date="2026-11-10", time="18:00", repeat=None):
        return {"id": 1, "date": date, "time": time, "title": "Трекер", "repeat": repeat}

    def test_due_timed_once(self):
        st = {"items": [self.timed_item()]}
        self.assertEqual(self.m.due_timed(st, self.now(17, 59)), [])
        out = self.m.due_timed(st, self.now(18, 1))
        self.assertEqual([o[1] for o in out], ["⏰ Трекер"])
        self.assertTrue(st["items"][0]["done"])
        self.assertEqual(self.m.due_timed(st, self.now(18, 2)), [])   # Do not send twice

    def test_due_timed_late_note(self):
        st = {"items": [self.timed_item()]}
        out = self.m.due_timed(st, self.now(20, 0))
        self.assertIn("пропущено в 18:00", out[0][1])

    def test_due_timed_repeat_advances_once(self):
        st = {"items": [self.timed_item(repeat=list(range(7)))]}
        out = self.m.due_timed(st, self.now(18, 0, day=14))       # Service was down for 4 days
        self.assertEqual(len(out), 1)
        self.assertEqual(st["items"][0]["date"], "2026-11-15")
        self.assertFalse(st["items"][0].get("done"))
        self.assertEqual(self.m.due_timed(st, self.now(18, 5, day=14)), [])

    def test_snooze_fires_later(self):
        st = {"items": [{**self.timed_item(), "done": "2026-11-10", "snooze_until": "2026-11-10T18:15:00+03:00"}]}
        self.assertEqual(self.m.due_timed(st, self.now(18, 10)), [])
        out = self.m.due_timed(st, self.now(18, 16))
        self.assertEqual(len(out), 1)
        self.assertNotIn("snooze_until", st["items"][0])

    def test_tz_check(self):
        own = self.now()
        sys_off = dt.datetime.now().astimezone().utcoffset()
        same = dt.datetime(2026, 11, 10, 12, tzinfo=dt.timezone(sys_off))
        self.assertIsNone(self.m.tz_check(same))
        other = dt.datetime(2026, 11, 10, 12, tzinfo=dt.timezone(sys_off + dt.timedelta(hours=1)))
        self.assertIn("не совпадает", self.m.tz_check(other))
        self.assertIn("UTC+3", self.m.render({"items": [self.timed_item()]}, own.date(), own))

    def test_timed_commands_and_log(self):
        with tempfile.TemporaryDirectory() as t:
            cfg = Path(t) / "config" / "apogeus.toml"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text('[instance]\ntimezone = "UTC+03:00"\n', encoding="utf-8")
            app = App(quiet_home(t), provider=EchoProvider())
            cmds = app.registry.commands
            r = cmds["remind"].handler("завтра 18:00 Отправить отчёт")
            self.assertIn("в 18:00 (UTC+3)", r)
            self.assertIn("Отправить отчёт", r)
            r = cmds["remind"].handler("каждый день 9:00 Зарядка")
            self.assertIn("каждый день в 09:00", r)
            self.assertIn("18:00", cmds["reminders"].handler(""))
            self.assertIn("Отложил на 15 минут", cmds["remind"].handler("snooze 1"))
            self.assertIn("Нет напоминания", cmds["remind"].handler("snooze 99"))
            log = (Path(t) / "data" / "modules" / "reminders" / "reminders.log").read_text(encoding="utf-8")
            self.assertIn("create #1", log)
            self.assertIn("snooze #1", log)

    def test_job_fires_with_button_and_warns_tz(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider())
            sent, notes = [], []
            app.registry.report = lambda text, name, svg, buttons: sent.append((text, buttons))
            app.registry.notify = lambda text, urgent=False: notes.append(text)
            home = Path(t) / "data" / "modules" / "reminders"
            past = (dt.datetime.now(self.m.owner_tz()) - dt.timedelta(minutes=1))
            (home / "reminders.json").write_text(json.dumps({"next": 2, "items": [
                {"id": 1, "date": past.date().isoformat(), "time": past.strftime("%H:%M"), "title": "Трекер", "repeat": None}]}),
                encoding="utf-8")
            job = [j for j in app.registry.jobs if j.module_id == "reminders"][0]
            job.fn()
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "⏰ Трекер")
            self.assertEqual(sent[0][1], [("/remind snooze 1", "Отложить на 15 минут")])
            log = (home / "reminders.log").read_text(encoding="utf-8")
            self.assertIn("start пояс", log)
            self.assertIn("fire #1", log)
            job.fn()
            self.assertEqual(len(sent), 1)

    def _start_job(self, t):
        app = App(quiet_home(t), provider=EchoProvider())
        notes = []
        app.registry.notify = lambda text, urgent=False: notes.append(text)
        job = [j for j in app.registry.jobs if j.module_id == "reminders"][0]
        job.fn()
        return notes

    def test_tz_warning_once_per_pc_zone(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(t) / "data" / "modules" / "reminders"
            home.mkdir(parents=True, exist_ok=True)
            # Owner timezone UTC+14 is guaranteed to differ from host timezone
            (home / "config.json").write_text(json.dumps({"tz": "Etc/GMT-14", "utc_offset_hours": 14}), encoding="utf-8")
            pc = self.m.utc_label(dt.datetime.now().astimezone())
            self.assertEqual(len(self._start_job(t)), 1)           # First startup: emit warning
            self.assertEqual(json.loads((home / "tz_ack.json").read_text(encoding="utf-8"))["pc_tz"], pc)
            self.assertEqual(self._start_job(t), [])               # Quiet after update
            log = (home / "reminders.log").read_text(encoding="utf-8")
            self.assertIn("tz_ack записано", log)
            self.assertIn("tz_ack известно", log)
            (home / "tz_ack.json").write_text(json.dumps({"pc_tz": "UTC+99"}), encoding="utf-8")
            self.assertEqual(len(self._start_job(t)), 1)           # Host timezone changed — warn again
            (home / "tz_ack.json").write_text("{битый", encoding="utf-8")
            self.assertEqual(len(self._start_job(t)), 1)           # Corrupted file does not silence the warning

    def test_commands_in_app(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider())
            self.assertEqual(app.registry.errors, [])
            self.assertIn("reminders", app.registry.manifests)
            cmds = {k: type("C", (), {"fn": staticmethod(v.handler)}) for k, v in app.registry.commands.items()}
            future = (dt.date.today() + dt.timedelta(days=40)).strftime("%d.%m.%Y")
            r = cmds["remind"].fn(f"{future} Договорённость с работодателем за 30,7")
            self.assertIn("Записал №1", r)
            self.assertIn("Договорённость", cmds["reminders"].fn(""))
            self.assertIn("в прошлом", cmds["remind"].fn("01.01.2020 старое"))
            self.assertIn("Отменил №1", cmds["unremind"].fn("1"))
            self.assertIn("Нет активного", cmds["unremind"].fn("1"))
            self.assertIn("нет", cmds["reminders"].fn(""))


if __name__ == "__main__":
    unittest.main()

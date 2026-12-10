"""Тесты системной службы календарей (modules/calendar/): изоляция календарей, сервисы, повторы, команды и сигналы."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

try:
    from aiohttp.test_utils import TestClient, TestServer
    from bridge.server import application
    _HAS_AIOHTTP = True
except ImportError:
    _HAS_AIOHTTP = False

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from apogeus.runtime.notifier import BulletinText
from tests.test_modules import load_module, quiet_home

m = load_module("calendar")


class CalendarCoreTests(unittest.TestCase):
    def test_isolation_between_calendars(self):
        st = m.empty_state()
        m.ensure_calendar(st, "work", name="Рабочий", owner="mod_work")
        m.ensure_calendar(st, "sport", name="Спорт", owner="mod_sport")

        e1 = m.add_event(st, "work", "Созвон", "2026-11-27T10:00", key="sync")
        e2 = m.add_event(st, "sport", "Пробежка", "2026-11-27T10:00", key="sync")
        self.assertNotEqual(e1["id"], e2["id"])

        # Deduplicate by key strictly within a single calendar
        e1_upd = m.add_event(st, "work", "Созвон обновлённый", "2026-11-27T11:00", key="sync")
        self.assertEqual(e1_upd["id"], e1["id"])
        self.assertEqual(len(m.query_events(st, calendar="work", date_from="2026-11-27", date_to="2026-11-27")), 1)
        self.assertEqual(
            m.query_events(st, calendar="sport", date_from="2026-11-27", date_to="2026-11-27")[0]["title"],
            "Пробежка",
        )

        # Deleting with another calendar's name leaves the entry untouched
        self.assertIsNone(m.delete_event(st, e1["id"], calendar="sport"))
        self.assertEqual(len(st["events"]), 2)

        # Clearing one calendar does not affect others
        self.assertEqual(m.clear_calendar(st, "work"), 1)
        self.assertEqual(len(m.query_events(st, calendar="work", date_from="2026-11-27", date_to="2026-11-27")), 0)
        self.assertEqual(len(m.query_events(st, calendar="sport", date_from="2026-11-27", date_to="2026-11-27")), 1)

    def test_recurrence_expansion(self):
        st = m.empty_state()
        m.add_event(st, "personal", "Зарядка", "2026-11-26T08:00", recur="daily")
        m.add_event(st, "personal", "Планёрка", "2026-11-26T10:00", recur="weekdays")
        # 26 Thu, 27 Fri, 28 Sat, 29 Sun
        evs = m.query_events(st, calendar="personal", date_from="2026-11-26", date_to="2026-11-29")
        daily = [e for e in evs if e["title"] == "Зарядка"]
        weekdays = [e for e in evs if e["title"] == "Планёрка"]
        self.assertEqual(len(daily), 4)
        self.assertEqual([e["occ_date"] for e in weekdays], ["2026-11-26", "2026-11-27"])


class CalendarAppTests(unittest.TestCase):
    def _app(self, t: str, now: dt.datetime | None = None) -> App:
        app = App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)
        if now is not None:
            app.registry.clock = lambda: now
        return app

    def test_commands_services_and_upcoming_signal(self):
        now = dt.datetime(2026, 11, 26, 14, 40)
        with tempfile.TemporaryDirectory() as t:
            app = self._app(t, now=now)
            self.assertEqual([e for e in app.registry.errors if "calendar" in e], [])

            # Default calendar list
            lst = app.assistant.handle("/calendar list")
            self.assertIn("Личный [personal]", lst)
            self.assertIn("Система [system]", lst)

            # Create a new calendar and add events
            self.assertIn("готов", app.assistant.handle("/calendar new work Рабочий"))
            self.assertIn("Добавил #1", app.assistant.handle("/calendar add work сегодня 15:00 Релиз"))
            self.assertIn("Добавил #2", app.assistant.handle("/calendar add завтра 12:00 Обед"))

            # Filtering by a specific calendar hides events from other calendars
            work_view = app.assistant.handle("/calendar work")
            self.assertIn("Релиз", work_view)
            self.assertNotIn("Обед", work_view)

            # Inter-module services (another module creates its own isolated calendar)
            rec = app.registry.call_service("calendar.ensure", "fitness", name="Фитнес", owner="custom_mod")
            self.assertEqual(rec["id"], "fitness")
            ev = app.registry.call_service("calendar.add", "fitness", "Тренировка", "2026-11-27T18:00", source="custom_mod")
            self.assertEqual(ev["calendar"], "fitness")
            fit_events = app.registry.call_service("calendar.events", calendar="fitness")
            self.assertEqual([e["title"] for e in fit_events], ["Тренировка"])

            # Settings via commands and config:calendar
            self.assertIn("Настройки календаря", app.assistant.handle("/calendar config"))
            self.assertIn("15", app.assistant.handle("/calendar set default_remind_min 15"))
            self.assertEqual(app.registry.providers["config:calendar"]()["default_remind_min"], 15)

            # Model tool calendar_list
            tool_out = app.registry.run_tool("calendar_list", "work 7")
            self.assertIn("Релиз", tool_out)
            self.assertNotIn("Тренировка", tool_out)

            # Background check for upcoming events emits an initiative signal (event at 15:00, now 14:40, remind_min=30)
            job = next(j for j in app.registry.jobs if j.module_id == "calendar")
            job.fn()
            app.registry.dispatch_events()
            st_init = json.loads((Path(t) / "data" / "modules" / "initiative" / "state.json").read_text(encoding="utf-8"))
            self.assertTrue(any("Релиз" in p["text"] and p["cat"] == "deadline" for p in st_init["pending"]))

            # Delete event
            self.assertIn("Удалил #1", app.assistant.handle("/calendar del 1"))
            self.assertIn("событий нет", app.assistant.handle("/calendar work"))


class CalendarOwnerApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_briefing_schedule_preview_and_restart(self):
        now = dt.datetime(2027, 1, 4, 8, 15)  # Monday
        with tempfile.TemporaryDirectory() as home:
            path = Path(quiet_home(home)) / "data/modules/calendar"
            path.mkdir(parents=True, exist_ok=True)
            (path / "briefing_schedule.json").write_text(json.dumps({
                "enabled": True, "start": "2027-01-04"}), encoding="utf-8")
            sent = []
            def start():
                app = App(home, provider=EchoProvider("ok"), send=lambda _: None)
                app.registry.clock = lambda: now
                app.registry.notify = lambda text, urgent=False: sent.append(text)
                return app
            app = start()
            for setting in ("briefing_days пн,ср", "briefing_time 08:15", "briefing_every_weeks 2"):
                self.assertIn("Сохранил", app.assistant.handle("/calendar set " + setting))
            events = app.registry.call_service("calendar.events", calendar="system",
                                               date_from="2027-01-04", date_to="2027-01-18")
            self.assertEqual([ev["occ_start"] for ev in events],
                             ["2027-01-04T08:15", "2027-01-06T08:15", "2027-01-18T08:15"])
            def tick(app):
                next(j for j in app.registry.jobs if j.name == "scheduled_briefing").fn()
            tick(app)  # No forecast — retry remains possible
            proposal = app.proposals.add("Новая сборка", "описание", "owner")
            app.proposals.update(proposal["id"], status="ready")
            app.registry.providers["workspace.projects"] = lambda: [
                {"name": "Архив", "open_decisions": [{"text": "Выбрать формат"}, {"text": "Закрыто", "resolved": True}]}]
            app.registry.call_service("calendar.add", "personal", "Созвон", "2027-01-04T13:15")
            app.registry.services["leisure.ride_briefing"] = ("leisure", lambda _: ("Прогноз", []))
            preview = app.assistant.handle("/briefing")
            self.assertIsInstance(preview, BulletinText)
            for entry in ("Готово к проверке", "Новая сборка", "Архив — Выбрать формат", "13:15 · Созвон"):
                self.assertIn(entry, preview)
            self.assertNotIn("Закрыто", preview)
            self.assertIn("Прогноз", preview)
            self.assertIn("4 января · Выпуск 001", preview)
            self.assertEqual(sent, [])
            tick(app)
            app = start()
            app.registry.services["leisure.ride_briefing"] = ("leisure", lambda _: ("Повтор", []))
            tick(app)
            self.assertEqual(sent, [preview])
            self.assertIsInstance(sent[0], BulletinText)
            self.assertIn("4 января · Выпуск 001", app.assistant.handle("/briefing"))

    @unittest.skipUnless(_HAS_AIOHTTP, "aiohttp not installed")
    async def test_range_combines_calendar_occurrences_and_plugin_events(self):
        with tempfile.TemporaryDirectory() as home:
            app = App(quiet_home(home), provider=EchoProvider("ok"), send=lambda _: None)
            app.registry.call_service(
                "calendar.add", "personal", "Trip", "2026-11-25",
                end="2026-11-27", all_day=True,
            )

            def calendar_feed(start, end):
                self.assertEqual((start, end), (dt.date(2026, 11, 27), dt.date(2026, 11, 29)))
                return {"calendars": [{"id": "test:team"}], "events": [{
                    "id": "meeting", "calendar_id": "test:team",
                    "title": "Team meeting", "start": "2026-11-27T09:30",
                }]}

            app.registry.services["calendar_view.team"] = ("team", calendar_feed)
            core = SimpleNamespace(store=object(), registry=app.registry)
            token = "t" * 32
            async with TestClient(TestServer(application(core, token))) as client:
                url = "/api/v1/calendar?from=2026-11-27&to=2026-11-29"
                self.assertEqual((await client.get(url)).status, 401)
                headers = {"Authorization": f"Bearer {token}"}
                response = await client.get(url, headers=headers)
                self.assertEqual(response.status, 200)
                view = await response.json()
                self.assertEqual({source["id"] for source in view["calendars"]}, {
                    "aethon:calendar:personal", "aethon:calendar:system", "test:team",
                })
                self.assertEqual([(event["title"], event["start"]) for event in view["events"]], [
                    ("Trip", "2026-11-25"), ("Team meeting", "2026-11-27T09:30"),
                ])
                self.assertEqual(view["events"][0]["end"], "2026-11-27")
                response = await client.get(
                    "/api/v1/calendar?from=2026-01-01&to=2026-12-31", headers=headers,
                )
                self.assertEqual(response.status, 422)


if __name__ == "__main__":
    unittest.main()

"""Тесты встроенных модулей без сети."""
import datetime as dt
import importlib.util
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from apogeus.app import App, RELEASE_DIR
from apogeus.modsystem import find_module_dir
from apogeus.llm.providers import EchoProvider


def quiet_home(path):
    """Тестовый дом: модуль «Проекты» не сканирует реальные диски."""
    d = Path(path) / "data" / "modules" / "projects"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text('{"roots": []}', encoding="utf-8")
    return path


def load_module(mid):
    spec = importlib.util.spec_from_file_location(f"t_{mid}", find_module_dir(RELEASE_DIR / "modules", mid) / "module.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def hourly(day, temps, precip=None, prob=None, wind=None):
    n = len(temps)
    return {"time": [f"{day}T{h:02d}:00" for h in range(n)], "temperature_2m": temps,
            "precipitation": precip or [0.0] * n, "precipitation_probability": prob or [0] * n,
            "wind_speed_10m": wind or [2.0] * n}


class LeisureTests(unittest.TestCase):
    m = load_module("leisure")

    def test_ride_window_dry_warm(self):
        h = hourly("2026-11-05", [10.0] * 24)
        self.assertEqual(self.m.ride_windows(h), [("2026-11-05", 10, 21, 10.0)])

    def test_rain_blocks_and_road_dries_two_hours(self):
        precip = [0.0] * 24
        precip[14] = 1.0
        w = self.m.ride_windows(hourly("2026-11-05", [10.0] * 24, precip=precip))
        self.assertEqual([(a, b) for _, a, b, _ in w], [(10, 14), (17, 21)])

    def test_cold_windy(self):
        self.assertEqual(self.m.ride_windows(hourly("2026-11-05", [2.0] * 24)), [])
        self.assertEqual(self.m.ride_windows(hourly("2026-11-05", [10.0] * 24, wind=[12.0] * 24)), [])

    def test_wind_chill_blocks_window(self):
        # +5C and 7 m/s: feels below 1C -> no window; calm wind -> window
        self.assertLess(self.m.feels_like(6.0, 7.0), 5.0)
        self.assertEqual(self.m.feels_like(15.0, 7.0), 15.0)
        self.assertEqual(self.m.feels_like(6.0, 1.0), 6.0)
        self.assertEqual(self.m.ride_windows(hourly("2026-11-05", [5.0] * 24, wind=[7.0] * 24)), [])

    def test_real_ride_conditions_make_a_window(self):
        # Nov 4 ride at +5.7C and 3.8 m/s (feels ~+3C) counts as a ride window, not a rejection
        w = self.m.ride_windows(hourly("2026-11-05", [5.7] * 24, wind=[3.8] * 24))
        self.assertEqual([(d, a, b) for d, a, b, _t in w], [("2026-11-05", 10, 21)])
        strict = {**self.m.RIDE, "min_feels": 5.0}
        self.assertEqual(self.m.ride_windows(hourly("2026-11-05", [5.7] * 24, wind=[3.8] * 24), strict), [])
        w = self.m.ride_windows(hourly("2026-11-05", [6.0] * 24, wind=[1.0] * 24))
        self.assertEqual(w, [("2026-11-05", 10, 21, 6.0)])

    def test_gusts_block_window(self):
        h = hourly("2026-11-05", [12.0] * 24)
        h["wind_gusts_10m"] = [20.0] * 24
        self.assertEqual(self.m.ride_windows(h), [])
        h["wind_gusts_10m"] = [9.0] * 24
        self.assertEqual(len(self.m.ride_windows(h)), 1)

    def test_day_label(self):
        today = dt.date(2026, 11, 4)
        self.assertEqual(self.m.day_label("2026-11-04", today), "сегодня")
        self.assertEqual(self.m.day_label("2026-11-05", today), "завтра")
        self.assertEqual(self.m.day_label("2026-11-07", today), "сб 07.11")


class BriefingTests(unittest.TestCase):
    m = load_module("leisure")
    today = dt.date(2026, 11, 4)

    def test_silent_when_nothing_to_say(self):
        self.assertIsNone(self.m.build([], self.today))

    def test_windows_today_tomorrow_only(self):
        wins = [("2026-11-04", 8, 12, 9.0), ("2026-11-04", 15, 19, 10.0),
                ("2026-11-05", 10, 21, 12.0), ("2026-11-07", 10, 21, 12.0)]
        text = self.m.build(wins, self.today, now_hour=16)
        self.assertNotIn("Правки", text)
        self.assertIn("сегодня 17–19", text)   # Morning window passed; start shifted past current hour
        self.assertIn("завтра 10–21", text)
        self.assertNotIn("08–12", text)
        self.assertNotIn("сб", text)

    def test_command_reads_sibling_data_and_reports_stale_sources(self):
        import time
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)
            run = app.registry.commands["briefing"].handler
            self.assertIn("нет прогноза", run(""))  # Do not misreport a silent source as 'nothing to say'
            since = (dt.date.today() - dt.timedelta(days=20)).isoformat()
            d = Path(t) / "data" / "modules" / "projects"
            (d / "repos.json").write_text(json.dumps({"ts": time.time(), "repos": [
                {"name": "strange", "dirty": 4, "dirty_since": since}]}), encoding="utf-8")
            out = run("")
            self.assertNotIn("strange", out)  # Projects with dirty edits are excluded from the summary
            self.assertNotIn("Правки без коммита", out)

    def test_briefing_uses_ride_snapshot_provider(self):
        import time
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)
            tomorrow = (dt.date.today() + dt.timedelta(days=1)).isoformat()
            ldir = Path(t) / "data" / "modules" / "leisure"
            (ldir / "forecast.json").write_text(
                json.dumps({"ts": time.time(), "hourly": hourly(tomorrow, [10.0] * 24)}), encoding="utf-8")
            out = app.registry.commands["briefing"].handler("")
            self.assertIn("завтра 10–21", out)
            # Custom /ride thresholds are picked up via ride_snapshot without reading leisure files
            (ldir / "config.json").write_text(json.dumps({"ride": {"min_temp": 15.0}}), encoding="utf-8")
            out_strict = app.registry.commands["briefing"].handler("")
            self.assertEqual(out_strict, "Сказать нечего.")

    def test_briefing_tolerates_disabled_leisure(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(quiet_home(t))
            cfg = home / "config" / "apogeus.toml"
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text('[modules]\ndisabled = ["leisure"]\n', encoding="utf-8")
            app = App(home, provider=EchoProvider("ok"), send=lambda x: None)
            self.assertNotIn("leisure", app.registry.manifests)
            self.assertIsNone(app.registry.providers.get("ride_snapshot"))
            self.assertIn("нет прогноза", app.registry.commands["briefing"].handler(""))


class ContextTests(unittest.TestCase):
    def test_games_context_reaches_model(self):
        with tempfile.TemporaryDirectory() as t:
            p = EchoProvider("ok")
            app = App(quiet_home(t), provider=p, send=lambda x: None)
            app.assistant.handle("/games add Каркассон 2-5 45")
            app.assistant.handle("во что сыграть вечером втроём?")
            system, _ = p.calls[-1]
            self.assertIn("Каркассон", system)
            self.assertIn("/games", system)  # Module commands are visible to the model
            app.assistant.handle("привет")
            system, _ = p.calls[-1]
            self.assertNotIn("Настолки владельца", system)  # Off-topic — omit context

    def test_broken_context_provider_does_not_break_dialog(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)
            app.registry.contexts.append(("bad", lambda q: 1 / 0))
            self.assertEqual(app.assistant.handle("привет"), "ok")
            self.assertTrue(any("bad.context" in e for e in app.registry.errors))


class InitiativeTests(unittest.TestCase):
    m = load_module("initiative")
    NOW = dt.datetime(2026, 11, 4, 18, 0)

    def state(self):
        return self.m.fresh_state({}, "2026-11-04")

    def test_stale_proposal_only_after_a_day_and_only_ready(self):
        now = self.NOW.timestamp()
        ps = [{"id": 1, "title": "А", "status": "ready", "ready_ts": now - 25 * 3600, "build": "b1"},
              {"id": 2, "title": "Б", "status": "ready", "ready_ts": now - 3 * 3600},
              {"id": 3, "title": "В", "status": "building", "ready_ts": now - 50 * 3600}]
        got = self.m.trigger_stale_proposals(ps, now)
        self.assertEqual([k for k, _ in got], ["stale:1:b1"])
        self.assertIn("/ship 1", got[0][1])

    def test_stale_falls_back_to_started_plus_minutes(self):
        now = self.NOW.timestamp()
        p = {"id": 4, "title": "Г", "status": "ready", "started": now - 30 * 3600, "minutes": 10}
        self.assertEqual(len(self.m.trigger_stale_proposals([p], now)), 1)

    def test_limits_are_core_only_repeats_here(self):
        # Quiet hours and daily limit belong to core (Notifier); module only deduplicates
        st = self.state()
        cands = [("a", "A"), ("b", "B"), ("c", "C")]
        self.assertEqual(self.m.run_triggers(st, cands, self.NOW), ["A", "B", "C"])
        self.assertEqual(self.m.run_triggers(st, cands, self.NOW), [])

    def test_repeat_not_sooner_than_three_days(self):
        st = self.state()
        self.assertEqual(self.m.run_triggers(st, [("k", "T")], self.NOW), ["T"])
        nxt = self.m.fresh_state(st, "2026-11-05")
        self.assertEqual(nxt["sent"], 0)  # New day resets the limit while keeping seen keys
        self.assertEqual(self.m.run_triggers(nxt, [("k", "T")], self.NOW + dt.timedelta(days=1)), [])
        later = self.m.fresh_state(nxt, "2026-11-07")
        later["pending"] = []  # Queue drained
        self.assertEqual(self.m.run_triggers(later, [("k", "T")], self.NOW + dt.timedelta(days=3)), ["T"])

    def test_disk_trigger(self):
        got = self.m.trigger_disk([("C:\\", 10.0), ("D:\\", 500.0)])
        self.assertEqual([k for k, _ in got], ["disk:C"])

    def test_weather_window_tomorrow(self):
        import time as _t
        snap = {"ts": _t.time(), "windows": [("2026-11-05", 10, 21, 10.0)]}
        got = self.m.trigger_weather(snap, self.NOW)
        self.assertEqual(got[0][0], "ride:2026-11-05")
        self.assertIn("10–21", got[0][1])
        self.assertEqual(self.m.trigger_weather(snap, dt.datetime(2026, 11, 4, 12, 0)), [])  # Too early
        self.assertEqual(self.m.trigger_weather({**snap, "ts": _t.time() - 20 * 3600}, self.NOW), [])  # Stale
        empty = {"ts": _t.time(), "windows": []}
        self.assertEqual(self.m.trigger_weather(empty, self.NOW), [])
        self.assertEqual(self.m.trigger_weather(None, self.NOW), [])

    def test_module_loads_in_app(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider())
            self.assertEqual(app.registry.errors, [])
            self.assertIn("initiative", app.registry.manifests)


class PostersTests(unittest.TestCase):
    m = load_module("cinema")
    JPG = b"\xff\xd8\xff\xe0" + b"0" * 50

    def make(self, tmp, http):
        from apogeus.modsystem import ImageText
        cmds = {}

        class Api:
            data_dir = Path(tmp)

            def command(self, name, help):
                return lambda fn: cmds.setdefault(name, fn)

            def http(self, method, url, **kw):
                return http(url)

            def images(self, text, images):
                return ImageText(text, images)
        self.m.setup(Api())
        return cmds["poster"]

    def search(self, results):
        return lambda url: (200, json.dumps({"results": results}).encode()) if "search" in url else (200, self.JPG)

    def test_parse_args(self):
        self.assertEqual(self.m.parse_args("Матрица, 1999"), ("Матрица", "1999"))
        self.assertEqual(self.m.parse_args("Бойцовский клуб"), ("Бойцовский клуб", ""))
        self.assertEqual(self.m.parse_args("2001: Космическая одиссея, 1968"), ("2001: Космическая одиссея", "1968"))

    def test_pick_matches_year_and_skips_bad_paths(self):
        r = [{"media_type": "person", "poster_path": "/abcdef.jpg"},
             {"media_type": "movie", "release_date": "2003-05-01", "poster_path": "/abcdef.jpg"},
             {"media_type": "movie", "release_date": "1999-03-31", "poster_path": "/../evil.jpg"},
             {"media_type": "tv", "first_air_date": "1999-01-01", "poster_path": "/good_1.jpg"}]
        self.assertEqual(self.m.pick(r, "1999")["poster_path"], "/good_1.jpg")
        self.assertIsNone(self.m.pick(r, "2010"))

    def test_found_returns_image_and_tmp_file(self):
        with tempfile.TemporaryDirectory() as t:
            cmd = self.make(t, self.search([{"media_type": "movie", "release_date": "1999-03-31",
                                             "poster_path": "/matrix1.jpg"}]))
            out = cmd("Матрица, 1999")
            self.assertEqual(out.images[0][1], self.JPG)
            self.assertEqual(len(list((Path(t) / "tmp").iterdir())), 1)

    def make_card(self, tmp, http):
        from apogeus.modsystem import CardText
        cmds = {}

        class Api:
            data_dir = Path(tmp)

            def command(self, name, help):
                return lambda fn: cmds.setdefault(name, fn)

            def http(self, method, url, **kw):
                return http(url)

            def card(self, text, name, svg):
                return CardText(text, name, svg)
        self.m.setup(Api())
        return cmds["poster"]

    def test_collection_card_valid_svg_no_filenames_missing_poster_is_text(self):
        import xml.etree.ElementTree as ET
        from apogeus.media.attachments import EXTERNAL_RE

        def http(url):
            if "search" in url:
                q = urllib.parse.unquote(url.rsplit("query=", 1)[1])
                res = [] if q == "Нечто" else [{"media_type": "movie", "release_date": "1999-03-31",
                                                 "poster_path": "/matrix1.jpg"}]
                return 200, json.dumps({"results": res}).encode()
            return 200, self.JPG
        with tempfile.TemporaryDirectory() as t:
            out = self.make_card(t, http)("Матрица, 1999 | киберпанк <и> &\nНечто, 1999 | нет постера\n")
        self.assertEqual(out.card_name, "poster_card.svg")
        ET.fromstring(out.card_svg)  # Valid XML with text escaped
        self.assertIsNone(EXTERNAL_RE.search(out.card_svg))
        self.assertEqual(out.card_svg.count("<image "), 1)
        self.assertIn("нет постера", out.card_svg)
        self.assertIn("киберпанк &lt;и&gt; &amp;", out.card_svg)
        for junk in (".jpg", "poster_", "matrix1", "/tmp"):
            self.assertNotIn(junk, out.card_svg)

    def test_collection_card_fits_chat_preview_ratio(self):
        import re
        card = self.m.collection_card([
            {"title": "Властелин колец: Возвращение короля", "year": "2003", "why": "длинное " * 30,
             "image": self.JPG} for _ in range(4)])
        w, h = map(int, re.search(r'width="(\d+)" height="(\d+)"', card).groups())
        self.assertLessEqual(h / w, 1.25)  # Aspect ratio <= 4:5 so Telegram does not crop the preview
        self.assertGreaterEqual(h, 1)

    def test_collection_without_any_poster_is_not_a_card(self):
        with tempfile.TemporaryDirectory() as t:
            out = self.make_card(t, self.search([]))("Нечто, 1900\nДругое, 1901\n")
        self.assertFalse(getattr(out, "card_svg", None))

    def test_no_key_or_network_is_quiet_text(self):
        from apogeus.gateway import GatewayError

        def no_key(url):
            raise GatewayError("нет секрета TMDB_API_KEY")
        with tempfile.TemporaryDirectory() as t:
            out = self.make(t, no_key)("Матрица, 1999")
            self.assertFalse(getattr(out, "images", None))
            self.assertNotIn("api_key", (Path(t) / "cinema.log").read_text(encoding="utf-8").replace("{secret", ""))

    def test_not_found_and_non_image_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertFalse(getattr(self.make(t, self.search([]))("Нечто, 1900"), "images", None))
        with tempfile.TemporaryDirectory() as t:
            def html(url):
                return (200, json.dumps({"results": [{"media_type": "movie", "release_date": "1999-01-01",
                                                      "poster_path": "/matrix1.jpg"}]}).encode()) \
                    if "search" in url else (200, b"<html>")
            self.assertFalse(getattr(self.make(t, html)("Матрица, 1999"), "images", None))


_HAS_SELFREVIEW = (Path(__file__).resolve().parents[1] / "modules" / "installed" / "selfreview" / "module.py").is_file()


@unittest.skipUnless(_HAS_SELFREVIEW, "private module selfreview is not present")
class SelfReviewTests(unittest.TestCase):
    m = load_module("selfreview") if _HAS_SELFREVIEW else None
    NOW = dt.datetime(2026, 11, 11, 12, 0).timestamp()
    RULES = ["не шути про хаос", "больше не шути про хаос и порядок", "отвечай короче"]

    def fails(self, name, n, kind="tool", err="OSError: нет доступа"):
        return [{"ts": round(self.NOW - 3600 * (i + 1)), "kind": kind, "name": name, "error": err} for i in range(n)]

    def test_two_feedback_rules_about_same_thing_cluster_unrelated_do_not(self):
        got = self.m.clusters(self.RULES)
        self.assertEqual(got, [[0, 1]])
        self.assertEqual(self.m.clusters(["отвечай короче", "называй меня на «ты»"]), [])

    def test_gaps_from_feedback_failures_log_and_repeated_requests(self):
        log = "\n".join(f"--- {dt.datetime.fromtimestamp(self.NOW - 600 * i):%Y-%m-%d %H:%M:%S} telegram\nboom"
                        for i in range(3))
        hist = [{"ts": round(self.NOW - 86400 * i), "role": "owner", "text": t}
                for i, t in enumerate(["покажи расход бензина за месяц", "сколько бензина ушло за месяц?",
                                       "расход бензина за этот месяц покажи"])]
        hist.append({"ts": round(self.NOW), "role": "assistant", "text": "расход бензина расход бензина месяц"})
        gaps = self.m.find_gaps(self.RULES, hist, self.fails("ls", 2), log, self.NOW)
        keys = {g["key"].split(":")[0] for g in gaps}
        self.assertEqual(keys, {"fb", "fail", "log", "ask"})
        fb = next(g for g in gaps if g["key"].startswith("fb:"))
        self.assertIn("хаос", fb["title"])
        self.assertEqual(gaps, sorted(gaps, key=lambda g: -g["score"]))

    def test_single_failure_and_old_failures_are_not_a_gap_but_a_note(self):
        one = self.fails("ls", 1)
        self.assertEqual(self.m.find_gaps([], [], one, "", self.NOW), [])
        old = [{**f, "ts": f["ts"] - 30 * 86400} for f in self.fails("ls", 3)]
        self.assertEqual(self.m.find_gaps([], [], old, "", self.NOW), [])
        st = {}
        added = self.m.scan_events(st, [], one, self.NOW)
        self.assertEqual(len(added), 1)
        self.assertIn("ls", added[0])
        self.assertIn("OSError", added[0])
        self.assertNotIn("нет доступа", added[0])  # Raw error body does not leak into user text

    def test_events_are_idempotent_and_catch_feedback_pairs(self):
        st = {}
        self.assertEqual(len(self.m.scan_events(st, self.RULES, [], self.NOW)), 1)
        self.assertEqual(self.m.scan_events(st, self.RULES, [], self.NOW), [])
        self.assertEqual(len(st["notes"]), 1)

    def test_at_most_three_and_no_repeat_of_proposed_or_open(self):
        cands = [{"key": f"k{i}", "title": f"T{i}", "text": "x", "score": 10 - i} for i in range(6)]
        self.assertEqual([c["key"] for c in self.m.pick(cands, set(), set())], ["k0", "k1", "k2"])
        self.assertEqual([c["key"] for c in self.m.pick(cands, {"k0"}, {"t1"})], ["k2", "k3", "k4"])

    def test_review_proposes_once_one_digest_and_clears_notes(self):
        made = []

        def propose(title, text):
            made.append(title)
            return {"id": len(made), "title": title}

        st = {}
        src = {"rules": self.RULES, "history": [], "failures": self.fails("ls", 3), "errors_log": "",
               "open_titles": set()}
        self.m.scan_events(st, src["rules"], src["failures"], self.NOW)
        digest = self.m.run_review(st, src, propose, self.NOW)
        self.assertEqual(len(made), 2)
        self.assertIn("№1", digest)
        self.assertIn("Заметки за неделю", digest)
        self.assertIn("ничего не запускал", digest)
        self.assertEqual(st["notes"], [])
        self.assertEqual(st["last_run"], round(self.NOW))
        again = self.m.run_review(st, src, propose, self.NOW + 7 * 86400)
        self.assertEqual(len(made), 2)  # Do not re-propose the same gaps twice
        self.assertIn("не нашёл", again)

    def test_secrets_not_quoted_in_examples(self):
        self.assertNotIn("sk-ant-api03-abcdefghijklmnopqrstuvwxyz", self.m.clip("ключ sk-ant-api03-abcdefghijklmnopqrstuvwxyz тут"))

    def test_integration_failure_journal_propose_and_command(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)
            self.assertEqual(app.registry.errors, [])
            self.assertIn("selfreview", app.registry.manifests)
            api_tool = lambda args: 1 / 0
            from apogeus.modsystem import Tool
            app.registry.tools["boom"] = Tool("boom", "x", api_tool, "selfreview")
            app.registry.run_tool("boom", "")
            rec = json.loads(app.registry.failures_path.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual((rec["kind"], rec["name"]), ("tool", "boom"))
            self.assertIn("ZeroDivisionError", rec["error"])
            p = app.registry.propose("Тест", "текст", "selfreview")
            self.assertEqual((p["status"], p["source"]), ("new", "selfreview"))
            self.assertEqual(app.registry.run_command("selfreview", "now"),
                             "Недельный самоанализ: новых повторяющихся пробелов не нашёл.\n\n"
                             "Заметки за неделю:\n– Упал инструмент boom (ZeroDivisionError).")
            self.assertIn("Последний разбор", app.registry.run_command("selfreview", ""))


if __name__ == "__main__":
    unittest.main()

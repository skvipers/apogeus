"""Форматирование ответов для Telegram и карточка погоды. Без сети и без браузера."""
import datetime as dt
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from apogeus.app import App
from apogeus.media.attachments import render_card, svg_size
from apogeus.gateway import GatewayError
from apogeus.runtime.notifier import BulletinText
from apogeus.llm.providers import EchoProvider
from apogeus.channels.telegram import Telegram, split_message
from apogeus.channels.tgformat import to_html
from test_modules import hourly, load_module, quiet_home


class ToHtmlTests(unittest.TestCase):
    def test_bold_italic_code(self):
        self.assertEqual(to_html("**жирно** и *курсив* и `код`"), "<b>жирно</b> и <i>курсив</i> и <code>код</code>")
        self.assertEqual(to_html("__жирно__ и _курсив_"), "<b>жирно</b> и <i>курсив</i>")

    def test_escapes_everything_else(self):
        self.assertEqual(to_html("a < b & c > d <script>"), "a &lt; b &amp; c &gt; d &lt;script&gt;")
        self.assertEqual(to_html("`<b>x</b>`"), "<code>&lt;b&gt;x&lt;/b&gt;</code>")

    def test_code_block(self):
        self.assertEqual(to_html("до\n```python\nx = a * b * c\n```\nпосле"),
                         'до\n<pre><code class="language-python">x = a * b * c</code></pre>\nпосле')
        self.assertEqual(to_html("```\n<a>\n```"), "<pre>&lt;a&gt;</pre>")

    def test_markup_inside_code_untouched(self):
        self.assertIn("**не жирно**", to_html("```\n**не жирно**\n```"))
        self.assertEqual(to_html("`**x**`"), "<code>**x**</code>")

    def test_unclosed_fence_is_closed(self):
        self.assertEqual(to_html("```\nкод без конца"), "<pre>код без конца</pre>")

    def test_not_markup(self):
        for s in ("snake_case_name и my_file_name.py", "2 * 3 * 4", "*.py and *.txt", "a_b", "50% * 2"):
            self.assertEqual(to_html(s), s.replace("&", "&amp;"), s)

    def test_heading_is_bold(self):
        self.assertEqual(to_html("## Итог\nтекст"), "<b>Итог</b>\nтекст")

    def test_crossed_markup_degrades_to_plain_escaped(self):
        out = to_html("**a *b** c* <x>")
        self.assertNotIn("<b>", out)
        self.assertEqual(out, "**a *b** c* &lt;x&gt;")

    def test_nul_in_input_cannot_forge_slot(self):
        self.assertEqual(to_html("\x000\x00 `a`"), "0 <code>a</code>")


class RecGateway:
    def __init__(self, reject_html=False, fail_all=False):
        self.calls, self.reject_html, self.fail_all = [], reject_html, fail_all

    def has_secret(self, name):
        return True

    def request(self, caller, method, url, json_body=None, data=None, **kw):
        name = url.rsplit("/", 1)[-1]
        self.calls.append((name, json_body, data))
        if self.fail_all:
            return 502, json.dumps({"ok": False, "description": "bad gateway"}).encode()
        if self.reject_html and json_body and json_body.get("parse_mode"):
            return 400, json.dumps({"ok": False, "description": "can't parse entities"}).encode()
        if self.reject_html == "photo" and name == "sendPhoto":
            return 400, json.dumps({"ok": False, "description": "PHOTO_INVALID_DIMENSIONS"}).encode()
        return 200, json.dumps({"ok": True, "result": {}}).encode()


class TelegramFormatTests(unittest.TestCase):
    def tg(self, gw):
        return Telegram(gw, 111, Path(tempfile.mkdtemp()))

    def test_sends_html(self):
        gw = RecGateway()
        self.tg(gw).send("**привет** <b>")
        _, payload, _ = gw.calls[0]
        self.assertEqual(payload["parse_mode"], "HTML")
        self.assertEqual(payload["text"], "<b>привет</b> &lt;b&gt;")

    def test_only_structured_bulletin_uses_briefing_header(self):
        gw = RecGateway()
        tg = self.tg(gw)
        tg.send("Утренняя сводка")
        tg.send(BulletinText("Утренняя сводка"))
        self.assertEqual([c[0] for c in gw.calls], ["sendMessage", "sendPhoto"])
        self.assertIn(b'filename="briefing.png"', gw.calls[1][2])

    def test_operator_keyboard_survives_photo_fallback_and_capture(self):
        buttons = [[("Отправить", "perm:yes:123"), ("Отмена", "perm:no:123")]]
        for reject in (False, "photo"):
            gw = RecGateway(reject_html=reject)
            tg = self.tg(gw)
            with tg.capture() as operations:
                tg.send("Отправить отчёт?", buttons)
            self.assertEqual(len(operations), 1)
            tg.execute(operations[0])
            self.assertIn(b'filename="operator.png"', gw.calls[0][2])
            self.assertIn(b'perm:yes:123', gw.calls[0][2])
            if reject:
                final = gw.calls[-1][1]
                self.assertIn("Отправить отчёт?", final["text"])
                self.assertEqual(final["reply_markup"]["inline_keyboard"][0][1]["callback_data"], "perm:no:123")
            else:
                self.assertEqual(len(gw.calls), 1)

    def test_briefing_title_only_in_text_fallback(self):
        body = BulletinText("**Утренняя сводка**\n4 декабря · Выпуск 001\n\nДоброе утро.")
        for reject in (False, "photo"):
            gw = RecGateway(reject_html=reject)
            tg = self.tg(gw)
            with tg.capture() as operations:
                tg.send(body)
            tg.execute(operations[0])
            self.assertNotIn("Утренняя сводка".encode(), gw.calls[0][2])
            self.assertIn("4 декабря · Выпуск 001".encode(), gw.calls[0][2])
            if reject:
                self.assertEqual(gw.calls[-1][1]["text"], body)

    def test_long_approval_places_keyboard_after_all_details(self):
        gw = RecGateway()
        self.tg(gw).send("Подробности\n" + "я" * 1050, [[("Выполнить", "perm:yes:9")]])
        self.assertEqual([c[0] for c in gw.calls], ["sendPhoto", "sendMessage"])
        self.assertNotIn(b'reply_markup', gw.calls[0][2])
        self.assertEqual(gw.calls[1][1]["text"], "я" * 1050)
        self.assertIn("reply_markup", gw.calls[1][1])

    def test_long_message_keeps_supplementary_characters_intact(self):
        body = "А" + "🌱" * 3200
        parts = split_message(body)
        self.assertEqual("".join(parts), body)
        self.assertTrue(all(len(p.encode("utf-16-le")) <= 7600 for p in parts))

    def test_falls_back_to_plain_on_400_and_reports(self):
        gw, seen = RecGateway(reject_html=True), []
        tg = self.tg(gw)
        tg.on_format_fallback = seen.append
        tg.send("**привет**", [[("Да", "x")]])
        self.assertEqual(len(gw.calls), 2)
        plain = gw.calls[1][1]
        self.assertNotIn("parse_mode", plain)
        self.assertEqual(plain["text"], "**привет**")
        self.assertIn("reply_markup", plain)
        self.assertEqual((tg.format_fallbacks, len(seen)), (1, 1))

    def test_network_error_is_not_retried_as_plain(self):
        gw = RecGateway(fail_all=True)
        with self.assertRaises(GatewayError):
            self.tg(gw).send("текст")
        self.assertEqual(len(gw.calls), 1)

    def test_too_long_after_escaping_goes_plain(self):
        gw = RecGateway()
        self.tg(gw).send("<" * 3500)  # &lt; expands 4x in length
        self.assertEqual(len(gw.calls), 1)
        self.assertNotIn("parse_mode", gw.calls[0][1])

    def test_send_photo_and_document_fallback(self):
        gw = RecGateway()
        self.tg(gw).send_photo("w.png", b"PNG")
        self.assertEqual(gw.calls[0][0], "sendPhoto")
        self.assertIn(b'name="photo"', gw.calls[0][2])
        gw = RecGateway(reject_html="photo")
        self.tg(gw).send_photo("w.png", b"PNG")
        self.assertEqual([c[0] for c in gw.calls], ["sendPhoto", "sendDocument"])


class CardCaptionTests(unittest.TestCase):
    def tg(self, gw):
        return Telegram(gw, 111, Path(tempfile.mkdtemp()))

    def test_short_text_is_html_caption_of_photo(self):
        gw = RecGateway()
        self.tg(gw).send_card("w.png", b"PNG", "• **Сегодня**: **5…12°**\n_вывод_")
        self.assertEqual([c[0] for c in gw.calls], ["sendPhoto"])
        body = gw.calls[0][2]
        self.assertIn("<b>Сегодня</b>: <b>5…12°</b>\n<i>вывод</i>".encode(), body)
        self.assertIn(b'name="parse_mode"', body)

    def test_long_text_splits_caption_and_rest(self):
        gw = RecGateway()
        text = "\n".join(f"строка {i} " + "я" * 90 for i in range(20))
        self.tg(gw).send_card("w.png", b"PNG", text)
        self.assertEqual([c[0] for c in gw.calls], ["sendPhoto", "sendMessage"])
        caption_part = gw.calls[0][2].decode("utf-8", "ignore").split('name="caption"')[1].split("--apogeus")[0].strip()
        self.assertLessEqual(len(caption_part), 1024)
        self.assertTrue(caption_part.startswith("строка 0"))
        rest = gw.calls[1][1]["text"]
        self.assertTrue(rest.startswith("строка"))
        self.assertIn("строка 19", rest)
        self.assertNotIn(rest.split("\n")[0], caption_part)

    def test_markup_rejected_falls_back_plain_and_logs(self):
        class Gw(RecGateway):
            def request(self, caller, method, url, json_body=None, data=None, **kw):
                name = url.rsplit("/", 1)[-1]
                self.calls.append((name, json_body, data))
                if b'name="parse_mode"' in (data or b""):
                    return 400, json.dumps({"ok": False, "description": "can't parse entities"}).encode()
                return 200, json.dumps({"ok": True, "result": {}}).encode()
        gw, seen = Gw(), []
        tg = self.tg(gw)
        tg.on_format_fallback = seen.append
        tg.send_card("w.png", b"PNG", "**жирно**")
        self.assertEqual([c[0] for c in gw.calls], ["sendPhoto", "sendPhoto"])
        self.assertNotIn(b'name="parse_mode"', gw.calls[1][2])
        self.assertEqual(len(seen), 1)


class MenuTests(unittest.TestCase):
    def test_menu_has_core_and_modules_and_valid_names(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"))
            items, skipped = app.assistant.menu()
            names = [n for n, _ in items]
            self.assertIn("help", names)
            self.assertIn("agent", names)
            self.assertIn("weather", names)  # Module command
            self.assertEqual(len(names), len(set(names)))
            self.assertLessEqual(len(items), 100)
            for n, d in items:
                self.assertRegex(n, r"^[a-z0-9_]{1,32}$")
                self.assertTrue(1 <= len(d) <= 256)
            self.assertEqual(skipped, [])

    def test_bad_names_skipped_and_logged(self):
        from apogeus.modsystem import Command
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"))
            app.registry.commands["Плохо"] = Command("Плохо", "x", lambda a: "", "m")
            gw = RecGateway()
            app.publish_menu(Telegram(gw, 111, Path(t)))
            self.assertEqual(gw.calls[0][0], "setMyCommands")
            payload = gw.calls[0][1]
            self.assertEqual(payload["scope"], {"type": "chat", "chat_id": 111})
            self.assertNotIn("Плохо", [c["command"] for c in payload["commands"]])
            self.assertIn("Плохо", app.error_log.read_text(encoding="utf-8"))

    def test_menu_failure_does_not_crash(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"))

            class Down:
                def set_commands(self, items):
                    raise GatewayError("нет сети")
            app.publish_menu(Down())
            self.assertIn("нет сети", app.error_log.read_text(encoding="utf-8"))


class WeatherCardTests(unittest.TestCase):
    m = load_module("leisure")
    today = dt.date(2026, 11, 4)

    def daily(self, n=4):
        days = [(self.today + dt.timedelta(days=i)).isoformat() for i in range(n)]
        return {"time": days, "temperature_2m_max": [12.0, 3.0, None, 9.0][:n], "temperature_2m_min": [5.0, -1.0, 2.0, 4.0][:n],
                "precipitation_sum": [0.0, 2.5, None, 0.1][:n], "precipitation_probability_max": [10, 80, None, 20][:n]}

    def test_card_is_valid_svg_with_four_days_and_windows(self):
        wins = self.m.ride_windows(hourly("2026-11-04", [10.0] * 24))
        svg = self.m.weather_card("Тбилиси <&>", self.daily(), wins, self.today)
        root = ET.fromstring(svg)  # Valid XML with city name escaped
        self.assertTrue(root.tag.endswith("svg"))
        text = "".join(root.itertext())
        for s in ("Сегодня", "Завтра", "Тбилиси <&>", "12°", "катаем 10–21", "Сегодня 10–21 — катаем", "окон нет"):
            self.assertIn(s, text)
        self.assertNotIn("катим", text)
        self.assertNotIn("—°", text)  # Day without temperature omits the element rather than rendering a dash
        self.assertNotIn("http", svg.replace("http://www.w3.org/2000/svg", ""))

    def test_card_headline_without_windows(self):
        text = "".join(ET.fromstring(self.m.weather_card("x", self.daily(), [], self.today)).itertext())
        self.assertIn("Окон нет", text)
        self.assertNotIn("катаем", text)

    def test_card_true_minus_and_no_tilde(self):
        text = "".join(ET.fromstring(self.m.weather_card("x", self.daily(), [], self.today)).itertext())
        self.assertIn("ночью −1°", text)
        self.assertNotIn("-", text.replace("–", ""))  # Only a real minus sign
        self.assertNotIn("~", text)
        self.assertEqual(self.m._t(-0.4), "0°")

    def test_card_min_font_28(self):
        import re
        svg = self.m.weather_card("Санкт-Петербург", self.daily(), [], self.today)
        sizes = [int(s) for s in re.findall(r'font-size="(\d+)"', svg)]
        self.assertTrue(sizes and min(sizes) >= 28)

    def test_card_shows_wind_gusts_and_feels_like(self):
        d = self.daily()
        d["wind_speed_10m_max"] = [8.0, 2.0, None, 3.0]
        d["wind_gusts_10m_max"] = [12.0, 4.0, None, 6.0]
        text = "".join(ET.fromstring(self.m.weather_card("x", d, [], self.today)).itertext())
        self.assertIn("ветер 8 м/с, порывы 12", text)
        self.assertNotIn("днём как", text)  # 12C is above the wind-chill threshold so wind does not chill
        d["temperature_2m_max"][0] = 8.0
        text = "".join(ET.fromstring(self.m.weather_card("x", d, [], self.today)).itertext())
        self.assertIn("днём как ", text)  # 8C at 8 m/s feels noticeably colder
        self.assertEqual(text.count("порывы"), 3)  # Day without gust data is skipped

    def test_card_without_wind_data_still_renders(self):
        text = "".join(ET.fromstring(self.m.weather_card("x", self.daily(), [], self.today)).itertext())
        self.assertNotIn("порывы", text)
        self.assertNotIn("днём как", text)

    def test_card_icons_follow_data(self):
        d = self.daily()
        d["wind_speed_10m_max"] = [3.0, 2.0, None, 12.0]
        svg = self.m.weather_card("x", d, [], self.today)
        self.assertIn("#38BDF8", svg)  # Day 2: 80% precip probability -> rain
        self.assertIn("#5EEAD4", svg)  # Day 4: wind above threshold
        self.assertIn("#FBBF24", svg)  # Day 1: sunny

    def test_svg_size(self):
        self.assertEqual(svg_size(self.m.weather_card("x", self.daily(), [], self.today).encode()),
                         (self.m.CARD_W, self.m.CARD_H))
        self.assertEqual(svg_size(b"<svg/>"), (512, 512))

    def test_render_card_without_render_gives_svg_document(self):
        files = render_card("weather.svg", b"<svg/>", render=False)
        self.assertEqual([(f.name, f.kind) for f in files], [("weather.svg", "document")])

    def test_weather_follows_city_edits_from_module_settings(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"), send=lambda x: None)
            path = Path(t) / "data" / "modules" / "leisure" / "config.json"
            config = app.registry.providers["config:leisure"]()
            urls = []
            def weather_service(_caller, _method, url, **kwargs):
                urls.append(url)
                if "geocoding-api" in url:
                    return 200, json.dumps({"results": [{"latitude": 3, "longitude": 4}]}).encode()
                return 200, json.dumps({"hourly": hourly(dt.date.today().isoformat(), [12.] * 24),
                                        "daily": self.daily()}).encode()
            app.gateway.request = weather_service
            weather = app.registry.commands["weather"].handler
            for name in ("First", "Second"):
                path.write_text(json.dumps({**config, "city": name}), encoding="utf-8")
                self.assertIsNone(app.registry.providers["ride_snapshot"]())
                self.assertIn(name, weather(""))
                self.assertIn("name=" + name, urls[-2])
                self.assertIn("latitude=3", urls[-1])
            self.assertEqual(len(urls), 4)

    def test_weather_command_returns_text_and_card(self):
        with tempfile.TemporaryDirectory() as t:
            home = quiet_home(t)
            d = Path(home) / "data" / "modules" / "leisure"
            d.mkdir(parents=True, exist_ok=True)
            (d / "config.json").write_text(json.dumps({"city": "Тест", "lat": 1, "lon": 2}), encoding="utf-8")
            import time
            hrs = hourly(dt.date.today().isoformat(), [10.0] * 24)
            (d / "forecast.json").write_text(json.dumps({"ts": time.time(), "fields": [self.m.HOURLY, self.m.DAILY], "hourly": hrs, "daily": self.daily()}),
                                             encoding="utf-8")
            app = App(home, provider=EchoProvider("ok"), send=lambda x: None)
            app.assistant.render = False
            reply = app.assistant.handle_full("/weather")
            self.assertIn("Погода, Тест", reply.text)
            # Cache with old schema is stale: module fetches fresh data instead of showing it without wind
            (d / "forecast.json").write_text(json.dumps({"ts": time.time(), "hourly": hrs, "daily": self.daily()}),
                                             encoding="utf-8")
            calls = []
            app.gateway.request = lambda *a, **k: calls.append(a) or (500, b"")
            app.assistant.handle_full("/weather")
            self.assertTrue(calls)
            self.assertEqual([f.name for f in reply.files], ["weather.svg"])
            ET.fromstring(reply.files[0].data)


if __name__ == "__main__":
    unittest.main()

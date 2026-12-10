"""Тесты ядра без сети и без модели: python -m unittest discover -s tests"""
import datetime as dt
import json
import os
import tempfile
import textwrap
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.gateway import Blocked, Gateway, GatewayError
from apogeus.memory import Memory, _fts_query
from unittest import mock

from apogeus.media import attachments as att
from apogeus.assistant import WEATHERCARD_RE
from apogeus.modsystem import CardText, Command, ImageText, Manifest, ManifestError, Registry
from apogeus.runtime.notifier import Notifier
from apogeus.permissions import Action, Level, Permissions
from apogeus.personality import in_quiet_hours
from apogeus.llm.providers import EchoProvider
from apogeus.channels.telegram import split_message


def quiet_home(path):
    """Тестовый дом: модуль «Проекты» не сканирует реальные диски."""
    d = Path(path) / "data" / "modules" / "projects"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text('{"roots": []}', encoding="utf-8")
    return path


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


class ArtifactLinkTests(TmpCase):
    def test_owner_confirms_local_link_without_fetching(self):
        from bridge.store import Store
        assistant = App(quiet_home(self.tmp), provider=EchoProvider()).assistant
        store = Store(self.tmp / "catalog.sqlite3")

        def save(title, url):
            with store.tx() as db:
                store.add_link(db, title, url)

        assistant.save_artifact_link = save
        assistant.permissions.channel = lambda: True
        url = "https://demo.home.arpa:8766/releases/"
        request = "Сохрани ссылку в артефакты: " + url
        with mock.patch("socket.getaddrinfo", side_effect=AssertionError("network")):
            question = assistant.handle_full(request)
            self.assertIn(f"Релизы {assistant.personality.assistant_name}", question.text)
            assistant.handle_callback(question.buttons[0][-1][1])
            question = assistant.handle_full(request)
            with store.tx() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM artifact_links").fetchone(), (0,))
            result, _ = assistant.handle_callback(question.buttons[0][0][1])
            self.assertEqual(result.buttons, [[("Открыть", url)]])
            with store.tx() as db:
                self.assertEqual(db.execute("SELECT title,url FROM artifact_links").fetchall(),
                                 [(f"Релизы {assistant.personality.assistant_name}", url)])
        self.assertFalse(assistant.handle_full("Сохрани в артефакты file:///private").buttons)


class AssistantNameTests(TmpCase):
    def test_home_controls_dialog_and_contact_name(self):
        for name in ("Omi", "Aethon"):
            with self.subTest(name=name):
                home = quiet_home(self.tmp / name)
                if name == "Aethon":
                    (home / "config").mkdir()
                    (home / "config" / "apogeus.toml").write_text(
                        '[contacts]\nassistant_name = "Aethon"\n', encoding="utf-8")
                provider = EchoProvider()
                app = App(home, provider=provider)
                app.assistant.dialog("Как тебя зовут?")
                prompt, _ = provider.calls[-1]
                self.assertIn(f"Твоё имя — {name}.", prompt)
                self.assertIn(f"Я {name},", app.contacts.intro())
                self.assertEqual(app.selfview.assistant_name, name)
                self.assertEqual(app.guests.assistant_name, name)
                if name != "Omi":
                    self.assertNotIn("Omi", prompt)


class ArchitectureReadinessTests(TmpCase):
    def test_modules_enabled_and_disabled_filters(self):
        home = self.tmp / "filtered"
        (home / "config").mkdir(parents=True)
        (home / "config" / "apogeus.toml").write_text(
            '[modules]\nenabled = ["system", "reminders", "calendar"]\ndisabled = ["calendar"]\n',
            encoding="utf-8")
        app = App(home, provider=EchoProvider())
        self.assertEqual(set(app.registry.manifests), {"system", "reminders", "notes"})
        self.assertNotIn("folders", app.registry.manifests)
        self.assertNotIn("calendar", app.registry.manifests)

    def test_unified_work_root_and_scoped_worktrees(self):
        custom_work = self.tmp / "shared-work"
        h1, h2 = self.tmp / "home1", self.tmp / "home2"
        (h1 / "config").mkdir(parents=True)
        (h1 / "config" / "apogeus.toml").write_text(
            f'[paths]\nwork_root = "{custom_work.as_posix()}"\n', encoding="utf-8")
        a1 = App(h1, provider=EchoProvider())
        a2 = App(h2, provider=EchoProvider())
        self.assertEqual(a1.agents.projects_root, custom_work)
        self.assertEqual(a1.registry.work_root, custom_work)
        self.assertNotEqual(a1.improver.worktrees, a2.improver.worktrees)

    def test_runtime_lock_blocks_second_process_without_durable_delivery(self):
        home = self.tmp / "single"
        a1 = App(home, provider=EchoProvider(), send=lambda t: None)
        a2 = App(home, provider=EchoProvider(), send=lambda t: None)
        with a1._runtime_lock():
            with self.assertRaises(RuntimeError):
                a2.run(max_loops=1)


class GatewayTests(TmpCase):
    def test_log_rotates_three_archives(self):
        path = self.tmp / "gateway.jsonl"
        gw = Gateway({}, {}, path, log_max_bytes=1)
        for n in range(6):
            gw._log({"n": n})
            os.utime(path, (10000 + n, 10000 + n))
        archives = sorted(path.parent.glob("gateway.*.jsonl"), key=lambda f: f.stat().st_mtime)
        self.assertEqual([json.loads(f.read_text())["n"] for f in [*archives, path]], [2, 3, 4, 5])
        before = {f: f.read_bytes() for f in [path, *archives]}
        with mock.patch.object(Path, "replace", side_effect=PermissionError), mock.patch("apogeus.gateway.time.sleep"):
            gw._log({"n": 6})
        self.assertEqual(before, {f: f.read_bytes() for f in before})
        gw._log({"n": 7})
        self.assertEqual(json.loads(path.read_text())["n"], 7)

    @unittest.skipUnless(os.name == "nt", "requires Windows file sharing")
    def test_locked_active_log_preserves_history_and_resumes_rotation(self):
        import _winapi

        path = self.tmp / "audit.jsonl"
        gw = Gateway({}, {}, path, log_max_bytes=1)

        def history():
            return sorted(json.loads(line)["n"] for log in self.tmp.glob("audit*.jsonl")
                          for line in log.read_text(encoding="utf-8").splitlines())

        for n in range(4):
            gw._log({"n": n})
            os.utime(path, (10000 + n, 10000 + n))
        self.assertEqual(history(), [0, 1, 2, 3])

        # FILE_SHARE_READ allows reading history while denying writes and renames.
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1, 0, _winapi.OPEN_EXISTING, 0, 0)
        try:
            gw._log({"n": 4})
            self.assertEqual(history(), [0, 1, 2, 3])
        finally:
            _winapi.CloseHandle(handle)

        gw._log({"n": 5})
        self.assertEqual(history(), [1, 2, 3, 5])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"n": 5})

    def test_busy_log_preserves_response_and_reports_once_per_hour(self):
        gw = self.gw()
        original_open = Path.open
        failures = 7

        def sometimes_busy(path, *args, **kwargs):
            nonlocal failures
            if path.name == "gw.jsonl" and failures:
                failures -= 1
                raise PermissionError()
            return original_open(path, *args, **kwargs)

        with (mock.patch.object(Path, "open", sometimes_busy),
              mock.patch("apogeus.gateway.time.sleep") as sleep,
              mock.patch("apogeus.gateway.time.monotonic", side_effect=[10, 11, 3610]),
              mock.patch.object(gw, "_open") as fetch):
            response = fetch.return_value.__enter__.return_value
            response.status, response.read.return_value = 200, b"ok"
            response.headers = {}
            for _ in range(3):
                self.assertEqual(gw.request("a", "GET", "https://example.com/"), (200, b"ok"))
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(sleep.call_args_list, [mock.call(0.05)] * 5)
        reports = (self.tmp / "service.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(reports), 2)
        self.assertTrue(all(line.endswith("gateway log: пропущено 1 записей") for line in reports))
        self.assertEqual(json.loads((self.tmp / "gw.jsonl").read_text(encoding="utf-8"))["status"], 200)

    def gw(self, *, secret_allow=None):
        return Gateway({"TOKEN": "s3cr3t-value"}, {"a": ["example.com"]}, self.tmp / "gw.jsonl",
                       secret_allow=secret_allow)

    def test_host_not_allowed_is_blocked_and_logged(self):
        with self.assertRaises(Blocked):
            self.gw().request("a", "GET", "https://evil.example.net/x")
        rec = json.loads((self.tmp / "gw.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(rec["status"], "blocked")

    def test_unknown_caller_is_blocked(self):
        with self.assertRaises(Blocked):
            self.gw().request("b", "GET", "https://example.com/")

    def test_plain_secret_in_body_is_blocked(self):
        with self.assertRaises(Blocked):
            self.gw().request("a", "POST", "https://example.com/", json_body={"t": "s3cr3t-value"})

    def test_plain_secret_in_url_is_blocked(self):
        with self.assertRaises(Blocked):
            self.gw().request("a", "GET", "https://example.com/bots3cr3t-value/x")
        with self.assertRaises(Blocked):
            self.gw().request("a", "GET", "https://example.com/bot%733cr3t-value/x")

    def test_log_never_contains_secret(self):
        import urllib.error
        gw = self.gw(secret_allow={"a": {"TOKEN": ["example.com"]}})
        with mock.patch.object(gw, "_open", side_effect=urllib.error.URLError("https://example.com/bots3cr3t-value/getMe")):
            with self.assertRaises(GatewayError) as ctx:
                gw.request("a", "GET", "https://example.com/bot{secret:TOKEN}/getMe", timeout=0.01)
        self.assertNotIn("s3cr3t-value", str(ctx.exception))
        log = (self.tmp / "gw.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("s3cr3t-value", log)
        self.assertIn("{secret:TOKEN}", log)

    def test_missing_secret(self):
        gw = self.gw(secret_allow={"a": {"NOPE": ["example.com"]}})
        with self.assertRaisesRegex(GatewayError, "нет секрета NOPE"):
            gw.request("a", "GET", "https://example.com/{secret:NOPE}")
        with self.assertRaises(Blocked):
            self.gw().request("a", "GET", "https://example.com/{secret:NOPE}")

    def test_scheme_authority_and_header_validation(self):
        gw = Gateway(
            {"TOKEN": "s3cr3t-value"},
            {"a": ["example.com"], "provider.ollama": ["localhost", "127.0.0.1"]},
            self.tmp / "gw.jsonl",
            secret_allow={"a": {"TOKEN": ["example.com"]}},
        )
        for bad_url in (
            "file:///C:/Windows/win.ini",
            "file://example.com/etc/passwd",
            "ftp://example.com/file",
            "data:text/plain,hello",
            "http://example.com/insecure",
            "https://user:pass@example.com/",
            "https://example.com@evil.example.net/",
            "https://evil.example.net\\@example.com/",
            "https://{secret:TOKEN}.example.com/",
            "https://example.com/a\r\nX-Inject: 1",
        ):
            with self.assertRaises(Blocked, msg=bad_url):
                gw.request("a", "GET", bad_url)
        with self.assertRaises(Blocked):
            gw.request("a", "GET", "https://example.com/", headers={"X-Test": "ok\r\nInjected: yes"})
        with self.assertRaises(Blocked):
            gw.request("a", "GET", "https://example.com/", headers={"{secret:TOKEN}": "1"})

        with mock.patch.object(gw, "_open") as fetch:
            resp = fetch.return_value.__enter__.return_value
            resp.status, resp.headers, resp.read.return_value = 200, {}, b"{}"
            self.assertEqual(gw.request("provider.ollama", "POST", "http://localhost:11434/api/chat"), (200, b"{}"))
            self.assertEqual(gw.request("provider.ollama", "POST", "http://127.0.0.1:11434/api/chat"), (200, b"{}"))

    def test_redirect_validation_and_secret_protection(self):
        import io
        import urllib.error
        from email.message import Message

        def redirect_err(url, code, location):
            hdrs = Message()
            hdrs["Location"] = location
            return urllib.error.HTTPError(url, code, "Redirect", hdrs, io.BytesIO(b""))

        def ok_resp(body=b"ok"):
            cm = mock.MagicMock()
            resp = cm.__enter__.return_value
            resp.status, resp.headers, resp.read.return_value = 200, {}, body
            return cm

        gw = Gateway(
            {"TOKEN": "s3cr3t-value"},
            {
                "installer": ["github.com", "release-assets.githubusercontent.com"],
                "api": ["api.example.com", "cdn.example.com"],
            },
            self.tmp / "gw.jsonl",
            secret_allow={"api": {"TOKEN": ["api.example.com"]}},
        )

        seen_reqs = []

        def fake_open_allowed(req, timeout):
            seen_reqs.append(req)
            if len(seen_reqs) == 1:
                raise redirect_err(req.full_url, 302, "https://release-assets.githubusercontent.com/pkg.zip")
            return ok_resp(b"zipdata")

        with mock.patch.object(gw, "_open", side_effect=fake_open_allowed):
            status, body = gw.request(
                "installer", "GET", "https://github.com/org/repo/releases/download/v1/pkg.zip",
                headers={"User-Agent": "apogeus", "Authorization": "Bearer ephemeral"},
            )
        self.assertEqual((status, body), (200, b"zipdata"))
        self.assertEqual(len(seen_reqs), 2)
        self.assertEqual(seen_reqs[1].get_header("User-agent"), "apogeus")
        self.assertIsNone(seen_reqs[1].get_header("Authorization"))

        for bad_target in (
            "https://evil.example.net/steal",
            "http://release-assets.githubusercontent.com/downgrade",
            "file:///etc/passwd",
            "//evil.example.net/scheme-rel",
            "https://user@release-assets.githubusercontent.com/x",
        ):
            with mock.patch.object(gw, "_open", side_effect=redirect_err("https://github.com/", 302, bad_target)):
                with self.assertRaises(Blocked, msg=bad_target):
                    gw.request("installer", "GET", "https://github.com/start")

        # Redirect loop cap
        with mock.patch.object(gw, "_open", side_effect=lambda req, timeout: (_ for _ in ()).throw(
                redirect_err(req.full_url, 302, "https://github.com/loop"))):
            with self.assertRaises(Blocked):
                gw.request("installer", "GET", "https://github.com/loop")

        # Cross-origin redirect with secret is blocked even if target host is allowlisted
        with mock.patch.object(gw, "_open", side_effect=redirect_err(
                "https://api.example.com/v1", 302, "https://cdn.example.com/leak")):
            with self.assertRaises(Blocked):
                gw.request("api", "GET", "https://api.example.com/v1",
                           headers={"Authorization": "Bearer {secret:TOKEN}"})

    def test_secret_access_scoped_by_caller_and_destination_preserves_legitimate_callers(self):
        from apogeus.config import Config

        cfg = Config.load(self.tmp / "home")
        secrets = {
            "TELEGRAM_TOKEN": "123456:telegram-secret-token",
            "DISCORD_TOKEN": "discord-secret-token-value",
            "OPENAI_API_KEY": "sk-openai-secret-key-value",
            "KIMI_API_KEY": "sk-kimi-secret-key-value",
            "MOONSHOT_API_KEY": "sk-moonshot-secret-key-value",
            "TMDB_API_KEY": "tmdb-secret-key-value",
        }
        gw = Gateway(secrets, cfg.get("gateway.allow", {}), self.tmp / "gw.jsonl",
                     secret_allow=cfg.get("gateway.secret_allow", {}))
        gw.allow("module.cinema", ["api.themoviedb.org", "image.tmdb.org"])
        gw.allow("module.leisure", ["api.open-meteo.com", "api.openai.com"])

        sent = []

        def fake_open(req, timeout):
            sent.append((req.full_url, dict(req.header_items())))
            cm = mock.MagicMock()
            resp = cm.__enter__.return_value
            resp.status, resp.headers, resp.read.return_value = 200, {}, b"ok"
            return cm

        with mock.patch.object(gw, "_open", side_effect=fake_open):
            # All legitimate core & installed callers keep working
            self.assertEqual(gw.request("channel.telegram", "POST", "https://api.telegram.org/bot{secret:TELEGRAM_TOKEN}/getMe"), (200, b"ok"))
            self.assertEqual(gw.request("channel.discord", "GET", "https://discord.com/api/v10/users/@me",
                                        headers={"Authorization": "Bot {secret:DISCORD_TOKEN}"}), (200, b"ok"))
            self.assertEqual(gw.request("provider.openai", "POST", "https://api.openai.com/v1/responses",
                                        headers={"Authorization": "Bearer {secret:OPENAI_API_KEY}"}), (200, b"ok"))
            self.assertEqual(gw.request("provider.kimi", "POST", "https://api.moonshot.ai/v1/chat/completions",
                                        headers={"Authorization": "Bearer {secret:KIMI_API_KEY}"}), (200, b"ok"))
            self.assertEqual(gw.request("provider.kimi", "POST", "https://api.kimi.com/v1/chat/completions",
                                        headers={"Authorization": "Bearer {secret:MOONSHOT_API_KEY}"}), (200, b"ok"))
            self.assertEqual(gw.request("module.cinema", "GET", "https://api.themoviedb.org/3/search/multi?api_key={secret:TMDB_API_KEY}"), (200, b"ok"))
            self.assertEqual(gw.request("module.cinema", "GET", "https://image.tmdb.org/t/p/w342/poster.jpg"), (200, b"ok"))

            # Cross-destination secret exfiltration blocked even for same caller on another allowlisted host
            with self.assertRaises(Blocked):
                gw.request("module.cinema", "GET", "https://image.tmdb.org/p?k={secret:TMDB_API_KEY}")
            # Cross-caller secret access blocked even if module has host in its own allowlist
            with self.assertRaises(Blocked):
                gw.request("module.leisure", "GET", "https://api.open-meteo.com/?k={secret:OPENAI_API_KEY}")
            with self.assertRaises(Blocked):
                gw.request("module.leisure", "GET", "https://api.openai.com/v1/models",
                           headers={"Authorization": "Bearer {secret:OPENAI_API_KEY}"})
            with self.assertRaises(Blocked):
                gw.request("module.cinema", "GET", "https://api.themoviedb.org/3/search/multi?k={secret:TELEGRAM_TOKEN}")
            # Secrets over plain HTTP blocked even to loopback
            gw.allow_secret("provider.ollama", "OPENAI_API_KEY", ["localhost"])
            with self.assertRaises(Blocked):
                gw.request("provider.ollama", "POST", "http://localhost:11434/api/chat",
                           headers={"Authorization": "Bearer {secret:OPENAI_API_KEY}"})


class PermissionTests(TmpCase):
    def act(self, level, external=False, name="m.x"):
        self.ran = 0
        def run():
            self.ran += 1
            return "ok"
        return Action(name, level, "сделать x", run, external)

    def test_levels(self):
        p = Permissions(self.tmp)
        self.assertEqual(p.submit(self.act(Level.FREE)).status, "done")
        self.assertEqual(p.submit(self.act(Level.REPORT)).status, "reported")
        o = p.submit(self.act(Level.ASK))
        self.assertEqual((o.status, self.ran), ("pending", 0))
        self.assertEqual(p.confirm(o.pending_id).status, "reported")
        self.assertEqual(self.ran, 1)
        self.assertEqual(p.confirm(o.pending_id).status, "failed")  # Cannot be executed twice

    def test_reject(self):
        p = Permissions(self.tmp)
        o = p.submit(self.act(Level.ASK))
        p.reject(o.pending_id)
        self.assertEqual(self.ran, 0)

    def test_external_raises_report_to_ask(self):
        p = Permissions(self.tmp)
        self.assertEqual(p.submit(self.act(Level.REPORT, external=True)).status, "pending")

    def test_grant_applies_to_owner_actions_only(self):
        p = Permissions(self.tmp)
        p.grants_path.parent.mkdir(parents=True)
        p.grants_path.write_text('["m.x"]', encoding="utf-8")
        self.assertEqual(p.submit(self.act(Level.ASK)).status, "reported")
        self.assertEqual(p.submit(self.act(Level.ASK, external=True)).status, "pending")

    def test_failing_action_reports(self):
        p = Permissions(self.tmp)
        o = p.submit(Action("m.y", Level.FREE, "упасть", lambda: 1 / 0))
        self.assertEqual(o.status, "failed")
        self.assertIn("ZeroDivisionError", o.text)


class MemoryTests(TmpCase):
    def test_add_search_forget(self):
        m = Memory(self.tmp)
        m.add("profile", "Катается на моноколесе")
        m.add("world", "Проект Strange Transformations — игра на Godot")
        m.add("world", "Проект Strange Transformations — игра на Godot")  # Duplicate is not written
        self.assertEqual(len(m.entries("world")), 1)
        self.assertTrue(m.search("как там игра Strange?"))
        self.assertIn("моноколесе", m.context("что угодно"))
        self.assertEqual(m.forget("моноколес"), ["Катается на моноколесе"])
        self.assertEqual(m.entries("profile"), [])

    def test_search_from_another_thread(self):
        # Index is built lazily on whichever thread searches first. Reflection runs
        # in a background thread: if it built the index first, main-loop dialog used to
        # crash with sqlite3.ProgrammingError and the owner received no reply.
        import threading
        m = Memory(self.tmp)
        m.add("world", "Проект Strange Transformations — игра на Godot")
        built = []
        t = threading.Thread(target=lambda: built.append(m.search("игра Strange")))
        t.start(); t.join()
        self.assertTrue(built and built[0])
        self.assertTrue(m.search("игра Strange"))  # Main thread using index built on background thread
        # Concurrently: rebuilding the index after writes must not break searches on other threads
        errors = []

        def worker():
            try:
                for _ in range(30):
                    m.search("игра Strange")
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for th in threads:
            th.start()
        for i in range(10):
            m.add("journal", f"запись {i}")
        for th in threads:
            th.join()
        self.assertEqual(errors, [])

    def test_morphology_prefix(self):
        m = Memory(self.tmp)
        m.add("world", "Коллекция настольных игр лежит в шкафу")
        self.assertTrue(m.search("во что из настолок сыграть"))  # Prefix stem match

    def test_short_forget_refused(self):
        with self.assertRaises(ValueError):
            Memory(self.tmp).forget("а")

    def test_query_sanitized(self):
        self.assertNotIn('""', _fts_query('он сказал "привет" OR NOT'))


class QuietHoursTests(unittest.TestCase):
    def test_over_midnight(self):
        self.assertTrue(in_quiet_hours("23:00-07:00", 0))
        self.assertTrue(in_quiet_hours("23:00-07:00", 23 * 60 + 30))
        self.assertFalse(in_quiet_hours("23:00-07:00", 12 * 60))

    def test_same_day(self):
        self.assertTrue(in_quiet_hours("01:00-10:00", 5 * 60))
        self.assertFalse(in_quiet_hours("01:00-10:00", 10 * 60))


class NotifierTests(TmpCase):
    def make(self, hour=12, limit=2):
        self.sent = []
        self.clock = dt.datetime(2026, 11, 3, hour, 0)
        style = lambda: {"initiative_per_day": limit, "quiet_hours": "01:00-10:00"}
        return Notifier(self.tmp, style, self.sent.append, now=lambda: self.clock)

    def test_limit_then_digest_next_day(self):
        n = self.make()
        self.assertEqual([n.notify(t) for t in "abc"], ["sent", "sent", "queued"])
        self.assertFalse(n.flush())  # Daily limit already exhausted
        self.clock = dt.datetime(2026, 11, 4, 12, 0)
        self.assertTrue(n.flush())
        self.assertEqual(self.sent[-1], "c")

    def test_quiet_hours_queue_and_urgent_bypass(self):
        n = self.make(hour=3)
        self.assertEqual(n.notify("x"), "queued")
        self.assertEqual(n.notify("пожар", urgent=True), "sent")
        self.clock = dt.datetime(2026, 11, 3, 11, 0)
        self.assertTrue(n.flush())
        self.assertEqual(self.sent, ["пожар", "x"])


class ModuleTests(TmpCase):
    def write_module(self, mid, toml, code="def setup(api):\n    pass\n"):
        d = self.tmp / "modules" / mid
        d.mkdir(parents=True)
        (d / "module.toml").write_text(textwrap.dedent(toml), encoding="utf-8")
        (d / "module.py").write_text(code, encoding="utf-8")
        return d

    def registry(self):
        gw = Gateway({}, {}, None)
        self.notes = []
        return Registry(self.tmp / "modules", self.tmp / "data", Permissions(self.tmp / "data"), gw,
                        Memory(self.tmp / "data"), lambda t, u=False: self.notes.append(t))

    BASE = '''
        id = "{id}"
        name = "Тест"
        status = "experimental"
        hypothesis = "проверка"
        created = 2026-11-01
        review_after = 2026-11-02
        [permissions]
        network = ["api.example.com"]
    '''

    def test_manifest_validation(self):
        d = self.write_module("bad", self.BASE.format(id="other"))
        with self.assertRaises(ManifestError):
            Manifest.load(d / "module.toml")

    def test_broken_module_does_not_break_others(self):
        self.write_module("good", self.BASE.format(id="good"),
                          "def setup(api):\n    @api.command('hi', 'h')\n    def hi(a):\n        return 'hi'\n")
        self.write_module("broken", self.BASE.format(id="broken"), "def setup(api):\n    1/0\n")
        r = self.registry()
        r.load_all()
        self.assertIn("good", r.manifests)
        self.assertNotIn("broken", r.manifests)
        self.assertEqual(len(r.errors), 1)
        self.assertEqual(r.run_command("hi", ""), "hi")

    def test_module_network_only_from_manifest(self):
        self.write_module("net", self.BASE.format(id="net"))
        r = self.registry()
        r.load_all()
        with self.assertRaises(Blocked):
            r.gateway.request("module.net", "GET", "https://other.example.com/")

    def test_reserved_command(self):
        self.write_module("hijack", self.BASE.format(id="hijack"),
                          "def setup(api):\n    @api.command('yes', 'x')\n    def y(a):\n        return 'pwn'\n")
        r = self.registry()
        r.load_all(reserved={"yes"})
        self.assertNotIn("yes", r.commands)
        self.assertTrue(r.errors)

    def test_review_reported_once(self):
        self.write_module("rev", self.BASE.format(id="rev"))
        r = self.registry()
        r.load_all()
        self.assertEqual(len(r.due_reviews(dt.date(2026, 11, 3))), 1)
        self.assertEqual(r.due_reviews(dt.date(2026, 11, 4)), [])


class AssistantTests(TmpCase):
    def app(self, reply=None):
        self.provider = EchoProvider(reply)
        return App(quiet_home(self.tmp), provider=self.provider, send=lambda t: None)

    def test_dialog_with_memory_directive(self):
        a = self.app("Понял, будем искать что-то с роботами.\n@remember profile: любит фантастику про роботов")
        reply = a.assistant.handle_full("Хочу фильм про роботов")
        self.assertEqual(reply.source, {"kind": "agent"})
        self.assertEqual(a.assistant.history()[-1]["source"], reply.source)
        out = reply.text
        self.assertNotIn("@remember", out)
        self.assertIn("запомнил", out)
        self.assertEqual(reply.system_notes, ["запомнил: любит фантастику про роботов"])
        self.assertEqual(a.assistant.history()[-1]["system_notes"], reply.system_notes)
        self.assertEqual(a.memory.entries("profile")[0][1], "любит фантастику про роботов")
        # On the second request, memory and history enter the model context
        a.assistant.handle("а ещё?")
        system, prompt = self.provider.calls[-1]
        self.assertIn("любит фантастику про роботов", system)
        self.assertIn("Хочу фильм про роботов", prompt)
        self.assertNotIn("@remember", prompt)

    def test_style_changes_prompt(self):
        a = self.app("ok")
        a.assistant.handle("/style humor 0")
        a.assistant.handle("/feedback не шути про погоду")
        a.assistant.handle("привет")
        system, _ = self.provider.calls[-1]
        self.assertIn("Не шути вовсе", system)
        self.assertIn("не шути про погоду", system)

    def test_changing_memory_preserves_command_and_standards_prefix(self):
        assistant = self.app("ok").assistant
        with mock.patch.object(assistant.memory, "context", side_effect=["MEMORY_ONE", "MEMORY_TWO"]), \
                mock.patch.object(assistant, "standards_prompt", return_value="OWNER_STANDARDS"):
            first, _ = assistant.build_prompt("hello")
            second, _ = assistant.build_prompt("hello")
        prefix, memory, _ = first.partition("MEMORY_ONE")
        self.assertTrue(memory)
        self.assertIn("/disk", prefix)
        self.assertIn("OWNER_STANDARDS", prefix)
        self.assertTrue(second.startswith(prefix + "MEMORY_TWO"))

    def test_module_command_counts_usage(self):
        a = self.app()
        reply = a.assistant.handle_full("/disk")
        self.assertIn("свободно", reply.text)
        self.assertEqual(reply.source, {"kind": "module", "module_id": "system",
                                        "label": a.registry.manifests["system"].name})
        self.assertIn("вызовов 1", a.assistant.handle("/modules"))

    def test_command_button_preserves_handler_and_pause_is_system(self):
        a = self.app("@offer /disk")
        offered = a.assistant.handle_full("Что с диском?")
        self.assertEqual(offered.source["kind"], "agent")
        button = offered.buttons[0][0][1]
        reply, _ = a.assistant.handle_callback(button)
        self.assertEqual(reply.source, a.registry.module_source("system"))
        expired, _ = a.assistant.handle_callback(button)
        self.assertEqual(expired.source, {"kind": "system"})
        for text in ("/status", "/unknown", "/stop", "привет"):
            self.assertEqual(a.assistant.handle_full(text).source, {"kind": "system"})
        self.assertEqual(len(self.provider.calls), 1)

    def test_empty_model_reply_uses_system_source(self):
        a = self.app("")
        reply = a.assistant.handle_full("привет")
        self.assertEqual(reply.source, {"kind": "system"})
        self.assertEqual(a.assistant.history()[-1]["source"], reply.source)

    def test_memory_directive_limit(self):
        a = self.app("ok\n@remember world: a1\n@remember world: a2\n@remember world: a3")
        a.assistant.handle("x")
        self.assertEqual(len(a.memory.entries("world")), 2)


class WeatherCardDirectiveTests(TmpCase):
    SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'

    def app(self, reply, handler=None):
        a = App(quiet_home(self.tmp), provider=EchoProvider(reply), send=lambda t: None)
        self.calls = []

        def default(args):
            self.calls.append(args)
            return CardText("погода", "weather.svg", self.SVG)
        a.registry.commands["weather"] = Command("weather", "x", handler or default, "leisure")
        return a

    def errors(self):
        p = self.tmp / "data" / "logs" / "errors.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def test_parsing(self):
        m = lambda s: [x for x in WEATHERCARD_RE.findall(s)]
        self.assertEqual(m("текст\n@weathercard"), [""])
        self.assertEqual(m("текст\n@weathercard  \n"), [""])
        self.assertEqual(m("@weathercard Москва"), ["Москва"])
        self.assertEqual(m("в тексте @weathercard не в начале строки"), [])
        self.assertEqual(m("@weathercards"), [])

    def test_card_sent_and_directive_hidden(self):
        a = self.app("Сегодня тепло.\n@weathercard")
        a.assistant.render = False
        r = a.assistant.handle_full("что с погодой?")
        self.assertEqual(r.text, "Сегодня тепло.")
        self.assertEqual(self.calls, [""])  # Without arguments
        self.assertEqual([f.name for f in r.files], ["weather.svg"])
        self.assertEqual(self.errors(), "")

    def test_params_not_executed(self):
        a = self.app("Ок\n@weathercard /disk ../../x")
        r = a.assistant.handle_full("погода")
        self.assertEqual(self.calls, [])
        self.assertEqual(r.files, [])
        self.assertNotIn("@weathercard", r.text)

    def test_only_first_directive(self):
        a = self.app("Ок\n@weathercard\n@weathercard")
        a.assistant.render = False
        r = a.assistant.handle_full("погода")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(r.files), 1)

    def test_render_error_text_still_sent_and_logged(self):
        a = self.app("Тепло.\n@weathercard")
        a.assistant.render = True
        with mock.patch.object(att, "render_svg", side_effect=att.AttachmentError("нет браузера")):
            r = a.assistant.handle_full("погода")
        self.assertEqual(r.text, "Тепло.")
        self.assertFalse(any(f.kind == "card" for f in r.files))
        self.assertIn("weathercard", self.errors())
        self.assertIn("рендер", self.errors())

    def test_command_failure_text_still_sent_and_logged(self):
        def boom(args):
            raise RuntimeError("упала")
        a = self.app("Тепло.\n@weathercard")
        with mock.patch.object(a.registry, "run_command", side_effect=RuntimeError("упала")):
            r = a.assistant.handle_full("погода")
        self.assertEqual(r.text, "Тепло.")
        self.assertEqual(r.files, [])
        self.assertIn("RuntimeError", self.errors())

    def test_no_card_returned_logged(self):
        a = self.app("Тепло.\n@weathercard", handler=lambda args: "Сначала задай город: /city <название>")
        r = a.assistant.handle_full("погода")
        self.assertEqual((r.text, r.files), ("Тепло.", []))
        self.assertIn("карточки нет", self.errors())

    def test_prompt_describes_directive(self):
        a = self.app("ok")
        system, _ = a.assistant.build_prompt("привет")
        self.assertIn("@weathercard", system)


class PosterDirectiveTests(TmpCase):
    def app(self, reply, handler=None, render=True):
        a = App(quiet_home(self.tmp), provider=EchoProvider(reply), send=lambda t: None)
        self.calls = []

        def default(args):
            self.calls.append(args)
            return CardText("Подборка", "poster_card.svg", "<svg xmlns='http://www.w3.org/2000/svg' width='100' height='100'/>")
        a.registry.commands["poster"] = Command("poster", "x", handler or default, "posters")
        a.assistant.render = render
        return a

    def test_posters_one_card_and_directives_hidden(self):
        a = self.app("Смотри:\n1. Матрица\n@poster Матрица, 1999 | киберпанк\n@poster Довод, 2020")
        with mock.patch("apogeus.assistant.att.render_svg", return_value=b"\x89PNG"):
            r = a.assistant.handle_full("посоветуй фильмы")
        self.assertEqual(r.text, "Смотри:\n1. Матрица")
        self.assertEqual(self.calls, ["Матрица, 1999 | киберпанк\nДовод, 2020\n"])  # Single call for the entire reply
        self.assertEqual([(f.kind, f.name) for f in r.files], [("card", "poster_card.png")])
        self.assertEqual(r.buttons, [])

    def test_limit_and_duplicates(self):
        a = self.app("\n".join(["Ок"] + [f"@poster Фильм{i}, 2000" for i in range(7)] + ["@poster фильм0, 2000 | снова"]))
        with mock.patch("apogeus.assistant.att.render_svg", return_value=b"\x89PNG"):
            r = a.assistant.handle_full("фильмы")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.calls[0].split("\n")) - 1, 4)
        self.assertEqual(len(r.files), 1)

    def test_render_failure_sends_text_only_no_svg_file(self):
        a = self.app("Ок\n@poster Нечто, 2000")
        with mock.patch("apogeus.assistant.att.render_svg", side_effect=att.AttachmentError("нет браузера")):
            r = a.assistant.handle_full("фильмы")
        self.assertEqual((r.text, r.files), ("Ок", []))
        self.assertIn("рендер карточки-подборки", (self.tmp / "data" / "logs" / "errors.log").read_text(encoding="utf-8"))

    def test_not_found_text_still_sent_without_errors(self):
        a = self.app("Ок\n@poster Нечто, 1900", handler=lambda args: "Обложку не нашёл")
        r = a.assistant.handle_full("фильмы")
        self.assertEqual((r.text, r.files), ("Ок", []))
        self.assertFalse((self.tmp / "data" / "logs" / "errors.log").exists())

    def test_module_failure_logged_text_sent(self):
        a = self.app("Ок\n@poster Нечто")
        with mock.patch.object(a.registry, "run_command", side_effect=RuntimeError("упала")):
            r = a.assistant.handle_full("фильмы")
        self.assertEqual((r.text, r.files), ("Ок", []))
        self.assertIn("RuntimeError", (self.tmp / "data" / "logs" / "errors.log").read_text(encoding="utf-8"))

    def test_prompt_describes_directive(self):
        system, _ = self.app("ok").assistant.build_prompt("привет")
        self.assertIn("@poster", system)

    def test_disabled_module_removes_directive_and_prompt(self):
        home = Path(quiet_home(self.tmp))
        cfg = home / "config" / "apogeus.toml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text('[modules]\ndisabled = ["cinema", "leisure"]\n', encoding="utf-8")
        a = App(home, provider=EchoProvider("ok"), send=lambda t: None)
        self.assertNotIn("poster", a.registry.directives)
        self.assertNotIn("weathercard", a.registry.directives)
        system, _ = a.assistant.build_prompt("привет")
        self.assertNotIn("@poster", system)
        self.assertNotIn("@weathercard", system)


class TelegramSplitTests(unittest.TestCase):
    def test_split_respects_limit(self):
        text = ("строка " * 50 + "\n") * 40
        parts = split_message(text, limit=1000)
        self.assertTrue(all(len(p) <= 1000 for p in parts))
        self.assertEqual("".join(parts).replace("\n", ""), text.replace("\n", ""))


if __name__ == "__main__":
    unittest.main()

"""Сторож: решения о здоровье по health.json — без запуска процессов."""
import importlib.util
import json
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("supervisor_t", ROOT / "tools" / "supervisor.py")
sup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sup)


class Alive:
    def poll(self):
        return None


class HealthTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(self._t.name)
        (self.home / "data").mkdir()
        self.s = sup.Supervisor(self.home)
        self.s.child = Alive()
        self.s.started_at = time.time() - 100

    def tearDown(self):
        self._t.cleanup()

    def beat(self, ts):
        (self.home / "data" / "health.json").write_text(json.dumps({"ts": ts, "loop_ts": ts, "state": "ok"}),
                                                        encoding="utf-8")

    def test_one_unreadable_read_is_not_a_restart(self):
        """Было 04.11 23:33: один неудачный read → «нет пульса» → перезапуск живого сервиса."""
        p = self.home / "data" / "health.json"
        p.write_text("{обрыв", encoding="utf-8")
        for _ in range(sup.UNREADABLE_LIMIT - 1):
            self.assertTrue(self.s.healthy()[0])
        self.beat(time.time())
        self.assertTrue(self.s.healthy()[0])
        self.assertEqual(self.s.unreadable, 0)  # Counter resets on a successful read
        p.write_text("", encoding="utf-8")
        results = [self.s.healthy()[0] for _ in range(sup.UNREADABLE_LIMIT)]
        self.assertEqual(results[-1], False)

    def test_real_problems_still_detected(self):
        self.beat(self.s.started_at - 10)
        self.assertEqual(self.s.healthy(), (False, "нет пульса от процесса"))
        self.beat(time.time() - sup.BEAT_STALE_S - 5)
        self.assertEqual(self.s.healthy(), (False, "пульс устарел"))

    def test_current_readiness_requires_correct_release_and_stable_ok(self):
        now = time.time()
        self.s.launch_id = "launch-1"
        self.s.running_launch = {"protocol": 2, "version": "1.0", "sha": "commit"}
        beat = {"protocol": 2, "version": "1.0", "release_sha": "commit", "ts": now, "loop_ts": now,
                "launch_id": "someone-else", "state": "ok", "provider_ready": True}
        with mock.patch.object(self.s, "health", return_value=beat):
            self.assertFalse(self.s.ready(now)[0])
            beat["launch_id"] = "launch-1"
            beat["state"] = "degraded"
            self.assertTrue(self.s.healthy()[0])
            self.assertFalse(self.s.ready(now)[0])
            beat["state"] = "ok"
            self.assertFalse(self.s.ready(now)[0])
            self.assertTrue(self.s.ready(now + sup.PROBATION_S)[0])
            beat["release_sha"] = "another-commit"
            self.assertFalse(self.s.ready(now + sup.PROBATION_S)[0])

    def test_invalid_heartbeat_breaks_promotion_stability(self):
        now = time.time()
        self.s.launch_id = "launch-1"
        self.s.running_launch = {"protocol": 2, "version": "1.0", "sha": "commit"}
        beat = {"protocol": 2, "version": "1.0", "release_sha": "commit", "ts": now, "loop_ts": now,
                "launch_id": "launch-1", "state": "ok", "provider_ready": True}
        with mock.patch.object(self.s, "health", side_effect=[beat, {"ts": "bad"}, beat]):
            self.assertFalse(self.s.ready(now)[0])
            self.assertFalse(self.s.ready(now + 1)[0])
            self.assertFalse(self.s.ready(now + sup.PROBATION_S)[0])

    def test_readiness_requires_recent_authenticated_telegram_poll_when_enabled(self):
        now = time.time()
        self.s.started_at = now - 100
        self.s.launch_id = "launch-1"
        self.s.running_launch = {"protocol": 2, "version": "1.0", "sha": "commit",
                                 "telegram_required": True, "telegram_poll_limit": 40}
        beat = {"protocol": 2, "version": "1.0", "release_sha": "commit", "ts": now, "loop_ts": now,
                "launch_id": "launch-1", "state": "ok", "provider_ready": True}
        with mock.patch.object(self.s, "health", return_value=beat):
            self.assertEqual(self.s.ready(now), (False, "жду успешного опроса Telegram"))
            beat["telegram_poll_ok_at"] = now
            self.assertFalse(self.s.ready(now)[0])  # Start of probation window
            beat.update(ts=now + 41, loop_ts=now + 41)
            self.assertEqual(self.s.ready(now + 41), (False, "жду успешного опроса Telegram"))
            beat["telegram_poll_ok_at"] = now + 41
            self.assertFalse(self.s.ready(now + 41)[0])  # Window restarts from scratch

    def test_legacy_rollback_requires_loop_progress(self):
        now = time.time()
        self.s.running_launch = {"protocol": 1, "version": "0.8.100", "sha": "commit"}
        beat = {"version": "0.8.100", "ts": now, "loop_ts": now, "state": "ok"}
        with mock.patch.object(self.s, "health", return_value=beat):
            self.assertFalse(self.s.ready(now)[0])
            self.assertFalse(self.s.ready(now + sup.PROBATION_S)[0])
            beat.update(ts=now + 1, loop_ts=now + 1)
            self.assertFalse(self.s.ready(now + 1)[0])
            self.assertTrue(self.s.ready(now + 1 + sup.PROBATION_S)[0])

    def test_rollback_survives_restart_and_reports_failed_fallback(self):
        pending = {"tag": "v2", "id": "deployment", "launch": {}, "fallback": {"provider": "claude_code"},
                   "since": time.time()}
        self.s.write_state({"current": "v1", "pending": pending})
        with mock.patch.object(self.s, "stop"), mock.patch.object(self.s, "telegram") as send:
            state = self.s.read_state()
            self.s.begin_rollback(state, state["pending"], "offline test")
            send.assert_not_called()
        self.assertEqual(self.s.read_state()["pending"]["phase"], "rollback")
        resumed = sup.Supervisor(self.home)
        (self.home / "releases").mkdir()
        with mock.patch.object(resumed, "telegram") as send:
            resumed.step()
            self.assertEqual(resumed.running_launch, {"provider": "claude_code"})
            send.assert_not_called()
            resumed.step()
            send.assert_called_once()
        self.assertEqual(resumed.read_state()["result"]["outcome"], "rollback_failed")

    def test_rollback_launches_legacy_child_with_pinned_provider(self):
        cfg = self.home / "config"
        cfg.mkdir()
        (cfg / "apogeus.toml").write_text('[provider]\nkind = "codex"\n', encoding="utf-8")
        rel = self.home / "releases" / "v0.8.100"
        pkg = rel / "apogeus"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").touch()
        (rel / ".commit").write_text("legacy-commit", encoding="utf-8")
        (pkg / "__main__.py").write_text(textwrap.dedent('''\
            import argparse, json, time, tomllib
            from pathlib import Path
            parser = argparse.ArgumentParser()
            parser.add_argument("--home", type=Path)
            parser.add_argument("--provider")
            parser.add_argument("run")
            args = parser.parse_args()
            config = tomllib.loads((args.home / "config/apogeus.toml").read_text())
            if (args.provider or config["provider"]["kind"]) != "claude_code":
                raise SystemExit(1)
            while True:
                now = time.time()
                (args.home / "data/health.json").write_text(json.dumps({"version": "0.8.100", "state": "ok",
                                                                      "ts": now, "loop_ts": now}))
                time.sleep(0.1)
            '''), encoding="utf-8")
        s = sup.Supervisor(self.home)
        s.log("test start")
        fallback = {"provider": "claude_code", "version": "0.8.100", "sha": "legacy-commit", "protocol": 1}
        s.write_state({"current": "v0.8.100", "pending": {"tag": "crashing", "id": "deployment", "launch": {},
                                                               "fallback": fallback, "since": time.time()}})
        try:
            with mock.patch.object(s, "telegram") as send, mock.patch.object(sup, "PROBATION_S", 0.1):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and s.read_state()["pending"]:
                    s.step()
                    time.sleep(0.1)
                send.assert_called_once()
            state = s.read_state()
            self.assertEqual(state["result"]["outcome"], "rolled_back")
            self.assertEqual(state["launch"]["provider"], "claude_code")
            self.assertTrue(s.alive())
            self.assertIn('kind = "codex"', (cfg / "apogeus.toml").read_text())
        finally:
            s.stop()


    def test_instance_lock_prevents_second_supervisor(self):
        marker = self.home / ".supervisor.ready.json"
        marker.write_text('{"protocol": 2}', encoding="utf-8")
        other = sup.Supervisor(self.home)
        with self.s.instance_lock() as first:
            self.assertTrue(first)
            other.loop()
        self.assertTrue(marker.exists())
        log = (self.home / "data" / "logs" / "supervisor.log").read_text(encoding="utf-8")
        self.assertIn("другой сторож уже работает", log)


class ConsolePythonTests(unittest.TestCase):
    def test_pythonw_swapped_for_console_python(self):
        """05.11: сервис под pythonw — у каждого git/python, запущенного им, своё мелькающее окно."""
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            (d / "pythonw.exe").write_bytes(b"")
            self.assertEqual(sup.console_python(str(d / "pythonw.exe")), str(d / "pythonw.exe"))  # No python.exe present
            (d / "python.exe").write_bytes(b"")
            self.assertEqual(sup.console_python(str(d / "pythonw.exe")), str(d / "python.exe"))
            self.assertEqual(sup.console_python(str(d / "python.exe")), str(d / "python.exe"))


if __name__ == "__main__":
    unittest.main()

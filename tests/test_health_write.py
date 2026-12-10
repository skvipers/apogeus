"""Запись пульса health.json при занятом файле (№73). Без сети и модели."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apogeus.app import App
from apogeus.gateway import GatewayError
from apogeus.llm.providers import EchoProvider, ProviderError
from tests.test_modules import quiet_home


class HealthWriteTest(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.app = App(Path(quiet_home(self._t.name)), provider=EchoProvider("ok"), send=lambda t: None)

    def tearDown(self):
        self._t.cleanup()

    def test_retries_replace_then_succeeds(self):
        real = Path.replace
        calls = []

        def flaky(p, target):
            calls.append(1)
            if len(calls) < 4:
                raise PermissionError(5, "занят")
            return real(p, target)

        with mock.patch.object(Path, "replace", flaky), mock.patch("time.sleep"):
            self.app.write_health("ok")
        self.assertEqual(len(calls), 4)
        self.assertEqual(json.loads(self.app.health_path.read_text(encoding="utf-8"))["state"], "ok")

    def test_falls_back_to_direct_write(self):
        def busy(p, target):
            raise PermissionError(5, "занят")

        with mock.patch.object(Path, "replace", busy), mock.patch("time.sleep"):
            self.app.write_health("ok")
        self.assertEqual(json.loads(self.app.health_path.read_text(encoding="utf-8"))["state"], "ok")

    def test_total_failure_logged_once_and_not_raised(self):
        def busy(p, target):
            raise PermissionError(5, "занят")

        real_write = Path.write_text

        def deny_health(p, *a, **k):
            if p.name.startswith("health"):
                raise PermissionError(5, "занят")
            return real_write(p, *a, **k)

        with mock.patch.object(Path, "replace", busy), mock.patch.object(Path, "write_text", deny_health), \
                mock.patch("time.sleep"):
            self.app.write_health("ok")
            self.app.write_health("ok")  # Second write does not repeat the log entry
        text = self.app.error_log.read_text(encoding="utf-8")
        self.assertEqual(text.count("health_write"), 1)
        self.assertIn("PermissionError", text)

    def test_enabled_telegram_must_complete_poll_before_ok(self):
        self.app.cfg.data["telegram"] = {"enabled": True, "owner_chat_id": 1, "poll_timeout_s": 1}
        seen = []

        def poll():
            seen.append(self.app._health["state"])
            if len(seen) == 1:
                raise GatewayError("offline test")
            return []

        with mock.patch("apogeus.channels.telegram.Telegram") as telegram, mock.patch("time.sleep"), \
                mock.patch.object(self.app, "_health_thread"), mock.patch.object(self.app, "publish_menu"), \
                mock.patch.object(self.app, "announce_restart"), mock.patch.object(self.app, "tick"):
            telegram.return_value.poll.side_effect = poll
            self.app.run(max_loops=2)
        self.assertEqual(seen, ["starting", "degraded"])
        self.assertEqual(self.app._health["state"], "ok")

    def test_disabled_telegram_still_requires_a_completed_loop(self):
        with mock.patch("time.sleep"), mock.patch.object(self.app, "_health_thread"), \
                mock.patch.object(self.app, "tick", side_effect=ValueError("offline test")):
            self.app.run(max_loops=1)
        self.assertEqual(self.app._health["state"], "degraded")

    def test_provider_probe_only_runs_for_trial_and_sends_synthetic_prompt(self):
        self.app.provider = EchoProvider()
        self.app.provider.timeout_s = 180
        with mock.patch("time.sleep"), mock.patch.object(self.app, "_health_thread"), \
                mock.patch.object(self.app, "tick"):
            self.app.run(max_loops=1)
            self.assertEqual(self.app.provider.calls, [])
            self.app._deployment_trial = True
            self.app.run(max_loops=1)
        self.assertEqual(len(self.app.provider.calls), 1)
        self.assertEqual(self.app.provider.calls[0][1], "APOGEUS_READY")
        self.assertTrue(self.app._health["provider_ready"])
        self.assertEqual(self.app.provider.timeout_s, 180)

    def test_provider_auth_error_blocks_readiness_without_leaking_details(self):
        self.app._deployment_trial = True
        self.app.provider.timeout_s = 180
        seen = []

        def completion(provider, system, prompt):
            seen.append(provider.timeout_s)
            raise ProviderError("expired credentials: fake-secret")

        with mock.patch.object(EchoProvider, "complete", completion), self.assertRaises(RuntimeError):
            self.app.run(max_loops=1)
        self.assertEqual(seen, [45])
        self.assertFalse(self.app._health["provider_ready"])
        self.assertEqual(self.app._health["state"], "degraded")
        text = self.app.error_log.read_text(encoding="utf-8")
        self.assertIn("ProviderError", text)
        self.assertNotIn("fake-secret", text)


if __name__ == "__main__":
    unittest.main()

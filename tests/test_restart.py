"""/restart: вопрос с кнопкой «Перезапустить», отказ без сторожа и во время проверки выкатки, выход цикла после «да»,
одно сообщение «Сервис поднят» с версией при следующем старте."""
import json
import tempfile
import unittest
from pathlib import Path

from apogeus import __version__
from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_improve import quiet_home


class FakeTg:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def send(self, text, buttons=None):
        if self.fail:
            from apogeus.gateway import GatewayError
            raise GatewayError("сеть")
        self.sent.append(text)


class RestartTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(quiet_home(self._t.name))
        self.a = App(self.home, provider=EchoProvider("ответ"), send=lambda t: None)
        self.a.assistant.render = False

    def tearDown(self):
        self._t.cleanup()

    def deploy(self, pending=None):
        (self.home / "deploy.json").write_text(json.dumps({"current": "v1", "previous": None, "pending": pending}),
                                               encoding="utf-8")

    def ask(self):
        r = self.a.assistant.handle_full("/restart")
        self.assertEqual(len(r.buttons), 1, r.text)
        return r

    def test_no_supervisor_refuses_without_question(self):
        r = self.a.assistant.handle_full("/restart")
        self.assertIn("только под сторожем", r.text)
        self.assertFalse(r.buttons)
        self.assertFalse(self.a.permissions.pending)

    def test_probation_refuses(self):
        self.deploy({"tag": "v1", "since": 0})
        r = self.a.assistant.handle_full("/restart")
        self.assertIn("проверка выкатки v1", r.text)
        self.assertFalse(r.buttons)

    def test_protocol_v2_trial_and_rollback_refuse_restart(self):
        for pending in (
            {"id": "d1", "tag": "v2", "since": 0},
            {"id": "d1", "tag": "v2", "phase": "rollback", "since": 0},
        ):
            with self.subTest(phase=pending.get("phase", "trial")):
                self.deploy(pending)
                r = self.a.assistant.handle_full("/restart")
                self.assertIn("проверка выкатки v2", r.text)
                self.assertFalse(r.buttons)
                self.assertFalse(self.a.restarter.requested)

    def test_protocol_v2_trial_started_after_question_refuses_on_yes(self):
        self.deploy()
        r = self.ask()
        self.deploy({"id": "d1", "tag": "v2", "since": 0})
        back, _ = self.a.assistant.handle_callback(r.buttons[0][0][1])
        self.assertIn("проверка выкатки v2", back.text)
        self.assertFalse(self.a.restarter.requested)

    def test_question_has_restart_button_and_no_always(self):
        self.deploy()
        r = self.ask()
        labels = [b[0] for b in r.buttons[0]]
        self.assertEqual(labels, ["Перезапустить", "Отмена"])
        self.assertIn(f"Сейчас v{__version__}", r.text)
        self.assertFalse(self.a.restarter.requested)  # Nothing happens before confirmation

    def test_busy_development_is_named(self):
        self.deploy()
        self.a.proposals.add("x", "y", "assistant")
        self.a.proposals.update(1, status="building")
        self.assertIn("Оборвётся: разработка №1", self.ask().text)

    def test_cancel_does_nothing(self):
        self.deploy()
        r = self.ask()
        back, _ = self.a.assistant.handle_callback(r.buttons[0][-1][1])
        self.assertIn("Отменено", back.text)
        self.assertFalse(self.a.restarter.requested)
        self.assertFalse((self.home / "data" / "state" / "restart.json").exists())

    def test_yes_sets_flag_silently_and_loop_exits(self):
        self.deploy()
        r = self.ask()
        back, toast = self.a.assistant.handle_callback(r.buttons[0][0][1])
        self.assertEqual(back.text, "")  # No separate 'Restarting' message in chat, only a toast
        self.assertEqual(toast, "Перезапускаю")
        self.assertTrue(self.a.restarter.requested)
        self.a.run(max_loops=5)  # Without Telegram: first iteration exits immediately without calling tick()
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("перезапуск по кнопке: выход", log)

    def test_probation_started_after_question_refuses_on_yes(self):
        self.deploy()
        r = self.ask()
        self.deploy({"tag": "v1", "since": 0})
        back, _ = self.a.assistant.handle_callback(r.buttons[0][0][1])
        self.assertIn("проверка выкатки", back.text)
        self.assertFalse(self.a.restarter.requested)

    def test_next_start_sends_one_message_with_version(self):
        self.deploy()
        r = self.ask()
        self.a.assistant.handle_callback(r.buttons[0][0][1])
        b = App(self.home, provider=EchoProvider("ответ"), send=lambda t: None)
        tg = FakeTg()
        b.announce_restart(tg)
        b.announce_restart(tg)
        self.assertEqual(len(tg.sent), 1)
        self.assertTrue(tg.sent[0].startswith(f"Сервис поднят, v{__version__}"), tg.sent[0])
        self.assertFalse((self.home / "data" / "state" / "restart.json").exists())
        log = (self.home / "data" / "logs" / "service.log").read_text(encoding="utf-8")
        self.assertIn("перезапуск по кнопке: поднят", log)

    def test_plain_start_is_silent(self):
        tg = FakeTg()
        self.a.announce_restart(tg)
        self.assertEqual(tg.sent, [])

    def test_send_failure_goes_to_errors_log(self):
        self.deploy()
        self.a.restarter.request()
        self.a.announce_restart(FakeTg(fail=True))
        self.assertIn("не ушло", (self.home / "data" / "logs" / "errors.log").read_text(encoding="utf-8"))

    def test_broken_state_file_still_announces_and_logs(self):
        p = self.home / "data" / "state" / "restart.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{", encoding="utf-8")
        tg = FakeTg()
        self.a.announce_restart(tg)
        self.assertEqual(len(tg.sent), 1)
        self.assertIn("restart.json", (self.home / "data" / "logs" / "errors.log").read_text(encoding="utf-8"))

    def test_in_menu_and_help(self):
        items, _ = self.a.assistant.menu()
        self.assertIn("restart", [n for n, _ in items])
        self.assertIn("/restart", self.a.assistant.handle_full("/help").text)


if __name__ == "__main__":
    unittest.main()

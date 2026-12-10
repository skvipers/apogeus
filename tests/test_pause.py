"""Пауза /stop и /start: команды идут, текст не уходит в модель, фоновое не стартует, состояние на диске."""
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.modsystem import Job
from apogeus.llm.providers import EchoProvider
from tests.test_improve import quiet_home


class FakeTg:
    def __init__(self):
        self.to, self.owner = [], []

    def send_to(self, chat, text):
        self.to.append((chat, text))

    def send(self, text, buttons=None):
        self.owner.append((text, buttons))


class PauseTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(quiet_home(self._t.name))
        self.a = App(self.home, provider=EchoProvider("ответ"), send=lambda t: None)
        self.a.assistant.render = False
        self.asst = self.a.assistant
        self.ran = []
        self.a.registry.jobs[:] = [Job("x", 30, lambda: self.ran.append("other"), "initiative"),
                                   Job("due", 30, lambda: self.ran.append("rem"), "reminders")]

    def tearDown(self):
        self._t.cleanup()

    def test_stop_and_start_texts_and_button(self):
        r = self.asst.handle_full("/stop")
        self.assertEqual(r.text, "Пауза. Слушаю только команды.")
        self.assertEqual(len(r.buttons), 1)
        self.assertEqual(r.buttons[0][0][0], "Запустить")
        self.assertFalse(r.files)
        # Button executes /start
        back, _ = self.asst.handle_callback(r.buttons[0][0][1])
        self.assertEqual(back.text, "Работаю.")
        self.assertFalse(self.asst.pause.paused)

    def test_start_without_pause(self):
        self.assertEqual(self.asst.handle_full("/start").text, "Работаю.")

    def test_stop_twice(self):
        self.asst.handle_full("/stop")
        self.assertEqual(self.asst.handle_full("/stop").text, "Уже на паузе.")

    def test_plain_text_not_sent_to_model_and_noticed_once(self):
        calls = []
        orig = self.asst.dialog
        self.asst.dialog = lambda t: calls.append(t) or orig(t)
        self.asst.handle_full("/stop")
        first = self.asst.handle_full("привет")
        self.assertIn("на паузе", first.text)
        self.assertTrue(first.buttons)
        self.assertEqual(self.asst.handle_full("ещё раз").text, "")  # Second message gets silence
        self.assertEqual(calls, [])
        self.asst.handle_full("/start")
        self.asst.handle_full("теперь можно")
        self.assertEqual(calls, ["теперь можно"])

    def test_commands_work_in_pause(self):
        self.asst.handle_full("/stop")
        self.assertIn("Команды", self.asst.handle_full("/help").text)
        self.assertNotIn("Не знаю команды", self.asst.handle_full("/status").text)
        self.assertEqual(self.asst.handle_full("/pending").text, "Ничего не ждёт подтверждения.")

    def test_state_survives_restart_and_is_logged(self):
        self.asst.handle_full("/stop")
        b = App(self.home, provider=EchoProvider("ответ"), send=lambda t: None)
        self.assertTrue(b.assistant.pause.paused)
        b.assistant.handle_full("/start")
        c = App(self.home, provider=EchoProvider("ответ"), send=lambda t: None)
        self.assertFalse(c.assistant.pause.paused)
        log = (self.home / "data" / "logs" / "pause.log").read_text(encoding="utf-8")
        self.assertIn("включена", log)
        self.assertIn("снята", log)
        events = [h["text"] for h in self.asst.history() if h["role"] == "event"]
        self.assertTrue(any("/stop" in e for e in events) and any("/start" in e for e in events))

    def test_broken_state_file_means_paused(self):
        p = self.asst.pause.path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{не json", encoding="utf-8")
        self.assertTrue(self.asst.pause.paused)

    def test_background_jobs_do_not_start_in_pause_but_reminders_do(self):
        self.asst.handle_full("/stop")
        self.a.tick()
        self.assertEqual(self.ran, ["rem"])
        self.asst.handle_full("/start")
        self.a.tick()
        self.assertIn("other", self.ran)  # Deferred job runs once unpaused

    def test_improver_not_pumped_in_pause(self):
        calls = []
        self.a.improver.pump = lambda: calls.append("pump")
        self.a.improver.reconcile = lambda: calls.append("reconcile")
        self.asst.handle_full("/stop")
        self.a.tick()
        self.assertEqual(calls, [])
        self.asst.handle_full("/start")
        self.a.tick()
        self.assertIn("pump", calls)

    def test_reviews_and_digest_not_sent_in_pause(self):
        sent = []
        self.a.notifier.send = lambda t, b=None: sent.append(t)
        st = self.a.notifier._state()
        st["queue"] = ["накопилось"]
        self.a.notifier._save(st)
        self.a.notifier.style = lambda: {"quiet_hours": "00:00-00:00", "initiative_per_day": 99}
        self.a.notifier.now = lambda: __import__("datetime").datetime(2026, 1, 1, 12, 0)
        self.a.registry.due_reviews = lambda: sent.append("review") or []
        self.asst.handle_full("/stop")
        self.a.tick()
        self.assertEqual(sent, [])
        self.asst.handle_full("/start")  # Sanity check: without pause, the same input goes through
        self.a.tick()
        self.assertNotIn("review", sent)
        self.a.cfg.data.setdefault("modules", {})["review_reminders"] = True
        self.a.tick()
        self.assertIn("review", sent)
        self.assertTrue(any("накопилось" in s for s in sent))

    def test_guest_gets_no_reply_in_pause(self):
        tg = FakeTg()
        self.a.contacts.sender = lambda cid, text: None
        self.a.contacts.intake({"chat_id": 222, "name": "Иван", "username": "", "text": "/start"})
        self.asst.handle_callback("ct:add:222")
        r = self.asst.handle_full("/guest add Иван")
        self.asst.handle_callback(r.buttons[0][0][1])
        self.assertTrue(self.a.guests.is_guest(222))
        self.asst.handle_full("/stop")
        self.a.on_stranger(tg, {"chat_id": 222, "name": "Иван", "username": "", "text": "привет"})
        self.assertEqual(tg.to, [])
        self.assertEqual(tg.owner, [])
        log = (self.home / "data" / "logs" / "pause.log").read_text(encoding="utf-8")
        self.assertIn("сообщение гостя 222", log)

    def test_menu_has_stop_and_start(self):
        names = [n for n, _ in self.asst.menu()[0]]
        self.assertIn("stop", names)
        self.assertIn("start", names)


if __name__ == "__main__":
    unittest.main()

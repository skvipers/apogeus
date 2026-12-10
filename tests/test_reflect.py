"""Хвосты (@followup), обход (ассистент пишет первым по наблюдениям) и новые источники «Инициативы»."""
import datetime as dt
import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.runtime.followups import Followups
from apogeus.llm.providers import EchoProvider, ProviderError
from test_improve import quiet_home

spec = importlib.util.spec_from_file_location(
    "initiative_mod", Path(__file__).resolve().parent.parent / "modules" / "system" / "initiative" / "module.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class FollowupsTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.f = Followups(Path(self._t.name) / "state" / "followups.json")
        self.today = dt.date(2026, 11, 11)

    def tearDown(self):
        self._t.cleanup()

    def test_add_close_and_due_formats(self):
        self.assertIn("хвост №1 на 13.11", self.f.add("2", "Спросить про статус ИП на rs.ge", self.today))
        self.assertIn("на 05.01", self.f.add("05.01", "Итоги года", self.today))       # Next year
        self.assertEqual(self.f.open_items()[1]["due"], "2027-01-05")
        self.assertIn("уже есть", self.f.add("5", "спросить про статус ИП на rs.ge", self.today))
        self.assertIn("не понят", self.f.add("999", "x", self.today))
        self.assertIn("нет текста", self.f.add("1", " ", self.today))
        self.assertIn("закрыт", self.f.close(1, self.today))
        self.assertIn("нет", self.f.close(1, self.today))
        self.assertEqual([i["id"] for i in self.f.open_items()], [2])

    def test_apply_strips_directives_and_limits(self):
        text, notes = self.f.apply("Проверь rs.ge.\n@followup 2 | Спросить про ИП\n@followup 3 | Второй\n"
                                   "@followup 4 | Третий лишний")
        self.assertEqual(text, "Проверь rs.ge.")
        self.assertEqual(len(notes), 2)
        text, notes = self.f.apply("Готово.\n@followup done №1")
        self.assertEqual((text, notes), ("Готово.", ["хвост №1 закрыт"]))
        self.assertIn("№2", self.f.prompt())

    def test_corrupt_file_starts_empty(self):
        self.f.path.parent.mkdir(parents=True)
        self.f.path.write_text("[", encoding="utf-8")
        self.assertEqual(self.f.open_items(), [])
        self.assertIn("хвост №1", self.f.add("1", "x"))


class TriggerTests(unittest.TestCase):
    now = dt.datetime(2026, 11, 11, 19, 0)

    def test_idle_backlog_one_item_for_all(self):
        ts = self.now.timestamp()
        props = [{"id": 38, "status": "new", "title": "Глотаются исключения", "ts": ts - 3 * 86400},
                 {"id": 40, "status": "new", "title": "Лишний файл", "ts": ts - 2 * 86400},
                 {"id": 58, "status": "new", "title": "Свежая", "ts": ts - 3600},
                 {"id": 60, "status": "ready", "title": "HTML", "ts": ts - 5 * 86400}]
        out = m.trigger_idle_backlog(props, ts)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], "idle:38-40")
        self.assertIn("№38", out[0][1])
        self.assertIn("3 дн.", out[0][1])
        self.assertNotIn("№58", out[0][1])
        self.assertEqual(m.trigger_idle_backlog([], ts), [])

    def test_followups_due(self):
        items = [{"id": 1, "due": "2026-11-11", "text": "Спросить про ИП", "created": "2026-11-09"},
                 {"id": 2, "due": "2026-11-12", "text": "рано"},
                 {"id": 3, "due": "2026-11-01", "text": "закрыт", "done": "2026-11-02"}, "мусор"]
        out = m.trigger_followups(items, self.now.date())
        self.assertEqual([k for k, _ in out], ["follow:1:2026-11-11"])
        self.assertIn("Спросить про ИП", out[0][1])
        self.assertEqual(m.trigger_followups(None, self.now.date()), [])

    def test_progress_line_rate_and_eta(self):
        ts = self.now.timestamp()
        line, done, days = m.progress_line("progress:x", {"have": 4, "need": 200, "since": ts - 7 * 86400,
                                                          "what": "Исходы", "unit": "исходов"}, ts)
        self.assertFalse(done)
        self.assertIn("4 из 200 исходов за 7 дн.", line)
        self.assertIn("0.6 в день", line)
        self.assertIn("~11 мес.", line)
        zero = m.progress_line("x", {"have": 0, "need": 200, "since": ts - 7 * 86400}, ts)[0]
        self.assertIn("не будет никогда", zero)
        self.assertTrue(m.progress_line("x", {"have": 200, "need": 200, "since": ts - 86400}, ts)[1])
        self.assertIn("только начался", m.progress_line("x", {"have": 0, "need": 5, "since": ts - 60}, ts)[0])
        self.assertIsNone(m.progress_line("x", {"have": "?", "need": 5, "since": ts}, ts))
        self.assertIsNone(m.progress_line("x", {"have": 1, "need": 0, "since": ts}, ts))

    def test_progress_trigger_weekly_and_done(self):
        ts = self.now.timestamp()
        col = {"progress:initiative": {"have": 0, "need": 200, "since": ts - 7 * 86400, "what": "Исходы"},
               "progress:fresh": {"have": 1, "need": 10, "since": ts - 86400},
               "progress:full": {"have": 10, "need": 10, "since": ts - 86400}}
        keys = [k for k, _ in m.trigger_progress(col, self.now)]
        self.assertEqual(keys, ["progress:full:done", "progress:initiative:2026w46"])

    def test_digest_has_everything(self):
        ts = self.now.timestamp()
        d = m.build_digest(m.DEFAULTS, self.now, {"owner_ts": ts - 5 * 3600},
                           [{"text": "Подошёл срок хвоста №1"}],
                           [{"id": 1, "due": "2026-11-11", "text": "Спросить про ИП"}],
                           {"progress:initiative": {"have": 0, "need": 200, "since": ts - 7 * 86400, "what": "Исходы"}},
                           [{"id": 60, "status": "ready", "title": "Отчёты в HTML"}])
        for part in ("Подошёл срок хвоста №1", "СРОК ПОДОШЁЛ", "Исходы: 0 из 200", "№60 [готово, ждёт выкатки]",
                     "Владелец писал 5 ч назад", "ещё не писал"):
            self.assertIn(part, d)


class Sequence(EchoProvider):
    def __init__(self, replies):
        super().__init__()
        self.replies = list(replies)

    def complete(self, system, prompt):
        self.calls.append((system, prompt))
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        from apogeus.llm.providers import Completion
        return Completion(text=r, provider="echo")


class ReflectTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.sent = []

    def tearDown(self):
        self._t.cleanup()

    def app(self, replies):
        self.provider = Sequence(replies)
        app = App(quiet_home(self._t.name), provider=self.provider, send=self.sent.append)
        app.assistant.render = False
        return app

    def run_reflect(self, app, digest, fallback=""):
        self.assertTrue(app.registry.reflect("Инициатива", digest, fallback))
        for _ in range(200):
            if not app._reflecting:
                break
            time.sleep(0.02)
        app.drain_outbox(None)
        app.notifier.flush()

    def history(self, app):
        p = app.assistant.history_path
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []

    def test_model_writes_in_own_voice_and_directives_work(self):
        app = self.app(["Исходов инициативы ноль за неделю — так модель не обучить. Предлагаю считать и реакции.\n"
                        "@followup 7 | Сверить темп сбора исходов"])
        self.run_reflect(app, "Сбор данных:\n- Исходы: 0 из 200 за 7 дн.")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Исходов инициативы ноль", self.sent[0])
        self.assertIn("хвост №1", self.sent[0])
        self.assertNotIn("@followup", self.sent[0])
        system, prompt = self.provider.calls[0]
        self.assertIn("владелец тебе НЕ писал", prompt)
        self.assertIn("Исходы: 0 из 200", prompt)
        self.assertNotIn("Новое сообщение владельца", prompt)
        self.assertIn("## Хвосты", system)
        rows = self.history(app)
        self.assertEqual([r["role"] for r in rows], ["assistant"])       # No fabricated owner turn
        self.assertTrue(rows[0]["text"].startswith("Исходов"))
        self.assertEqual(rows[0]["source"]["kind"], "initiative")
        self.assertEqual(len(app.assistant.followups.open_items()), 1)
        self.assertIn("написал", app.assistant.reflect_log.read_text(encoding="utf-8"))

    def wait_reflect(self, app):
        for _ in range(200):
            if not app._reflecting:
                break
            time.sleep(0.02)
        app.drain_outbox(None)
        app.notifier.flush()

    def test_followup_waiting_for_deploy_wakes_right_after_it(self):
        # Regression: follow-up scheduled after deploy #74 did not trigger a model turn once deployed
        app = self.app(["Выкатка прошла — запустил ресёрч.\n@followup done 1"])
        p = app.proposals.add("Модель для агента", "x", "owner")
        app.assistant.followups.add("2", f"после выкатки №{p['id']} запустить researcher по Open Jarvis")
        app.assistant.followups.add("2", "просто вернуться к теме через два дня")
        self.assertFalse(app.wake_deploy_followups())            # Not deployed yet — wait
        app.proposals.update(p["id"], status="deployed")
        app._followups_checked = 0
        self.assertTrue(app.wake_deploy_followups())
        self.wait_reflect(app)
        system, prompt = self.provider.calls[0]
        self.assertIn(f"хвост №1 (ждал выкатки №{p['id']})", prompt)
        observations = prompt.split("## Наблюдения")[1].split("Как решать")[0]
        self.assertNotIn("просто вернуться", observations)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("запустил ресёрч", self.sent[0])
        self.assertEqual([i["id"] for i in app.assistant.followups.open_items()], [2])
        app._followups_checked = 0
        self.assertFalse(app.wake_deploy_followups())            # Does not wake a second time for the same deploy

    def test_woken_followup_is_not_woken_again_when_model_keeps_it(self):
        app = self.app(["Пока не запускаю, сначала уточню ссылку."])
        p = app.proposals.add("X", "x", "owner")
        app.proposals.update(p["id"], status="deployed")
        app.assistant.followups.add("3", f"после выкатки №{p['id']} спросить владельца")
        self.assertTrue(app.wake_deploy_followups())
        self.wait_reflect(app)
        app._followups_checked = 0
        self.assertFalse(app.wake_deploy_followups())             # Follow-up stays open but was already woken
        self.assertEqual(len(app.assistant.followups.open_items()), 1)

    def test_no_means_silence(self):
        app = self.app(["НЕТ."])
        self.run_reflect(app, "Владелец писал 1 ч назад.")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.history(app), [])
        self.assertIn("НЕТ", app.assistant.reflect_log.read_text(encoding="utf-8"))

    def test_fallback_when_model_silent_or_down(self):
        app = self.app(["нет", ProviderError("HTTP 403")])
        self.run_reflect(app, "x", "Доработка №60 готова и ждёт ответа.")
        self.assertEqual(self.sent, ["[Инициатива] Доработка №60 готова и ждёт ответа."])
        self.assertIn("«НЕТ» не подходит", self.provider.calls[0][1])
        self.run_reflect(app, "x", "На C: осталось 5 ГБ.")
        self.assertEqual(self.sent[-1], "[Инициатива] На C: осталось 5 ГБ.")
        self.assertIn("reflect", (Path(self._t.name) / "data" / "logs" / "errors.log").read_text(encoding="utf-8"))

    def test_dialog_followup_note_and_prompt_list(self):
        app = self.app(["Проверь статус на rs.ge.\n@followup 2 | Спросить, жив ли грузинский ИП", "ок"])
        out = app.assistant.handle("у меня приостановленное ИП в Грузии")
        self.assertIn("(хвост №1 на", out)
        system, _ = app.assistant.build_prompt("x")
        self.assertIn("№1 до", system)
        self.assertIn("жив ли грузинский ИП", system)

    def test_module_think_once_a_day_and_progress_provider(self):
        app = self.app([])
        calls = []
        app.registry.reflect = lambda name, digest, fallback: calls.append((digest, fallback)) or True
        job = next(j for j in app.registry.jobs if j.module_id == "initiative")
        mod = app.registry.data_dir / "modules" / "initiative"
        (mod / "config.json").write_text(json.dumps(
            {"night": "00:00-00:00", "think_hours": "00:00-23:59", "low_gb": 0, "day_factor": {}}), encoding="utf-8")
        job.fn()
        job.fn()
        self.assertEqual(len(calls), 1)                       # Reflection runs once per day
        digest, fallback = calls[0]
        self.assertEqual(fallback, "")                        # Nothing accumulated — silence is allowed
        self.assertIn("Исходы моих инициативных сообщений", digest)
        self.assertIn("0 из 200", digest)
        self.assertIn("think started", (mod / "journal.log").read_text(encoding="utf-8"))
        # Follow-up is due -> crosses threshold -> mandatory message with fallback text
        app.assistant.followups.add("0", "Спросить про ИП")
        st = json.loads((mod / "state.json").read_text(encoding="utf-8"))
        st.pop("think_day")
        (mod / "state.json").write_text(json.dumps(st), encoding="utf-8")
        job.fn()
        self.assertEqual(len(calls), 2)
        self.assertIn("Подошёл срок хвоста №1", calls[1][1])
        self.assertIn("Спросить про ИП", calls[1][0])
        log = [json.loads(x) for x in (mod / "log.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(log[-1]["category"], "follow")


if __name__ == "__main__":
    unittest.main()

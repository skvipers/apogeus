"""Сбой разработки/агента: ход модели с вердиктом вместо сухого «не получилось», без повторов."""
import queue
import tempfile
import time
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_recover import quiet_home


class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(quiet_home(Path(self._t.name) / "home"))

    def tearDown(self):
        self._t.cleanup()

    def app(self, reply):
        self.provider = EchoProvider(reply)
        a = App(self.home, provider=self.provider, send=lambda t: None)
        a.assistant.render = False
        a.assistant.handle("/propose Икс: игрек")
        a.proposals.update(1, status="failed", started=111, tests="OK")
        return a

    def collect(self, a, n=1):
        out = []
        for _ in range(n):
            try:
                out.append(a.outbox.get(timeout=5))
            except queue.Empty:
                break
        return out

    def finish(self, a, replies):
        return [a.assistant.finish_triage(*r.triage) for r in replies]


class DevFailureTests(Base):
    def test_verdict_closes_followup_without_leaking_or_replaying_other_directives(self):
        a = self.app("")
        a.assistant.followups.add("1", "Проверить сборку №1")
        a.assistant.followups.add("1", "Проверить сборку №10")
        raw = "Проверка завершена.\n@followup done 1\n@followup done 2\n@develop Лишнее: лишнее\n@retry"
        for _ in range(2):
            reply = a.assistant.finish_triage(raw, "Запасной ответ", "/improve 1", proposal_id=1)
            self.assertEqual(reply.text, "Проверка завершена.")
            self.assertEqual(len(reply.buttons), 1)
        self.assertEqual([i["id"] for i in a.assistant.followups.open_items()], [2])
        self.assertIsNone(a.proposals.get(2))

    def test_verdict_replaces_dry_message_and_retry_button(self):
        a = self.app("Нужен повтор. Сбой случайный: тесты упали на таймауте.\n@retry")
        a.improver.report_failure(1, "тесты не прошли", "упало")
        (r,) = self.finish(a, self.collect(a))
        self.assertTrue(r.text.startswith("Нужен повтор."), r.text)
        self.assertEqual(r.source, {"kind": "initiative"})
        self.assertNotIn("@retry", r.text)
        self.assertNotIn("не получилось", r.text)
        self.assertEqual(len(r.buttons), 1)
        # Model received the facts and instructions to deliver a verdict
        self.assertIn("Сбой разработки №1", self.provider.calls[0][1])
        self.assertIn("вердикт", self.provider.calls[0][1])

    def test_no_button_when_obsolete(self):
        a = self.app("Устарело, закрой: уже сделано в v0.8.50.")
        a.improver.report_failure(1, "агент ничего не закоммитил", "")
        (r,) = self.finish(a, self.collect(a))
        self.assertTrue(r.text.startswith("Устарело"))
        self.assertEqual(r.buttons, [])

    def test_same_failure_reported_once(self):
        a = self.app("Нужен повтор.\n@retry")
        a.improver.report_failure(1, "тесты не прошли", "")
        a.improver.report_failure(1, "тесты не прошли", "")  # recover/verify deduplicate
        self.assertEqual(len(self.collect(a, 2)), 1)
        # New run (different start timestamp) counts as a new failure
        a.proposals.update(1, started=222)
        a.improver.report_failure(1, "тесты не прошли", "")
        self.assertEqual(len(self.collect(a, 1)), 1)

    def test_model_down_falls_back_to_plain_text_with_retry(self):
        a = self.app("")  # Empty model reply
        a.improver.report_failure(1, "ошибка запуска", "OSError: x")
        (r,) = self.finish(a, self.collect(a))
        self.assertIn("нужен повтор", r.text.lower())
        self.assertIn("OSError", r.text)
        self.assertEqual(r.source, {"kind": "system"})
        self.assertEqual(len(r.buttons), 1)

    def test_no_hook_keeps_direct_notice(self):
        a = self.app("x")
        sent = []
        a.improver.on_failure = None
        a.improver.notify = lambda text, **kw: sent.append(text)
        a.improver.report_failure(1, "тесты не прошли", "упало")
        self.assertEqual(len(sent), 1)
        self.assertIn("/improve 1", sent[0])


class AgentFailureTests(Base):
    def test_agent_failure_goes_through_triage_once(self):
        a = self.app("Упёрлось в права: агенту нужен web. Дай ему инструмент web.")
        agent = {"name": "researcher"}
        a.agents._report_failure(agent, "найди X", RuntimeError("нет прав"), 5)
        a.agents._report_failure(agent, "найди X", RuntimeError("нет прав"), 5)
        got = self.collect(a, 2)
        self.assertEqual(len(got), 1)
        (r,) = self.finish(a, got)
        self.assertTrue(r.text.startswith("Упёрлось в права"))
        self.assertEqual(r.buttons, [])  # Agents have no retry command button
        self.assertIn("Сбой агента researcher", self.provider.calls[0][1])


if __name__ == "__main__":
    unittest.main()

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.channels.delivery import decode_report, encode_report
from apogeus.modsystem.api import ModuleAPI
from apogeus.runtime.notifier import BulletinText, Notifier, current_message_source, message_source
from test_improve import quiet_home
from test_reflect import Sequence


class NotificationSources(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(quiet_home(tmp.name))

    def test_queued_bulletin_retains_type_after_restart(self):
        now = dt.datetime(2027, 1, 4, 6)
        received = []
        def notifier():
            return Notifier(self.home, lambda: {}, received.append, now=lambda: now)
        self.assertEqual(notifier().notify(BulletinText("Сводка")), "queued")
        now = now.replace(hour=12)
        self.assertTrue(notifier().flush())
        self.assertIsInstance(received[0], BulletinText)

    def test_module_notifications_reports_and_model_reflection(self):
        app = App(self.home, provider=Sequence(["НЕТ", "Пора выйти на прогулку."]))
        api = ModuleAPI(app.registry.manifests["initiative"], app.registry)
        module = {"kind": "module", "module_id": "initiative", "label": api.manifest.name}
        sent = []
        app.notifier.send = lambda text: sent.append((current_message_source(), text))
        api.notify("Событие", urgent=True)
        self.assertEqual(sent.pop(), (module, f"[{api.manifest.name}] Событие"))

        # Exercise the durable report encoding across both preparation and delivery.
        def deliver_next():
            reply = app.outbox.get(timeout=5)
            app._deliver_report(None, decode_report(encode_report(reply)))
            return sent.pop()

        api.report("Готов отчёт", "", "")
        self.assertEqual(deliver_next(), (module, "Готов отчёт"))
        self.assertTrue(api.reflect("Наблюдения", "Автоматическая сводка"))
        self.assertEqual(deliver_next(), (module, f"[{api.manifest.name}] Автоматическая сводка"))
        self.assertTrue(api.reflect("Наблюдения", ""))
        self.assertEqual(deliver_next(), ({**module, "kind": "initiative"}, "Пора выйти на прогулку."))
        self.assertEqual([row["source"]["kind"] for row in app.assistant.history()],
                         ["module", "module", "initiative"])
        app.notifier.notify("Перезапуск", urgent=True)
        self.assertEqual(sent.pop(), ({"kind": "system"}, "Перезапуск"))

    def test_delayed_digest_keeps_only_a_shared_source_across_restart(self):
        now = dt.datetime(2026, 11, 3, 3)
        received = []
        def notifier():
            return Notifier(self.home, lambda: {},
                            lambda text: received.append(current_message_source()), now=lambda: now)

        module = {"kind": "module", "module_id": "calendar", "label": "Календарь"}
        first = notifier()
        with message_source(module):
            first.notify("Первое")
        now = now.replace(hour=12)
        self.assertTrue(notifier().flush())
        self.assertEqual(received.pop(), module)

        now = now.replace(day=4, hour=3)
        with message_source(module):
            first.notify("Событие")
        first.notify("Перезапуск")
        now = now.replace(hour=12)
        self.assertTrue(notifier().flush())
        self.assertEqual(received.pop(), {"kind": "system"})

        # A previous release stored only strings, without a source.
        first.path.write_text(json.dumps({"queue": ["[Проекты] старое уведомление"]}), encoding="utf-8")
        self.assertTrue(notifier().flush())
        self.assertEqual(received.pop(), {"kind": "system"})

"""Диспетчер действий: частота → права → подтверждение; уровни риска; «Всегда»."""
import tempfile
import time
import unittest
from pathlib import Path

from apogeus.permissions import Action, Level, Permissions, Risk


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.addCleanup(self._t.cleanup)
        self.dir = Path(self._t.name)
        self.ran = 0
        self.p = Permissions(self.dir)

    def act(self, risk=None, external=False, level=Level.ASK, name="m.x", desc="сделать x", fp=None):
        def run():
            self.ran += 1
            return "ok"
        return Action(name, level, desc, run, external, risk=risk, fingerprint=fp)

    def test_trivial_runs_immediately(self):
        o = self.p.submit(self.act(Risk.TRIVIAL))
        self.assertEqual((o.status, self.ran), ("reported", 1))

    def test_low_asks_once_then_remembers(self):
        o = self.p.submit(self.act(Risk.LOW))
        self.assertEqual(o.status, "pending")
        self.p.confirm(o.pending_id)  # Any confirmation is remembered
        self.assertEqual(self.p.submit(self.act(Risk.LOW)).status, "reported")
        self.assertEqual(self.ran, 2)

    def test_low_cancel_not_remembered(self):
        o = self.p.submit(self.act(Risk.LOW))
        self.p.reject(o.pending_id)
        self.assertEqual(self.p.submit(self.act(Risk.LOW)).status, "pending")

    def test_medium_asks_until_always(self):
        o = self.p.submit(self.act(Risk.MEDIUM))
        self.p.confirm(o.pending_id)  # 'Once'
        o = self.p.submit(self.act(Risk.MEDIUM))
        self.assertEqual(o.status, "pending")
        self.assertTrue(self.p.can_always(o.pending_id))
        self.p.confirm(o.pending_id, always=True)
        self.assertEqual(self.p.submit(self.act(Risk.MEDIUM)).status, "reported")

    def test_choice_is_per_fingerprint(self):
        o = self.p.submit(self.act(Risk.MEDIUM, fp="a"))
        self.p.confirm(o.pending_id, always=True)
        self.assertEqual(self.p.submit(self.act(Risk.MEDIUM, fp="a")).status, "reported")
        self.assertEqual(self.p.submit(self.act(Risk.MEDIUM, fp="b")).status, "pending")
        self.assertEqual(self.p.submit(self.act(Risk.MEDIUM, name="m.y", fp="a")).status, "pending")

    def test_default_fingerprint_is_description(self):
        o = self.p.submit(self.act(Risk.MEDIUM, desc="копировать A"))
        self.p.confirm(o.pending_id, always=True)
        self.assertEqual(self.p.submit(self.act(Risk.MEDIUM, desc="копировать A")).status, "reported")
        self.assertEqual(self.p.submit(self.act(Risk.MEDIUM, desc="копировать B")).status, "pending")

    def test_high_never_remembered_and_no_always(self):
        self.p.grants_path.parent.mkdir(parents=True)
        self.p.grants_path.write_text('["m.x"]', encoding="utf-8")
        o = self.p.submit(self.act(Risk.HIGH))
        self.assertEqual((o.status, self.ran), ("pending", 0))
        self.assertFalse(self.p.can_always(o.pending_id))
        self.p.confirm(o.pending_id, always=True)  # Even clicking 'Always' never remembers high-risk actions
        self.assertEqual(self.p.submit(self.act(Risk.HIGH)).status, "pending")
        self.assertFalse(self.p.choices_path.exists())

    def test_external_is_high(self):
        o = self.p.submit(self.act(Risk.TRIVIAL, external=True))
        self.assertEqual(o.status, "pending")
        self.assertFalse(self.p.can_always(o.pending_id))
        self.p.confirm(o.pending_id, always=True)
        self.assertEqual(self.p.submit(self.act(external=True)).status, "pending")

    def test_default_risk_is_medium(self):
        o = self.p.submit(self.act())
        self.assertTrue(self.p.can_always(o.pending_id))
        self.assertIn("Риск: средний", o.text)

    def test_no_channel_rejects_when_confirmation_needed(self):
        self.p.channel = lambda: False
        o = self.p.submit(self.act(Risk.MEDIUM))
        self.assertEqual((o.status, self.ran, self.p.pending), ("failed", 0, {}))
        self.assertEqual(self.p.submit(self.act(Risk.TRIVIAL)).status, "reported")  # No confirmation prompt needed
        self.assertEqual(self.p.submit(self.act(level=Level.FREE)).status, "done")

    def test_rate_limit_comes_first(self):
        self.p.RATE_MAX = 2
        self.p.channel = lambda: self.fail("до проверки частоты канал не спрашивают")
        self.p.submit(self.act(level=Level.FREE))
        self.p.submit(self.act(level=Level.FREE))
        o = self.p.submit(self.act(Risk.TRIVIAL))
        self.assertEqual((o.status, self.ran), ("failed", 2))
        self.assertIn("Слишком часто", o.text)

    def test_pending_expires_after_24h(self):
        o = self.p.submit(self.act(Risk.MEDIUM))
        self.p.pending[o.pending_id].created = time.time() - 25 * 3600
        self.assertEqual(self.p.confirm(o.pending_id).status, "failed")
        self.assertEqual(self.ran, 0)

    def test_broken_choices_file_logged_and_asks_again(self):
        seen = []
        p = Permissions(self.dir, on_problem=lambda w, m: seen.append(w))
        p.choices_path.parent.mkdir(parents=True)
        p.choices_path.write_text("{oops", encoding="utf-8")
        self.assertEqual(p.submit(self.act(Risk.LOW)).status, "pending")
        self.assertEqual(seen, ["choices"])

    def test_choice_survives_restart(self):
        o = self.p.submit(self.act(Risk.MEDIUM))
        self.p.confirm(o.pending_id, always=True)
        self.assertEqual(Permissions(self.dir).submit(self.act(Risk.MEDIUM)).status, "reported")

    def test_old_confirmation_cannot_confirm_new_request(self):
        old = self.p.submit(self.act(Risk.HIGH)).pending_id
        self.assertGreaterEqual(old, 100_000)
        self.assertLessEqual(old, 999_999)
        restarted = Permissions(self.dir)
        new = restarted.submit(self.act(Risk.HIGH)).pending_id
        self.assertGreaterEqual(new, 100_000)
        self.assertLessEqual(new, 999_999)
        self.assertNotEqual(old, new)
        self.assertEqual(restarted.confirm(old).status, "failed")
        self.assertEqual(restarted.confirm(1).status, "failed")
        self.assertIn(new, restarted.pending)
        self.assertEqual(self.ran, 0)

    def test_escalated_risk_ignores_old_choice(self):
        o = self.p.submit(self.act(Risk.MEDIUM))
        self.p.confirm(o.pending_id, always=True)
        self.assertEqual(self.p.submit(self.act(Risk.HIGH)).status, "pending")


class ButtonsTests(unittest.TestCase):
    def test_buttons_by_risk(self):
        from apogeus.app import App
        from tests.test_core import quiet_home
        from apogeus.llm.providers import EchoProvider
        with tempfile.TemporaryDirectory() as t:
            a = App(quiet_home(t), provider=EchoProvider()).assistant
            run = lambda: "ok"
            m = a.permissions.submit(Action("t.m", Level.ASK, "средний", run, risk=Risk.MEDIUM))
            h = a.permissions.submit(Action("t.h", Level.ASK, "высокий", run, risk=Risk.HIGH))
            self.assertEqual([b[0] for b in a.confirm_buttons(m.pending_id)[0]], ["Один раз", "Всегда", "Отмена"])
            self.assertEqual([b[0] for b in a.confirm_buttons(h.pending_id, "Отправить")[0]], ["Отправить", "Отмена"])
            # Clicking 'Always' remembers medium-risk actions
            r, _ = a.handle_callback(f"perm:alw:{m.pending_id}")
            self.assertIn("ok", r.text)
            self.assertEqual(a.permissions.submit(Action("t.m", Level.ASK, "средний", run, risk=Risk.MEDIUM)).status,
                             "reported")
            # High-risk ignores 'Always', even with forged callback data
            a.handle_callback(f"perm:alw:{h.pending_id}")
            self.assertEqual(a.permissions.submit(Action("t.h", Level.ASK, "высокий", run, risk=Risk.HIGH)).status,
                             "pending")


if __name__ == "__main__":
    unittest.main()

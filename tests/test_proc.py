"""Тесты apogeus.proc (run_process, kill_tree, BackgroundSlot) и планировщика api.daily / api.weekly."""
import datetime as dt
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from apogeus.gateway import Gateway
from apogeus.modsystem import Manifest, ModuleAPI, Registry
from apogeus.permissions import Permissions
from apogeus.runtime.proc import BackgroundSlot, run_process


class RunProcessTests(unittest.TestCase):
    def test_ok_and_fail(self):
        with tempfile.TemporaryDirectory() as t:
            ok = run_process([sys.executable, "-c", "print('привет')"], t, timeout=10)
            self.assertTrue(ok.ok)
            self.assertEqual(ok.returncode, 0)
            self.assertIn("привет", ok.output)

            fail = run_process([sys.executable, "-c", "import sys; print('ой'); sys.exit(3)"], t, timeout=10)
            self.assertEqual(fail.status, "fail")
            self.assertEqual(fail.returncode, 3)
            self.assertIn("ой", fail.output)

    def test_timeout_kills_process_and_grandchildren_file_output(self):
        with tempfile.TemporaryDirectory() as t:
            prog = (
                "import subprocess, sys, time; "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                "time.sleep(30)"
            )
            t0 = time.monotonic()
            r = run_process([sys.executable, "-c", prog], t, timeout=1.0, file_output=True)
            self.assertEqual(r.status, "timeout")
            self.assertIsNone(r.returncode)
            self.assertLess(time.monotonic() - t0, 12.0)

    def test_stop_event_aborts_process(self):
        with tempfile.TemporaryDirectory() as t:
            stop = threading.Event()
            threading.Timer(0.4, stop.set).start()
            r = run_process([sys.executable, "-c", "import time; time.sleep(20)"], t, timeout=15, stop=stop)
            self.assertEqual(r.status, "stopped")
            self.assertIsNone(r.returncode)

    def test_streaming_on_line(self):
        with tempfile.TemporaryDirectory() as t:
            seen = []
            r = run_process([sys.executable, "-c", "print('a'); print('b')"], t, timeout=10, on_line=seen.append)
            self.assertTrue(r.ok)
            self.assertEqual(seen, ["a", "b"])
            self.assertEqual(r.output, "a\nb")


class BackgroundSlotTests(unittest.TestCase):
    def test_start_prevents_overlap_and_releases_after_error(self):
        slot = BackgroundSlot("demo")
        gate = threading.Event()
        done = threading.Event()

        def slow():
            gate.wait(5)
            done.set()

        self.assertTrue(slot.start("one", slow))
        self.assertEqual(slot.current, "one")
        self.assertFalse(slot.start("two", lambda: None))
        self.assertEqual(slot.request_stop(), "one")
        self.assertTrue(slot.stop_event.is_set())
        gate.set()
        self.assertTrue(done.wait(3))
        deadline = time.monotonic() + 2
        while slot.running and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(slot.running)
        self.assertEqual(slot.request_stop(), "")

    def test_run_sync_or_bg_sync_and_late(self):
        slot = BackgroundSlot("demo")
        got = slot.run_sync_or_bg(
            "fast", lambda: "ok", wait_s=2.0, on_late=lambda r, e: None,
            pending_text="жду", busy_error=RuntimeError,
        )
        self.assertEqual(got, "ok")

        late_done = threading.Event()
        late_box = []
        gate = threading.Event()

        def slow():
            gate.wait(5)
            return "поздно"

        pending = slot.run_sync_or_bg(
            "slow", slow, wait_s=0.05,
            on_late=lambda r, e: (late_box.append((r, e)), late_done.set()),
            pending_text="в фоне", busy_error=RuntimeError,
        )
        self.assertEqual(pending, "в фоне")
        with self.assertRaises(RuntimeError):
            slot.run_sync_or_bg("dup", lambda: "x", wait_s=0.1, on_late=lambda r, e: None,
                                pending_text="x", busy_error=RuntimeError)
        gate.set()
        self.assertTrue(late_done.wait(3))
        self.assertEqual(late_box, [("поздно", None)])


class ScheduleTests(unittest.TestCase):
    def _make_api(self, tmp: Path):
        reg = Registry(tmp / "mods", tmp / "data", Permissions(tmp / "data"), Gateway({}, {}, None), None, lambda *a, **k: None)
        m = Manifest(id="sched", name="Sched", status="active", hypothesis="h", created="2026-11-01")
        return reg, ModuleAPI(m, reg)

    def test_daily_respects_hour_once_per_day_and_retry_on_false(self):
        with tempfile.TemporaryDirectory() as t:
            reg, api = self._make_api(Path(t))
            now = [dt.datetime(2026, 11, 25, 8, 0)]
            reg.clock = lambda: now[0]
            calls = []
            retry = [True]

            @api.daily(9, "morning", every_s=30, state_file="sent.json")
            def morning(at):
                calls.append(at.isoformat())
                if retry[0]:
                    return False
                return {"status": "sent"}

            # Does not run before 09:00
            reg.run_due_jobs(now=100.0)
            self.assertEqual(calls, [])

            # At 09:30 returns False -> day is not marked done
            now[0] = dt.datetime(2026, 11, 25, 9, 30)
            reg.run_due_jobs(now=200.0)
            self.assertEqual(len(calls), 1)

            # At 10:00 retries and marks the day done
            retry[0] = False
            now[0] = dt.datetime(2026, 11, 25, 10, 0)
            reg.run_due_jobs(now=300.0)
            self.assertEqual(len(calls), 2)

            # At 11:00 the same day does not run again
            now[0] = dt.datetime(2026, 11, 25, 11, 0)
            reg.run_due_jobs(now=400.0)
            self.assertEqual(len(calls), 2)

            # Runs again the next day at 09:00
            now[0] = dt.datetime(2026, 11, 26, 9, 0)
            reg.run_due_jobs(now=500.0)
            self.assertEqual(len(calls), 3)

    def test_weekly_respects_weekday_and_iso_week(self):
        with tempfile.TemporaryDirectory() as t:
            reg, api = self._make_api(Path(t))
            # 2026-11-27 is Friday (weekday == 4)
            now = [dt.datetime(2026, 11, 26, 16, 0)]
            reg.clock = lambda: now[0]
            calls = []

            @api.weekly(4, 15, "friday", every_s=30)
            def friday(at):
                calls.append(at.date().isoformat())

            reg.run_due_jobs(now=100.0)  # Thursday
            self.assertEqual(calls, [])

            now[0] = dt.datetime(2026, 11, 27, 14, 59)  # Friday before 15:00
            reg.run_due_jobs(now=200.0)
            self.assertEqual(calls, [])

            now[0] = dt.datetime(2026, 11, 27, 15, 5)  # Friday at 15:05
            reg.run_due_jobs(now=300.0)
            self.assertEqual(calls, ["2026-11-27"])

            now[0] = dt.datetime(2026, 11, 27, 18, 0)  # Same Friday — does not run again
            reg.run_due_jobs(now=400.0)
            self.assertEqual(calls, ["2026-11-27"])

            now[0] = dt.datetime(2026, 12, 4, 15, 0)  # Next Friday
            reg.run_due_jobs(now=500.0)
            self.assertEqual(calls, ["2026-11-27", "2026-12-04"])


if __name__ == "__main__":
    unittest.main()

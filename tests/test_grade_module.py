"""Модуль textgrade: /grade запускает tools/textgrade.py только после «Запустить», в рабочей папке, с журналом."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apogeus.app import App
from test_folders import Scripted, quiet_home

_HAS_TEXTGRADE = (Path(__file__).resolve().parents[1] / "modules" / "installed" / "textgrade" / "module.py").is_file()


def setUpModule():
    if not _HAS_TEXTGRADE:
        raise unittest.SkipTest("private module textgrade is not present")

DIRTY = ("В современном мире заметки — это не просто список, а целая система — мощная и гибкая.\n"
         "Стоит отметить, что всё работает.")


class GradeModuleTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(quiet_home(Path(self._t.name) / "home"))
        self.mdir = self.home / "data" / "modules" / "textgrade"

    def tearDown(self):
        self._t.cleanup()

    def app(self):
        a = App(self.home, provider=Scripted(["ok"]), send=lambda t: None)
        a.assistant.render = False
        return a

    def test_without_text_shows_help(self):
        r = self.app().assistant.handle_full("/grade")
        self.assertIn("/grade <текст>", r.text)
        self.assertEqual(r.buttons, [])

    def test_nothing_runs_before_yes(self):
        a = self.app()
        with mock.patch("subprocess.run") as run:
            r = a.assistant.handle_full("/grade " + DIRTY)
            run.assert_not_called()
        self.assertEqual([b[0] for b in r.buttons[0]], ["Запустить", "Всегда", "Отмена"])
        self.assertEqual(r.buttons[0][0][1][:8], "perm:yes")
        self.assertNotIn(".txt", r.text)
        self.assertFalse((self.mdir / "work").exists() and list((self.mdir / "work").iterdir()))

    def test_yes_runs_tool_and_returns_report_only(self):
        a = self.app()
        r = a.assistant.handle_full("/grade " + DIRTY)
        pid = r.buttons[0][0][1].split(":")[2]
        out = a.assistant.handle(f"/yes {pid}")
        self.assertTrue(out.startswith("Грейдер текста:"), out)
        self.assertIn("стр. 1", out)
        self.assertNotIn(".txt", out)
        self.assertNotIn("Сделано", out)
        self.assertEqual(list((self.mdir / "work").iterdir()), [])  # Temp file removed
        log = (self.mdir / "grade.log").read_text(encoding="utf-8")
        self.assertIn("код 1", log)
        self.assertNotIn("заметки", log)  # Graded text is not written to the log

    def test_no_cancels(self):
        a = self.app()
        r = a.assistant.handle_full("/grade " + DIRTY)
        pid = r.buttons[0][0][1].split(":")[2]
        with mock.patch("subprocess.run") as run:
            self.assertIn("Отменено", a.assistant.handle(f"/no {pid}"))
            run.assert_not_called()

    def test_timeout_reported_and_logged(self):
        a = self.app()
        pid = a.assistant.handle_full("/grade " + DIRTY).buttons[0][0][1].split(":")[2]
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("x", 1)):
            out = a.assistant.handle(f"/yes {pid}")
        self.assertIn("завис", out)
        self.assertIn("таймаут", (self.mdir / "grade.log").read_text(encoding="utf-8"))
        self.assertEqual(list((self.mdir / "work").iterdir()), [])

    def test_too_long_text_refused(self):
        r = self.app().assistant.handle_full("/grade " + "слово " * 1000)
        self.assertIn("длиннее", r.text)
        self.assertEqual(r.buttons, [])

    def test_limits_parsed(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "modules" / "installed" / "textgrade"))
        try:
            import module as m  # noqa: PLC0415
            self.assertEqual(m.parse("--max 50 --min 5 текст"), ("текст", 5, 50))
        finally:
            sys.path.pop(0)
            sys.modules.pop("module", None)


if __name__ == "__main__":
    unittest.main()

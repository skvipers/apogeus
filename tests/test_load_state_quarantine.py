"""Битое состояние модулей notes/recs/reminders не затирается молча: копия .bad + строка в load_errors.log."""
import tempfile
import unittest
from pathlib import Path

from tests.test_modules import load_module


class LoadStateQuarantineTest(unittest.TestCase):
    def each(self):
        root = Path(__file__).resolve().parents[1] / "modules" / "installed"
        mids = ["notes", "reminders"]
        if (root / "recs" / "module.py").is_file():
            mids.insert(1, "recs")
        for mid in mids:
            with tempfile.TemporaryDirectory() as d:
                yield mid, load_module(mid), Path(d)

    def test_missing_file_is_normal(self):
        for mid, m, d in self.each():
            with self.subTest(mid):
                self.assertEqual(m.load_state(d / "s.json"), {"next": 1, "items": []})
                self.assertFalse((d / "load_errors.log").exists())

    def test_corrupt_file_kept_and_logged(self):
        for mid, m, d in self.each():
            with self.subTest(mid):
                p = d / "s.json"
                p.write_text("{битый", encoding="utf-8")
                self.assertEqual(m.load_state(p), {"next": 1, "items": []})
                self.assertEqual((d / "s.json.bad").read_text(encoding="utf-8"), "{битый")
                self.assertIn("s.json", (d / "load_errors.log").read_text(encoding="utf-8"))

    def test_wrong_shape_kept_and_first_copy_not_overwritten(self):
        for mid, m, d in self.each():
            with self.subTest(mid):
                p = d / "s.json"
                p.write_text('{"items": 5}', encoding="utf-8")
                m.load_state(p)
                p.write_text("[]", encoding="utf-8")
                m.load_state(p)
                self.assertEqual((d / "s.json.bad").read_text(encoding="utf-8"), '{"items": 5}')


if __name__ == "__main__":
    unittest.main()

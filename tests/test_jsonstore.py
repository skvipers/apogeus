import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apogeus.runtime.jsonstore import JsonStore, item_store


class JsonStoreTests(unittest.TestCase):
    def test_missing_default_is_fresh_and_next_id_is_restored(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "state.json"
            store = item_store(path)
            first = store.load()
            first["items"].append({"id": 7})
            self.assertEqual(store.load(), {"next": 1, "items": []})
            path.write_text('{"items": [{"id": 7}]}', encoding="utf-8")
            self.assertEqual(store.load(), {"next": 8, "items": [{"id": 7}]})

    def test_wrong_shape_is_quarantined(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "state.json"
            path.write_text('{"items": 5}', encoding="utf-8")
            self.assertEqual(item_store(path).load(), {"next": 1, "items": []})
            self.assertEqual((Path(t) / "state.json.bad").read_text(encoding="utf-8"), '{"items": 5}')
            self.assertIn("неожиданный формат", (Path(t) / "load_errors.log").read_text(encoding="utf-8"))

    def test_save_replaces_atomically_and_retries_windows_lock(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "state.json"
            store = JsonStore(path, {})
            real_replace = os.replace
            calls = 0

            def replace(src, dst):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise PermissionError("locked")
                return real_replace(src, dst)

            with mock.patch("apogeus.runtime.jsonstore.os.replace", side_effect=replace) as mocked, \
                    mock.patch("apogeus.runtime.jsonstore.time.sleep") as sleep:
                store.save({"ok": True})
            self.assertEqual(mocked.call_count, 2)
            sleep.assert_called_once_with(0.2)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"ok": True})
            self.assertFalse((Path(t) / "state.tmp").exists())


if __name__ == "__main__":
    unittest.main()

"""Blind historical repair fixture. check_source stays with the evaluator."""

CASE = {
    "id": "rotation",
    "base": "f75a95d6cbe60d00938d26ab4a568e13b738c2d3",
    "fixed": "56222edd787d0d42f5355dfed271b1917194d45f",
    "target": "apogeus/gateway.py",
    "task": (
        "Implement bounded rotation and failure recovery for Gateway's UTF-8 JSONL request log. "
        "Change only apogeus/gateway.py. Keep existing three-argument Gateway construction and the "
        "log_path=None case. Accept the keyword log_max_bytes, default 5 MiB. Gateway.messenger_setup "
        "must honor gateway.log_max_bytes with that default. Zero and negative limits disable rotation. "
        "Rotate before appending when the existing file has reached or exceeded the limit in bytes. "
        "Keep the current log plus the three most recent archives, named <stem>.1.jsonl through "
        "<stem>.3.jsonl. Preserve record order and entire UTF-8 lines. Several Gateway instances in "
        "one process may share the same path. A busy file on Windows must not lose previously recorded "
        "history. Allow brief lock contention to clear, then skip the record if writing is still "
        "impossible. Logging failures must never invalidate a network response or repeat the network "
        "operation. Count skipped records and summarize them in sibling service.log at most once "
        "per hour when possible. Resume normal logging after recovery and preserve log privacy."
    ),
    "skill_id": "filesystem-io-review",
    "skill_body": (
        "Review the contract of a filesystem change before editing. Identify the observable state "
        "before and after success, interruption, concurrent access and retry. Account for the operating "
        "systems the project supports. Use the existing format and encoding, and distinguish between "
        "logical data length and on-disk representation. Exercise the normal caller and real temporary "
        "files. Verify both the operation's return value and the contents left on disk after failure. "
        "Keep diagnostics free of sensitive input. Explain limits where filesystem guarantees differ."
    ),
    "check_source": r'''
import ctypes
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from apogeus.gateway import Gateway


class Rotation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "audit.jsonl"

    def rows(self, path):
        return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines()]

    def history(self):
        return {p.name: p.read_bytes() for p in self.root.glob("audit*.jsonl")}

    def test_archive_history(self):
        gw = Gateway({}, {}, self.path, log_max_bytes=1)
        for i in range(9):
            gw._log({"seq": i})
            os.utime(self.path, (1_000_000 + i,) * 2)
        self.assertEqual(set(self.history()), {"audit.jsonl", *(f"audit.{i}.jsonl" for i in (1, 2, 3))})
        self.assertEqual(self.rows(self.path), [{"seq": 8}])
        retained = sorted(self.rows(p)[0]["seq"] for p in self.root.glob("audit.*.jsonl"))
        self.assertEqual(retained, [5, 6, 7])

    def test_threshold_uses_existing_byte_size(self):
        original = '{"label":"текст-水"}\n'.encode()
        self.path.write_bytes(original)
        gw = Gateway({}, {}, self.path, log_max_bytes=len(original)+1)
        gw._log({"seq": 1})
        self.assertEqual(self.rows(self.path), [{"label":"текст-水"}, {"seq":1}])
        self.assertEqual(len(self.history()), 1)
        threshold = self.path.stat().st_size
        previous = self.path.read_bytes()
        Gateway({}, {}, self.path, log_max_bytes=threshold)._log({"seq": 2})
        self.assertEqual(self.rows(self.path), [{"seq":2}])
        self.assertIn(previous, [p.read_bytes() for p in self.root.glob("audit.*.jsonl")])

    @unittest.skipUnless(os.name == "nt", "Windows sharing makes an open archive irreplaceable")
    def test_archive_lock_preserves_all_existing_records(self):
        from ctypes import wintypes
        gw = Gateway({}, {}, self.path, log_max_bytes=1)
        for i in range(4):
            gw._log({"seq": i})
            os.utime(self.path, (1_000_000+i,) * 2)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        oldest = next(p for p in self.root.glob("audit.*.jsonl") if self.rows(p) == [{"seq":0}])
        before = self.history()
        handle = create(str(oldest), 0x80000000, 1, None, 3, 0x80, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        try:
            gw._log({"seq": 4})
            self.assertEqual(self.history(), before)
        finally:
            self.assertTrue(kernel.CloseHandle(wintypes.HANDLE(handle)))
        gw._log({"seq": 5})
        self.assertEqual(self.rows(self.path), [{"seq":5}])
        self.assertEqual(sorted(self.rows(p)[0]["seq"] for p in self.root.glob("audit.*.jsonl")), [1,2,3])

    def test_failed_log_does_not_repeat_network_and_recovers(self):
        self.path.mkdir()  # a real I/O failure that also works on POSIX and as administrator
        gw = Gateway({}, {"owner":["example.org"]}, self.path)
        with patch("urllib.request.urlopen") as fetch:
            response = fetch.return_value.__enter__.return_value
            response.status, response.read.return_value = 200, b"fixture"
            for _ in range(2):
                self.assertEqual(gw.request("owner","GET","https://example.org/a?private=hidden"), (200,b"fixture"))
            self.assertEqual(fetch.call_count, 2)
            self.path.rmdir()
            self.assertEqual(gw.request("owner","GET","https://example.org/b"), (200,b"fixture"))
            self.assertEqual(fetch.call_count, 3)
        self.assertEqual([(r["status"],r["path"]) for r in self.rows(self.path)], [(200,"/b")])
        reports = (self.root / "service.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(reports), 1)
        self.assertNotIn("hidden", reports[0])

    def test_setup_compatibility_and_disabled_rotation(self):
        Gateway({}, {}, None)._log({"seq":0})
        default = Gateway({}, {}, self.path)
        default._log({"seq":1})
        for limit in (0,-5):
            Gateway({}, {}, self.path, log_max_bytes=limit)._log({"seq":limit})
        self.assertEqual(self.rows(self.path), [{"seq":1}, {"seq":0}, {"seq":-5}])
        self.assertEqual(len(self.history()), 1)
        cfg = SimpleNamespace(secrets_dir=self.root/"missing", data_dir=self.root,
                              get={"gateway.allow":{}, "gateway.log_max_bytes":1}.get)
        gw = Gateway.messenger_setup(cfg)
        for i in range(3):
            gw._log({"seq":i})
        self.assertEqual(self.rows(self.root/"logs/gateway.jsonl"), [{"seq":2}])
        self.assertEqual(len(list((self.root/"logs").glob("gateway.*.jsonl"))), 2)

    def test_shared_path_concurrent_writers(self):
        # Two archives suffice for all records even with platform-dependent CRLF.
        writers = [Gateway({}, {}, self.path, log_max_bytes=600) for _ in range(4)]
        def append(i):
            writers[i%4]._log({"seq":i})
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(append, range(90)))
        records = [row["seq"] for p in self.root.glob("audit*.jsonl") for row in self.rows(p)]
        self.assertEqual(sorted(records), list(range(90)))


unittest.main()
''',
}

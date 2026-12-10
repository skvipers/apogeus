import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from apogeus.llm.coderunner import CodeRunResult
from apogeus.selfdev import patch_evidence as evidence


class PatchEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target = self.root / "main.txt"
        self.contract = {"path": "main.txt", "contains": "готово"}

    def test_normalization_and_cross_platform_rejections(self):
        self.assertEqual(evidence.normalize_patch({"path": r"src\main.py", "skill": ".claude/src/SKILL.md"}),
                         {"path": "src/main.py", "skill": ".claude/src/SKILL.md"})
        for value in (None, {}, {"path": ""}, {"path": "a", "other": 1}, {"path": "a", "contains": ""},
                      {"path": "a", "contains": 0}, {"path": "a", "skill": "skill.txt"}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                evidence.normalize_patch(value)
        for name in ("/etc/passwd", "../x", r"ab\..\x", r"\x", r"C:\x", "c:x", r"\\host\share",
                     "foo:bar", "a//b", "bad. ", "./foo", "a\x00b", "dir/LPT1.txt", "CON", "a?b", "a*"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                evidence.normalize_patch({"path": name})

    def test_created_and_existing_files_without_git(self):
        def write(prompt):
            self.assertIn('"path": "main.txt"', prompt)
            self.target.write_text("это готово", encoding="utf-8")
            return CodeRunResult("ответ")
        first = evidence.run_patch(self.root, self.contract, "задача", write)
        self.assertEqual((first["result_kind"], first["target_changed"], first["text"]), ("changed", True, "ответ"))
        replay = Mock(return_value=CodeRunResult("готово"))
        result = evidence.run_patch(self.root, self.contract, "задача", replay)
        self.assertEqual((result["result_kind"], result["failed"], result["target_changed"]),
                         ("already_satisfied", False, False))
        replay.assert_called_once()

    def test_contains_spans_streaming_block_and_preserves_whitespace(self):
        data = b"x" * (128 * 1024 - 1) + " готово\n".encode()
        def write(_):
            self.target.write_bytes(data)
            return CodeRunResult("")
        result = evidence.run_patch(self.root, {"path": "main.txt", "contains": " готово\n"}, "", write)
        self.assertEqual(result["result_kind"], "changed")

    def test_removal_empty_or_missing_literal_fails_and_records_change(self):
        for replacement, reason in ((None, "target_removed"), (b"", "target_empty"), (b"partial", "contains_missing")):
            with self.subTest(reason=reason):
                self.target.write_bytes(b"before")
                def edit(_):
                    if replacement is None:
                        self.target.unlink()
                    else:
                        self.target.write_bytes(replacement)
                    return CodeRunResult("I succeeded")
                run = Mock(side_effect=edit)
                result = evidence.run_patch(self.root, self.contract, "", run)
                self.assertEqual((result["result_kind"], result["target_changed"], result["reason"]),
                                 ("check_failed", True, reason))
                run.assert_called_once()

    def test_verified_separate_probe_and_cleanup(self):
        self.target.write_bytes(b"private target")
        skill = self.root / "docs" / "SKILL.md"
        skill.parent.mkdir()
        skill.write_bytes(b"private skill")
        calls = []

        def agent(prompt):
            calls.append(prompt)
            if len(calls) == 1:
                return CodeRunResult("claimed edit")
            p = json.loads(prompt.splitlines()[-1])
            (self.root / p["marker"]).write_bytes(p["marker_text"].encode())
            reply = {key: hashlib.sha256(p["salt"].encode() + b"\0" + (self.root / name).read_bytes()).hexdigest()
                     for key, name in p["files"].items()}
            return CodeRunResult(json.dumps(reply))

        result = evidence.run_patch(self.root, {**self.contract, "skill": "docs/SKILL.md"}, "owner request", agent)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("owner request", calls[1])
        for private in ("private target", "private skill"):
            self.assertNotIn(private, str(calls) + str(result))
        self.assertEqual(result["result_kind"], "no_result")
        self.assertEqual(result["text"], "claimed edit")
        self.assertEqual(result["access"], {"scope": "separate_diagnostic_run", "target_read": "verified",
                         "skill_read": "verified", "adjacent_write": "verified", "runner_status": "completed"})
        self.assertFalse(list(self.root.glob(".apogeus-write-probe-*")))
        self.assertEqual(self.target.read_bytes(), b"private target")

    def test_fabricated_read_and_denial_have_no_host_proof(self):
        self.target.write_text("unchanged", encoding="utf-8")
        run = Mock(side_effect=[CodeRunResult("done"), CodeRunResult('{"target_read":"0000","adjacent_write":"denied"}')])
        result = evidence.run_patch(self.root, self.contract, "", run)
        self.assertEqual(result["result_kind"], "no_result")
        self.assertEqual(result["access"]["target_read"], "unknown")
        self.assertEqual(result["access"]["adjacent_write"], "unknown")
        self.assertEqual(result["access"]["reported_denials"], ["adjacent_write"])

    def test_wrong_marker_is_cleaned_even_on_failed_diagnostic(self):
        def fail(prompt):
            params = json.loads(prompt.splitlines()[-1])
            (self.root / params["marker"]).write_text("wrong", encoding="ascii")
            raise TimeoutError("private diagnostic detail")
        run = Mock(side_effect=[CodeRunResult("first"), None])
        run.side_effect = lambda prompt: fail(prompt) if run.call_count == 2 else CodeRunResult("first")
        result = evidence.run_patch(self.root, self.contract, "", run)
        self.assertEqual(result["reason"], "diagnostic_timeout")
        self.assertEqual(result["access"]["adjacent_write"], "unknown")
        self.assertFalse(list(self.root.iterdir()))
        self.assertNotIn("private diagnostic detail", str(result))

    def test_diagnostic_cannot_turn_a_late_edit_into_success(self):
        def call(prompt):
            if "marker_text" in prompt:
                self.target.write_text("готово", encoding="utf-8")
            return CodeRunResult("{}")
        out = evidence.run_patch(self.root, self.contract, "", call)
        self.assertEqual((out["result_kind"], out["target_changed"], out["reason"]),
                         ("check_failed", True, "target_changed_during_diagnostic"))

    def test_infrastructure_and_permission_failures_are_distinct(self):
        for failure, kind, reason in ((TimeoutError(), "runner_error", "timeout"),
                                      (CodeRunResult("failure", is_error=True), "runner_error", "runner_reported_error"),
                                      (CodeRunResult("failure", is_error=True, denials=["tool"]),
                                       "access_error", "tool_permission_denied")):
            with self.subTest(reason=reason):
                run = Mock(side_effect=[failure])
                out = evidence.run_patch(self.root, self.contract, "", run)
                self.assertEqual((out["result_kind"], out["reason"]), (kind, reason))
                run.assert_called_once()
        run = Mock()
        with patch.object(evidence, "_snapshot", side_effect=PermissionError()):
            out = evidence.run_patch(self.root, self.contract, "", run)
        self.assertEqual((out["result_kind"], out["reason"]), ("access_error", "permission_denied"))
        run.assert_not_called()

    def test_missing_parent_and_skill_and_malformed_diagnostic(self):
        run = Mock(side_effect=[CodeRunResult("text"), CodeRunResult("plaintext")])
        result = evidence.run_patch(self.root, {"path": "missing/file", "skill": "missing/SKILL.md"}, "", run)
        self.assertEqual(result["result_kind"], "no_result")
        self.assertEqual([result["access"][k] for k in ("target_read", "skill_read", "adjacent_write")],
                         ["not_applicable"] * 3)
        self.assertFalse((self.root / "missing").exists())

    def test_nonregular_target_and_link(self):
        self.target.mkdir()
        run = Mock()
        self.assertEqual(evidence.run_patch(self.root, self.contract, "", run)["reason"], "unsafe_path")
        self.target.rmdir()
        try:
            self.target.symlink_to(self.root.parent / "elsewhere")
        except OSError:
            self.skipTest("creation of symlinks unavailable")
        self.assertEqual(evidence.run_patch(self.root, self.contract, "", run)["reason"], "unsafe_path")
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

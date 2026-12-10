import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from apogeus.selfdev import test_runner

IMAGE = "sha256:" + "f" * 64
TEST_COMMAND = ["python", "-m", "unittest", "discover", "-s", "tests"]


class RunnerTests(unittest.TestCase):
    def test_image_must_be_pinned_and_missing_backend_never_starts_host_tests(self):
        runner = test_runner.ProjectTestRunner(required=True, image="python:latest")
        with mock.patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(test_runner.RunnerUnavailable, "execution.test_image"):
                runner.run(TEST_COMMAND, Path.cwd(), 10)
        run.assert_not_called()

    def test_copies_plain_source_without_git_metadata_or_common_local_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, dest = Path(tmp) / "source", Path(tmp) / "dest"
            source.mkdir()
            dest.mkdir()
            (source / ".git").write_text("unused", encoding="utf-8")
            (source / ".env.local").write_text("fake local credential", encoding="utf-8")
            (source / ".aws").mkdir()
            (source / ".aws" / "credentials").write_text("fake local credential", encoding="utf-8")
            (source / "src").mkdir()
            (source / "src" / "code.py").write_text("x = 1", encoding="utf-8")
            (source / "src" / "key.pem").write_text("fake local key", encoding="utf-8")
            test_runner.copy_source(source, dest)
            self.assertEqual((dest / "src" / "code.py").read_text(encoding="utf-8"), "x = 1")
            self.assertFalse((dest / ".git").exists())
            self.assertFalse((dest / ".env.local").exists())
            self.assertFalse((dest / ".aws").exists())
            self.assertFalse((dest / "src" / "key.pem").exists())

    def test_container_restrictions_and_cleanup(self):
        runner = test_runner.ProjectTestRunner(required=True, image=IMAGE)
        with (tempfile.TemporaryDirectory() as tmp,
              mock.patch.object(test_runner, "docker_exe", return_value=Path("docker.exe")),
              mock.patch.object(test_runner, "docker_control", side_effect=["linux 0", "created", "exited 0", ""]) as control,
              mock.patch.object(test_runner, "container_output", return_value=(False, "test output")) as attach):
            source = Path(tmp)
            (source / "app.py").write_text("x = 1", encoding="utf-8")
            self.assertEqual(runner.run(TEST_COMMAND, source, 10), (0, "test output"))
            create = control.call_args_list[1].args[0]
            self.assertIn(test_runner.ENGINE, create)
            for flag, value in (("--network", "none"), ("--cap-drop", "ALL"), ("--pull", "never"),
                                ("--security-opt", "no-new-privileges"), ("--user", "65534:65534")):
                self.assertEqual(create[create.index(flag) + 1], value)
            self.assertIn("--read-only", create)
            mount = create[create.index("--mount") + 1]
            self.assertTrue(mount.endswith(",target=/source,readonly"))
            self.assertNotIn(str(source), mount)
            self.assertEqual(attach.call_args.args[0][-3:-1], ["start", "--attach"])
            name = attach.call_args.args[0][-1]
            self.assertEqual(control.call_args.args[0][-4:], ["rm", "--force", "--volumes", name])

    def test_timeout_removes_container_without_accepting_partial_results(self):
        runner = test_runner.ProjectTestRunner(required=True, image=IMAGE)
        with (tempfile.TemporaryDirectory() as tmp,
              mock.patch.object(test_runner, "docker_exe", return_value=Path("docker.exe")),
              mock.patch.object(test_runner, "docker_control", side_effect=["linux 0", "created", ""]) as control,
              mock.patch.object(test_runner, "container_output", return_value=(True, "partial"))):
            self.assertEqual(runner.run(TEST_COMMAND, Path(tmp), 1), (None, ""))
        self.assertEqual(control.call_args.args[0][-4:-1], ["rm", "--force", "--volumes"])

    def test_create_timeout_attempts_removal_and_never_starts_container(self):
        runner = test_runner.ProjectTestRunner(required=True, image=IMAGE)
        timeout = subprocess.TimeoutExpired("docker create", 15)
        with (tempfile.TemporaryDirectory() as tmp,
              mock.patch.object(test_runner, "docker_exe", return_value=Path("docker.exe")),
              mock.patch.object(test_runner, "docker_control", side_effect=["linux 0", timeout, ""]) as control,
              mock.patch.object(test_runner, "container_output") as attach):
            with self.assertRaisesRegex(test_runner.RunnerUnavailable, "TimeoutExpired"):
                runner.run(TEST_COMMAND, Path(tmp), 1)
        create = control.call_args_list[1].args[0]
        name = create[create.index("--name") + 1]
        self.assertEqual(control.call_args.args[0][-4:], ["rm", "--force", "--volumes", name])
        attach.assert_not_called()

"""First-deploy bootstrap and the launch selected by the supervisor after onboarding."""
import contextlib
import hashlib
import io
import json
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from apogeus.app import App
from apogeus.config import Config
from apogeus.llm.models import ModelRegistry
from tools.deploy import launch_plan
from tools.install import configure_direct_channel


class FirstDeployTest(unittest.TestCase):
    def test_direct_install_preserves_credentials_and_issues_per_device(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()) as output:
            home = Path(tmp)
            (home / "config").mkdir()
            (home / "secrets").mkdir()
            def credentials():
                return {p.name: p.read_text("ascii").strip()
                        for p in (home / "secrets").glob("owner-*.token")}

            configure_direct_channel(home, add_device=False)
            first = credentials()
            self.assertEqual(len(first), 1)
            channel = home / "config/owner-channel.json"
            self.assertEqual(json.loads(channel.read_text())["host"], "127.0.0.1")
            configure_direct_channel(home, add_device=False)
            self.assertEqual(credentials(), first)
            configure_direct_channel(home, add_device=True)
            self.assertEqual(len(credentials()), 2)
            for value in credentials().values():
                device = value.split(".")[0]
                digest = (home / f"config/owner-devices/{device}.sha256").read_text("ascii")
                self.assertEqual(digest, hashlib.sha256(value.encode("ascii")).hexdigest())
                self.assertNotIn(value, output.getvalue())
            channel.write_text('{"identity_origin":"https://example.test"}')
            with self.assertRaises(ValueError):
                configure_direct_channel(home, add_device=True)
            self.assertEqual(len(credentials()), 2)

    def test_first_deploy_without_cli_then_restart_with_dialog_role(self):
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            config = home / "config/apogeus.toml"
            config.parent.mkdir()
            shutil.copyfile(repo / "config/apogeus.example.toml", config)

            def plan():
                cfg = tomllib.loads(config.read_text(encoding="utf-8"))
                return launch_plan(repo, "candidate", home, cfg, cfg["provider"]["kind"])

            with patch("shutil.which", return_value=None):
                self.assertEqual(plan()["provider"], "echo")
            cfg = Config.load(home)
            registry = ModelRegistry.from_config(cfg, None)
            registry.upsert_connection(home, cfg, None, "my_codex",
                                       {"kind": "codex", "model": "chosen-model"})
            registry.set_roles(home, cfg, None, {"dialog": ["my_codex"]})
            # The supervisor passes the launch plan's legacy provider flag on restart.
            restarted = App(home, provider_kind=plan()["provider"])
            self.assertEqual(restarted.provider.name, "codex")
            self.assertEqual(restarted.provider.model, "chosen-model")

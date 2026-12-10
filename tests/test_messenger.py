"""Загрузка другого мессенджера через тот же сервисный цикл."""
import io
import tempfile
import tomllib
from contextlib import redirect_stdout
import unittest
from pathlib import Path
from unittest.mock import patch

from apogeus.app import App
from apogeus.assistant import Reply
from apogeus.channels.messenger import Messenger
from apogeus.llm.providers import EchoProvider
from apogeus.media.attachments import Attachment
from apogeus.modsystem import Command
from apogeus.modsystem.api import ModuleAPI
from apogeus.modsystem.manifest import Manifest
from apogeus.modsystem.registry import Registry
from tests.test_improve import quiet_home


class TextChannel(Messenger):
    def __init__(self):
        self.sent = []
        self.menu = []

    def set_commands(self, commands):
        self.menu = commands

    def poll(self):
        return ["Вопрос владельца"]

    def send(self, text, buttons=None):
        self.sent.append(text)


class MessengerTests(unittest.TestCase):
    def test_text_action_runs_original_callback_once_after_reopening(self):
        from apogeus.channels.messenger import TextActions

        with tempfile.TemporaryDirectory() as tmp:
            app = App(quiet_home(Path(tmp) / "home"), provider=EchoProvider())
            channel = TextChannel()
            path = Path(tmp) / "actions.json"
            channel.text_actions = TextActions(path)
            buttons = app.assistant._cmd_buttons([("/status", "Состояние")])
            text = channel.text_actions.render("Отчёт", buttons)
            command = "/action " + text.split("/action ")[1]
            channel.text_actions = TextActions(path)
            with patch.object(app.assistant, "handle_callback", wraps=app.assistant.handle_callback) as callback:
                app.on_owner(channel, command)
                app.on_owner(channel, command)
                callback.assert_called_once_with(buttons[0][0][1])
            self.assertIn("устарело", channel.sent[-1])

    def test_existing_module_allowlist_keeps_configured_owner_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config/apogeus.toml"
            config.parent.mkdir()
            config.write_text('[modules]\nenabled = ["subs"]\n[telegram]\nenabled = true\n',
                              encoding="utf-8")
            app = App(tmp, provider=EchoProvider())
            self.assertEqual(app.messenger_id, "telegram")
            self.assertIn("telegram", app.messengers)
            self.assertIn("subs", app.registry.manifests)
            self.assertNotIn("telegram", app.registry.manifests)
            self.assertNotIn("calendar", app.registry.manifests)

    def test_pair_only_changes_selected_telegram_section(self):
        from apogeus.__main__ import pair
        from apogeus.gateway import Gateway

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "config").mkdir()
            (home / "secrets").mkdir()
            (home / "secrets/telegram.env").write_text("TELEGRAM_TOKEN=fixture", encoding="utf-8")
            config = home / "config/apogeus.toml"
            config.write_text('[other]\nenabled = false\nowner_chat_id = 7\n[telegram] # owner\n'
                              'enabled = false # optional\n[loop]\ntick_s = 5\n', encoding="utf-8")
            updates = b'{"ok":true,"result":[{"message":{"chat":{"type":"private","id":42}}}]}'
            with patch.object(Gateway, "request", return_value=(200, updates)), patch("builtins.input", return_value="1"):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(pair(home), 0)
            saved = tomllib.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(saved["other"], {"enabled": False, "owner_chat_id": 7})
            self.assertEqual(saved["telegram"], {"enabled": True, "owner_chat_id": 42})
            self.assertEqual(saved["loop"], {"tick_s": 5})

    def test_direct_adapter_uses_common_loop_without_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(quiet_home(Path(tmp) / "home"))
            (home / "config").mkdir()
            (home / "config/apogeus.toml").write_text("[testchat]\nenabled = true\n", encoding="utf-8")
            channel = TextChannel()
            with patch.dict("apogeus.app.BUILTIN_MESSENGERS", testchat=lambda context: channel):
                app = App(home, provider=EchoProvider("Ответ"))
            self.assertNotIn("testchat", app.registry.manifests)
            with patch.object(app, "_health_thread"), patch.object(app, "tick"):
                app.run(max_loops=1)
            self.assertEqual(app.messenger_id, "testchat")
            self.assertIn("Ответ", channel.sent)
            self.assertIn("testchat_poll_ok_at", app._health)

    def test_release_adapter_is_opened_and_can_reply_without_telegram(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = Path(quiet_home(root / "home"))
            (home / "config").mkdir()
            (home / "config/apogeus.toml").write_text("[testchat]\nenabled = true\n", encoding="utf-8")
            module = root / "testchat"
            module.mkdir()
            manifest = module / "module.toml"
            manifest.write_text(
                'id="testchat"\nname="Test"\nstatus="active"\ntier="system"\n'
                'hypothesis="test"\ncreated=2026-12-03\n[permissions]\ncore=["messenger"]\n',
                encoding="utf-8",
            )
            (module / "module.py").write_text(
                "from tests.test_messenger import TextChannel\n"
                "def setup(api):\n    api.messenger(lambda context: TextChannel())\n", encoding="utf-8",
            )
            discover = Registry.discover_manifests

            def with_adapter(registry):
                manifests, errors = discover(registry)
                manifests["testchat"] = Manifest.load(manifest)
                return manifests, errors

            with patch.object(Registry, "discover_manifests", with_adapter):
                app = App(home, provider=EchoProvider("Ответ"))
            self.assertEqual(app.registry.errors, [])
            self.assertEqual(app.messenger_id, "testchat")
            factory = app.registry.messengers["testchat"]
            channel = factory(None)
            app.messengers["testchat"] = lambda context: channel
            app.registry.commands["локальная"] = Command("локальная", "описание", lambda _: "", "testchat")
            with patch.object(app, "_health_thread"), patch.object(app, "tick"):
                app.run(max_loops=1)
            self.assertIn(("локальная", "описание"), channel.menu)
            self.assertIn("Ответ", channel.sent)
            self.assertIn("messenger_poll_ok_at", app._health)
            self.assertNotIn("telegram_poll_ok_at", app._health)
            self.assertIsNone(app.contacts.sender)
            app.notifier.notify("Уведомление", urgent=True)
            self.assertIn("Уведомление", channel.sent)

            reply = Reply("Сводка с подписью", [Attachment("file.md", b"report")])
            reply.file_caption = True
            app.deliver(channel, reply)
            self.assertIn(reply.text, channel.sent[-1])
            app.deliver(channel, Reply("Текст карточки", [Attachment("card.png", b"png", "card")]))
            self.assertIn("Текст карточки", channel.sent)
            plugin_manifest = Manifest.load(manifest, origin="plugins")
            with self.assertRaises(PermissionError):
                ModuleAPI(plugin_manifest, app.registry).messenger(factory)
            app.cfg.data["telegram"] = {"enabled": True}
            with self.assertRaisesRegex(ValueError, "несколько каналов"):
                app.configured_messenger()


if __name__ == "__main__":
    unittest.main()

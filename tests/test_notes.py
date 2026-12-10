"""Тесты модуля «Заметки по тегам» и директивы @note без сети."""
import datetime as dt
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from tests.test_modules import load_module, quiet_home

D = dt.date


def nt(id, tags, text="т", trust="проверено", date="2026-11-01", **kw):
    return {"id": id, "tags": tags, "text": text, "trust": trust, "date": date, **kw}


class NotesTest(unittest.TestCase):
    def setUp(self):
        self.m = load_module("notes")
        self.today = D(2026, 11, 5)

    def test_parse_add(self):
        tags, text, trust = self.m.parse_add("#Windows, git windows | os.replace падает | из кода")
        self.assertEqual((tags, text, trust), (["windows", "git"], "os.replace падает", "из чтения кода"))
        self.assertEqual(self.m.parse_add("a | b")[2], "гипотеза")
        self.assertIsInstance(self.m.parse_add("только текст"), str)
        self.assertIsInstance(self.m.parse_add(" | текст"), str)
        self.assertIsInstance(self.m.parse_add("a | b | наверное"), str)
        long = self.m.parse_add("a | " + "я" * 900)
        self.assertEqual(len(long[1]), self.m.MAX_TEXT)
        self.assertEqual(len(self.m.parse_tags(",".join(f"t{i}" for i in range(20)))), self.m.MAX_TAGS)

    def test_control_chars_stripped(self):
        self.assertNotIn("\n", self.m.parse_add("a | x\n@remember profile: y\x00")[1])

    def test_find_order_stale_last_and_related(self):
        st = {"items": [nt(1, ["git", "windows"], date="2026-06-01"),   # Older than 90 days
                        nt(2, ["windows"]), nt(3, ["git", "windows", "deploy"]),
                        nt(4, ["x"]), nt(5, ["windows"], stale=True)]}
        found = self.m.find(st, ["windows", "git"], self.today)
        self.assertEqual([i["id"] for i in found], [3, 2, 1, 5])
        text = self.m.search_text(st, "windows git", self.today)
        self.assertIn("устарела", text.splitlines()[2])
        self.assertIn("Связано через теги: deploy", text)
        self.assertNotIn("№4", text)

    def test_not_found_lists_tags(self):
        text = self.m.search_text({"items": [nt(1, ["git"])], "next": 2}, "docker", self.today)
        self.assertIn("заметок нет", text)
        self.assertIn("git", text)

    def test_note_survives_cli_restart(self):
        with tempfile.TemporaryDirectory() as home:
            cli = [sys.executable, "-m", "apogeus", "--home", home, "--provider", "echo", "say"]
            options = {"cwd": Path(__file__).resolve().parents[1], "capture_output": True,
                       "encoding": "utf-8", "timeout": 30, "check": True}
            subprocess.run([*cli, "/noteadd Release note | birch-748 | release"], **options)
            result = subprocess.run([*cli, "/noteshow 1"], **options)
            self.assertIn("Release note", result.stdout)
            self.assertIn("birch-748", result.stdout)

    def test_commands_tool_and_context_in_app(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider())
            self.assertEqual(app.registry.errors, [])
            run = app.registry.run_command
            self.assertEqual(run("note", "windows, git | os.replace падает | проверено"), "Записал №1.")
            self.assertIn("Уже есть №1", run("note", "git windows | os.replace падает | проверено"))
            self.assertIn("Номер", run("noteold", "x"))
            self.assertIn("os.replace", run("notes", "windows"))
            self.assertIn("windows", run("notes", ""))
            self.assertIn("os.replace", app.registry.run_tool("note_find", "windows"))
            self.assertIn("windows", app.registry.context_for("у меня опять проблема с windows"))
            self.assertEqual(app.registry.context_for("привет"), "")
            self.assertIn("устаревшей №1", run("noteold", "1"))
            self.assertIn("устарела", run("notes", "git"))
            self.assertIn("Нужно подтверждение", run("unnote", "1"))
            [pid] = app.permissions.pending
            self.assertIn("Удалил №1", app.permissions.confirm(pid).text)
            self.assertIn("Заметок нет", run("notes", ""))


class NoteDirectiveTest(unittest.TestCase):
    def test_edit_read_result_preserves_tags_and_reports_failed_edits(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider())
            reg = app.registry
            reg.run_command("noteadd", "План | Первый пункт | проект, музыка")
            data = json.loads(reg.run_tool("note_read", "1"))
            self.assertEqual(data["tags"], ["проект", "музыка"])
            data["text"] += "\nВторой пункт"
            def edit(payload):
                return reg.directives["noteedit"].handler(["1 | " + json.dumps(payload)])
            [saved] = edit(data).rich_cards
            self.assertEqual((saved["text"], saved["tags"], saved["revision"]),
                             (data["text"], data["tags"], data["revision"] + 1))
            self.assertIn("уже изменилась", edit(data)[0])
            self.assertIn("теги", edit(dict(saved, tags=[123]))[0])
            self.assertEqual(reg.call_service("notes.get", 1)["revision"], saved["revision"])
            [partial] = edit({"text": "Продолжение", "revision": saved["revision"]}).rich_cards
            self.assertEqual((partial["title"], partial["tags"]), (saved["title"], saved["tags"]))

    def test_delete_uses_confirmed_revision_and_removes_links(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider())
            call = app.registry.call_service
            project = app.workspace.create_project("One")["id"]
            payload = {"title": "План", "text": "Первая версия", "tags": ""}
            first = call("notes.save", None, dict(payload, project_ids=[project]))
            other = call("notes.save", None, dict(payload, related_note_ids=[first["id"]]))
            def request(revision):
                result = call("notes.request_delete", first["id"], revision)
                return int(result["action_id"])
            pid = request(first["revision"])
            app.permissions.reject(pid)
            pid = request(first["revision"])
            edited = call("notes.save", first["id"], dict(payload, revision=first["revision"], text="Вторая версия"))
            self.assertEqual(app.permissions.confirm(pid).status, "failed")
            self.assertEqual(call("notes.get", first["id"]), edited)
            self.assertEqual(app.permissions.confirm(request(edited["revision"])).status, "reported")
            remaining = call("notes.list")
            self.assertEqual([n["id"] for n in remaining], [other["id"]])
            self.assertEqual(remaining[0]["related_note_ids"], [])
            self.assertEqual(remaining[0]["revision"], other["revision"] + 1)

    def test_disabled_legacy_module_keeps_owner_notes_and_blocks_model_writes(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(quiet_home(t))
            (home / "config").mkdir()
            (home / "config/apogeus.toml").write_text('[modules]\ndisabled=["notes"]', encoding="utf-8")
            directory = home / "data/modules/notes"
            directory.mkdir()
            (directory / "notes.json").write_text(json.dumps({"items": [nt(3, ["tag"])]}), encoding="utf-8")
            app = App(home, provider=EchoProvider("ok"))
            reg = app.registry
            self.assertEqual(reg.manifests["notes"].name, "Заметки")
            self.assertEqual(reg.call_service("notes.get", 3)["project_ids"], [])
            reg.directives["note"].handler(["tag | модель | гипотеза"])
            self.assertEqual(len(reg.call_service("notes.list")), 1)
            self.assertIn("Записал", reg.run_command("note", "tag | владелец | гипотеза"))

    def test_note_linked_to_projects_and_decision(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"))
            a, b = [app.workspace.create_project(name)["id"] for name in ("One", "Two")]
            decision = app.workspace.update_project_notes(a, add_decision="Выбрать вариант")["open_decisions"][0]["id"]
            run = app.registry.run_command
            run("projectnotes", f"{a} add Заголовок | Содержание | тег")
            run("projectnotes", f"{b} link 1")
            run("projectnotes", f"{a} link 1 {decision}")
            note = app.registry.call_service("notes.get", 1)
            self.assertEqual(set(note["project_ids"]), {a, b})
            self.assertEqual(note["decision_ids"], [decision])
            run("projectnotes", f"{a} unlink 1")
            note = app.registry.call_service("notes.get", 1)
            self.assertEqual((note["project_ids"], note["decision_ids"], note["text"]), ([b], [], "Содержание"))

    def test_create_and_show_rich_note(self):
        with tempfile.TemporaryDirectory() as t:
            response = 'Готово.\n@noteadd {"title":"План","text":"А\\nБ","tags":"проект"}'
            app = App(quiet_home(t), provider=EchoProvider(response), send=lambda x: None)
            reply = app.assistant.handle_full("создай заметку")
            [card] = reply.cards
            self.assertEqual((card["type"], card["title"], card["text"]), ("note", "План", "А\nБ"))
            edited = app.assistant.handle_full("/noteedit 1 | План | Новый текст | проект")
            self.assertEqual(edited.cards[0]["text"], "Новый текст")
            self.assertEqual(app.assistant.handle_full("/noteshow 1").cards, edited.cards)

    def test_directive_saved_hidden_and_limited(self):
        with tempfile.TemporaryDirectory() as t:
            reply = "Разобрался.\n" + "\n".join(f"@note баг, т{i} | вывод {i} | проверено" for i in range(4))
            app = App(quiet_home(t), provider=EchoProvider(reply), send=lambda x: None)
            r = app.assistant.handle_full("что там с багом")
            self.assertNotIn("@note", r.text)
            self.assertEqual(r.text.count("Записал №"), 2)
            self.assertIn("вывод 0", app.registry.run_tool("note_find", "баг"))
            self.assertNotIn("вывод 3", app.registry.run_tool("note_find", "баг"))

    def test_prompt_describes_directive(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("ok"))
            system, _ = app.assistant.build_prompt("привет")
            self.assertIn("@note", system)

    def test_missing_module_just_hides_line(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(quiet_home(t), provider=EchoProvider("Ок\n@note а | б | гипотеза"), send=lambda x: None)
            app.registry.commands.pop("note")
            self.assertEqual(app.assistant.handle_full("привет").text, "Ок")


if __name__ == "__main__":
    unittest.main()

import os
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from apogeus.selfdev.project_templates import SkillCatalog, publish_new_directory, staged_identity
from apogeus.modsystem.manifest import Manifest
from apogeus.selfdev.workspace import WorkspaceError


class ProjectTemplateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.app = App(self.home, provider=EchoProvider())
        self.ws = self.app.workspace
        self.agent = self.app.agents
        self.skill = self.home / "skills" / "apogeus-visual"
        (self.skill / "refs").mkdir(parents=True)
        (self.skill / "assets").mkdir()
        (self.skill / "SKILL.md").write_text("---\ndescription: Локальная карточка\n---\nСм. refs/a.md", encoding="utf-8")
        (self.skill / "refs" / "a.md").write_text("first")
        (self.skill / "assets" / "card.png").write_bytes(b"\x00\xff")

    def cmd(self, line):
        return self.app.assistant.handle_full(line).text

    def external_package(self):
        source = self.root / "other-checkout" / "library" / "review"
        (source / "refs").mkdir(parents=True)
        (source / "assets").mkdir()
        (source / "SKILL.md").write_text("---\ndescription: Review checklist\n---\nRead refs/list.md.")
        (source / "refs/list.md").write_text("v1")
        (source / "assets/art.png").write_bytes(b"\x00\xff")
        return source

    def references(self, **entries):
        path = self.home / "skills/catalog.toml"
        path.write_text("[references]\n" + "".join(f"{key} = {json.dumps(value)}\n" for key, value in entries.items()),
                        encoding="utf-8")
        return path

    def test_external_package_is_live_but_project_and_agent_receive_snapshots(self):
        source = self.external_package()
        with (source / "SKILL.md").open("a", encoding="utf-8") as file:
            file.write("\nPRIVATE_BODY\n## Уроки\n- PRIVATE_LESSON\n")
        relative = os.path.relpath(source / "SKILL.md", self.home / "skills")
        self.references(**{"project-review": relative})
        templates = self.home / "templates"
        templates.mkdir()
        (templates / "review.toml").write_text('description="Review"\ninstructions="Test"\nskills=["project-review"]')
        dest = self.root / "demo"
        self.ws.create_project("Demo", template="review", path=str(dest))
        copied = Path(".claude/skills/project-review")
        guide = (dest / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("skills/catalog.toml#project-review", guide)
        self.assertNotIn(str(source), guide)
        prompt = "\n".join(self.app.assistant.build_prompt("Review checklist"))
        for hidden in (str(source), "PRIVATE_BODY", "PRIVATE_LESSON"):
            self.assertNotIn(hidden, prompt)
        self.assertIn("project-review (по ссылке)", self.cmd("/skills"))
        (source / "refs/list.md").write_text("v2")
        work = self.agent.prepare_workdir(dict(self.agent.get("researcher"), skills=["project-review"]))
        self.assertEqual((work / copied / "refs/list.md").read_text(), "v2")
        self.assertEqual((work / copied / "assets/art.png").read_bytes(), b"\x00\xff")
        self.assertIn("PRIVATE_LESSON", (work / copied / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual((dest / copied / "refs/list.md").read_text(), "v1")
        later = self.root / "later-project"
        self.ws.create_project("Later", template="review", path=str(later))
        self.assertEqual((later / copied / "refs/list.md").read_text(), "v2")
        (source / "SKILL.md").unlink()
        self.assertNotIn("project-review", self.cmd("/skills"))
        self.assertEqual((work / copied / "refs/list.md").read_text(), "v2")
        with self.assertRaisesRegex(WorkspaceError, "project-review"):
            self.ws.create_project("Missing", template="review", path=str(self.root / "missing"))
        self.assertFalse((self.root / "missing").exists())

    def test_local_reference_priority_and_copy_on_learn(self):
        source = self.external_package()
        self.references(**{"apogeus-module": str(source), "apogeus-visual": str(source)})
        self.assertEqual(self.agent.skill_catalog.resolve("apogeus-module").origin, "reference")
        self.assertEqual(self.agent.skill_catalog.resolve("apogeus-visual").origin, "home")
        self.agent.learn("apogeus-module", "Use examples")
        own = self.agent.skill_catalog.resolve("apogeus-module")
        self.assertEqual(own.origin, "home")
        self.assertIn("Use examples", own.path.read_text(encoding="utf-8"))
        self.assertTrue((own.path.parent / "refs/list.md").is_file())
        self.assertNotIn("Use examples", (source / "SKILL.md").read_text())

    def test_selecting_referenced_output_standard_keeps_only_its_rules_in_prompt(self):
        source = self.external_package()
        (source / "SKILL.md").write_text("---\ndescription: Check output\n---\nOUTPUT_RULE\n## Уроки\n- LOCAL_ONLY\n",
                                        encoding="utf-8")
        self.references(**{"apogeus-output": str(source)})
        rules = self.app.assistant.standards_prompt()
        self.assertIn("OUTPUT_RULE", rules)
        self.assertNotIn("LOCAL_ONLY", rules)

    def test_reload_reference_file_and_reject_instance_secrets(self):
        source = self.external_package()
        self.references(**{"external-review": str(source)})
        self.assertIsNotNone(self.agent.skill_catalog.resolve("external-review"))
        forbidden = self.home / "secrets"
        forbidden.mkdir(exist_ok=True)
        (forbidden / "SKILL.md").write_text("forbidden")
        self.references(**{"external-review": str(forbidden / "SKILL.md")})
        self.assertIsNone(self.agent.skill_catalog.resolve("external-review"))
        self.references(**{"external-review": str(source / "SKILL.md")})
        self.assertEqual(self.agent.skill_catalog.resolve("external-review").description, "Review checklist")

    def test_invalid_reference_isolated_from_prompt_and_no_silent_fallback(self):
        import tomllib
        source = self.external_package()
        (source / "SKILL.md").write_bytes(b"\xff\xfe")
        index = self.references(**{"apogeus-output": str(source), "missing-skill": "unknown",
                                   "bad-type": 123, "url-skill": "https://example.org/package"})
        with patch("tomllib.load", wraps=tomllib.load) as loads:
            ids = {ref.id for ref in self.agent.skill_catalog.list()}
            self.assertEqual(loads.call_count, 1)
        self.assertEqual(ids, {"apogeus-module", "apogeus-visual"})
        self.app.assistant.build_prompt("test")
        index.write_text("[references", encoding="utf-8")
        with patch("tomllib.load", wraps=tomllib.load) as loads:
            self.app.assistant.build_prompt("other")
            self.assertEqual(loads.call_count, 1)
        self.assertEqual(self.agent.skill_catalog.resolve("apogeus-output").origin, "release")

    def test_owner_command_materializes_selected_packages_and_snapshots_next_version(self):
        self.assertIn("module", self.cmd("/pm templates"))
        dest = self.root / "project with spaces"
        reply = self.cmd(f'/pm new "Demo project" "{dest}" --template visual --goal brief')
        self.assertIn("Создан проект Demo project", reply)
        project, = self.ws.list_projects()
        self.assertEqual(project["goal"], "brief")
        self.assertEqual(project["template"], "visual")
        self.assertEqual(project["skills"], ["apogeus-visual", "apogeus-output"])
        self.assertEqual(Path(project["bindings"]["main"]["path"]), dest)
        copy = Path(".claude/skills/apogeus-visual")
        self.assertEqual((dest / copy / "refs/a.md").read_text(), "first")
        self.assertEqual((dest / copy / "assets/card.png").read_bytes(), b"\x00\xff")
        self.assertTrue((dest / "reviews/checklist.md").is_file())
        self.assertIn("[AGENTS.md](AGENTS.md)", (dest / "CLAUDE.md").read_text(encoding="utf-8"))
        self.assertIn("[AGENTS.md](AGENTS.md)", (dest / "GEMINI.md").read_text(encoding="utf-8"))
        self.assertNotIn("apogeus-module", (dest / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertIn("дом экземпляра", (dest / "AGENTS.md").read_text(encoding="utf-8"))
        (self.skill / "refs/a.md").write_text("second")
        second = self.ws.create_project("New project", template="visual")
        latest = Path(second["bindings"]["main"]["path"])
        self.assertEqual((latest / copy / "refs/a.md").read_text(), "second")
        self.assertEqual((dest / copy / "refs/a.md").read_text(), "first")

    def test_module_template_is_loadable(self):
        project = self.ws.create_project("Example", template="module")
        folder = Path(project["bindings"]["main"]["path"])
        self.assertEqual(Manifest.load(folder / "example/module.toml").id, "example")
        self.assertTrue((folder / "example/module.py").is_file())

    def test_custom_template_and_unknown_id(self):
        templates = self.home / "templates"
        templates.mkdir()
        (templates / "review.toml").write_text(
            'description="Review"\ninstructions="Test it."\nskills=["apogeus-output"]\n')
        (templates / "review/checks").mkdir(parents=True)
        (templates / "review/checks/test.md").write_text("expected")
        (templates / "review/AGENTS.md").write_text("Custom project instructions.")
        (templates / "review/CLAUDE.md").write_text("Custom client instructions.")
        self.assertIn("review", self.cmd("/pm templates"))
        dest = self.root / "demo"
        self.ws.create_project("Demo", template="review", path=str(dest))
        self.assertIn("Test it.", (dest / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertIn("Custom project instructions.", (dest / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertEqual("Custom client instructions.", (dest / "CLAUDE.md").read_text())
        self.assertEqual("expected", (dest / "checks/test.md").read_text())
        for missing in ("unknown", "../review", "review"):
            (templates / "review.toml").write_text(
                'description="Review"\ninstructions="Test it."\nskills=["absent"]\n')
            with self.assertRaises(WorkspaceError):
                self.ws.create_project("Missing", template=missing, path=str(self.root / "absent"))
        self.assertFalse((self.root / "absent").exists())
        self.assertEqual(len(self.ws.list_projects()), 1)

    def test_refusal_and_failed_save(self):
        dest = self.root / "existing"
        dest.mkdir()
        with self.assertRaisesRegex(WorkspaceError, "уже существует"):
            self.ws.create_project("Demo", template="visual", path=str(dest))
        self.assertEqual(list(dest.iterdir()), [])
        self.ws.upsert_machine("laptop", status="online")
        remote = self.root / "remote"
        with self.assertRaisesRegex(WorkspaceError, "main"):
            self.ws.create_project("Demo", template="visual", path=str(remote), machine_id="laptop")
        with patch.object(self.ws.store, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(WorkspaceError, "disk full"):
                self.ws.create_project("Demo", template="visual", path=str(remote))
        self.assertFalse(remote.exists())
        self.assertEqual(self.ws.list_projects(), [])
        legacy = self.ws.create_project("Existing", path=str(remote), machine_id="laptop")
        self.assertNotIn("template", legacy)
        self.assertFalse(remote.exists())

    def test_publish_race_leaves_other_creators_files_and_reverts_metadata(self):
        dest = self.root / "racing"

        def race(stage, path):
            path.mkdir()
            (path / "other.md").write_text("their content")
            return publish_new_directory(stage, path)

        with patch("apogeus.selfdev.workspace.publish_new_directory", side_effect=race):
            with self.assertRaises(WorkspaceError):
                self.ws.create_project("Demo", template="visual", path=str(dest))
        self.assertEqual((dest / "other.md").read_text(), "their content")
        self.assertEqual(self.ws.list_projects(), [])

    def test_publish_refuses_racing_empty_directory(self):
        source, dest = self.root / "source", self.root / "created-by-other"
        source.mkdir()
        dest.mkdir()
        with self.assertRaises(OSError):
            publish_new_directory(source, dest)
        self.assertTrue(source.is_dir())
        self.assertEqual(list(dest.iterdir()), [])

    def test_restart_recovers_only_the_prepared_directory(self):
        state = self.ws.store.load()
        for scenario in ("staged", "published", "occupied"):
            stage = self.root / (".apogeus-" + scenario) / "project"
            stage.mkdir(parents=True)
            (stage / "AGENTS.md").write_text(scenario)
            dest = self.root / scenario
            state["projects"][scenario] = {"id": scenario, "name": scenario, "template": "module",
                                           "bindings": {"main": {"path": str(dest)}},
                                           "template_stage": staged_identity(stage)}
            if scenario == "published":
                publish_new_directory(stage, dest)
            elif scenario == "occupied":
                dest.mkdir()
                (dest / "other.md").write_text("keep")
        self.ws.store.save(state)
        self.ws._recover_interrupted()
        self.assertEqual({p["id"] for p in self.ws.list_projects()}, {"staged", "published"})
        self.assertTrue(all("template_stage" not in p for p in self.ws.list_projects()))
        self.assertEqual((self.root / "staged/AGENTS.md").read_text(), "staged")
        self.assertEqual((self.root / "published/AGENTS.md").read_text(), "published")
        self.assertEqual((self.root / "occupied/other.md").read_text(), "keep")

    def test_refuse_link_in_skill(self):
        link = self.skill / "refs/link"
        try:
            os.symlink(self.home, link, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink unavailable: {exc}")
        dest = self.root / "demo"
        with self.assertRaisesRegex(WorkspaceError, "Ссылка"):
            self.ws.create_project("Demo", template="visual", path=str(dest))
        self.assertFalse(dest.exists())

    def test_refuse_recursive_destination(self):
        dest = self.skill / "new-project"
        with self.assertRaisesRegex(WorkspaceError, "внутри"):
            self.ws.create_project("Nested", template="visual", path=str(dest))
        self.assertFalse(dest.exists())

    def test_one_run_selects_skills_without_touching_agent(self):
        import threading
        complete = threading.Event()
        delivered = {}

        def capture(agent, task):
            delivered.update(task=task, skills=agent["skills"], work=self.agent.prepare_workdir(agent))
            return "OK", [], 0.0

        self.agent.run_fn = capture
        self.agent.deliver = lambda *_: complete.set()
        initial = self.agent.get("researcher")["skills"]
        response = self.cmd("/agent researcher --skills apogeus-visual test task")
        self.assertIn("Поручил", response)
        self.assertTrue(complete.wait(5))
        self.assertEqual(delivered["skills"], ["apogeus-visual"])
        self.assertEqual(delivered["task"], "test task")
        work = delivered["work"]
        self.assertTrue((work / ".claude/skills/apogeus-visual/assets/card.png").exists())
        self.assertEqual(self.agent.get("researcher")["skills"], initial)
        self.assertIn("Локальная карточка", (work / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertNotIn("apogeus-module", (work / "AGENTS.md").read_text(encoding="utf-8"))

    def test_lead_can_discover_and_delegate_skill_without_sending_its_body(self):
        desc = self.app.registry.run_tool("skill_search", "карточка")
        self.assertIn("apogeus-visual", desc)
        self.assertNotIn("refs/a.md", desc)
        self.assertEqual(self.cmd("/skills карточка"), desc)
        with patch.object(self.agent, "start", return_value="OK") as assign:
            self.app.assistant._finish("@agent researcher: --skills apogeus-visual Проверь карточку")
        self.assertEqual(assign.call_args.args, ("researcher", "--skills apogeus-visual Проверь карточку"))

    def test_release_override_preserves_reference_files(self):
        release = self.root / "release"
        builtin = release / ".claude/skills/review"
        (builtin / "refs").mkdir(parents=True)
        (builtin / "refs/check.md").write_text("check")
        (builtin / "SKILL.md").write_text("---\ndescription: Builtin\n---\nRead refs/check.md")
        self.agent.skill_catalog = SkillCatalog(self.home, release)
        self.agent.write_skill("review", "Custom", "Use refs/check.md")
        self.assertEqual((self.home / "skills/review/refs/check.md").read_text(), "check")

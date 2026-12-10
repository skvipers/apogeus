"""Агенты и скиллы — без запуска Claude Code (run_fn подменяется)."""
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from apogeus.selfdev import agents
from apogeus.selfdev.agents import AgentError, collect_out, parse_front
from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from test_improve import quiet_home


def directory_link(link, target):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


class AgentOutputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = self.root / "agent" / "run"
        self.out = self.run / "out"
        self.out.mkdir(parents=True)

    def test_allowed_files_order_and_limits(self):
        (self.out / "00.md").mkdir()
        (self.out / "00.md" / "nested.txt").write_bytes(b"x")
        for name, data in [("01.txt", b"12345"), ("02.exe", b"x"), ("03.MD", b""),
                           ("04.txt", b"1234"), ("05.txt", b"x")]:
            (self.out / name).write_bytes(data)
        with mock.patch.object(agents, "OUT_MAX_BYTES", 4), mock.patch.object(agents, "OUT_MAX_FILES", 2):
            self.assertEqual(collect_out(self.out), [("03.MD", b""), ("04.txt", b"1234")])

    def test_hardlinked_file(self):
        sample = self.root / "sample"
        sample.write_bytes(b"sample")
        (self.out / "alias.txt").hardlink_to(sample)
        (self.out / "report.txt").write_bytes(b"report")
        self.assertEqual(collect_out(self.out), [("report.txt", b"report")])

    def test_symbolic_file_links(self):
        sample = self.root / "sample"
        sample.write_bytes(b"sample")
        try:
            (self.out / "alias.txt").symlink_to(sample)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("File symlinks require Windows Developer Mode or the symlink privilege")
            raise
        (self.out / "dangling.md").symlink_to(self.root / "missing")
        self.assertEqual(collect_out(self.out), [])

    def test_directory_links_at_each_level(self):
        (self.out / "report.txt").write_bytes(b"report")
        for original in (self.out, self.run, self.run.parent):
            with self.subTest(level=original.name):
                real = original.with_name(original.name + "-real")
                original.rename(real)
                directory_link(original, real)
                try:
                    self.assertEqual(collect_out(self.out, root=self.root), [])
                finally:
                    if os.name == "nt":
                        original.rmdir()  # Remove only the junction.
                    else:
                        original.unlink()
                    real.rename(original)

    def test_collection_keeps_the_directory_open_between_listing_and_reading(self):
        (self.out / "report.txt").write_bytes(b"first")
        replacement = self.run / "replacement"
        replacement.mkdir()
        (replacement / "report.txt").write_bytes(b"second")
        original_open = agents._open_output
        attempted = []

        def open_entry(path, parent_fd, *, directory):
            if not directory:
                attempted.append(path.name)
                try:
                    self.out.rename(self.run / "previous")
                except PermissionError:
                    if os.name != "nt":
                        raise
                else:
                    replacement.rename(self.out)
            return original_open(path, parent_fd, directory=directory)

        with mock.patch.object(agents, "_open_output", side_effect=open_entry):
            self.assertEqual(collect_out(self.out), [("report.txt", b"first")])
        self.assertEqual(attempted, ["report.txt"])


class AgentsBase(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(quiet_home(self._t.name))
        self.notes = []
        self.app = App(self.home, provider=EchoProvider("ok"), send=self.notes.append)
        self.app.assistant.render = False
        self.ag = self.app.agents
        self.calls = []

        def fake(a, task):
            self.calls.append((a["name"], task, a))
            return "ИТОГ-текст", [("card.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'),
                                  ("notes.md", b"# x")], 0.1
        self.ag.run_fn = fake

    def tearDown(self):
        self._t.cleanup()
        shutil.rmtree(str(self.home) + "-work", ignore_errors=True)

    def cmd(self, text):
        return self.app.assistant.handle_full(text).text

    def wait(self):
        for _ in range(100):
            if self.ag.busy is None:
                return
            time.sleep(0.02)


class AgentTests(AgentsBase):
    def test_seed_and_list(self):
        out = self.cmd("/agents")
        self.assertIn("designer", out)
        self.assertIn("researcher", out)
        self.assertIn("apogeus-visual", out)
        a = self.ag.get("researcher")
        self.assertEqual(a["tools"], ["web"])

    def test_new_set_and_validation(self):
        self.assertIn("создан", self.cmd("/agent new critic: Строгий критик интерфейсов. Ищет слабые места."))
        self.assertEqual(self.ag.get("critic")["description"], "Строгий критик интерфейсов")
        self.assertIn("Нет скиллов", self.cmd("/agent set critic skills nope"))
        self.assertIn("Инструменты", self.cmd("/agent set critic tools shell"))
        self.assertIn("skills = apogeus-visual", self.cmd("/agent set critic skills apogeus-visual"))
        self.assertEqual(self.ag.get("critic")["skills"], ["apogeus-visual"])
        self.assertIn("Строгий критик", self.ag.get("critic")["role"])
        self.assertIn("латиница", self.cmd("/agent new Плохое имя: x"))
        self.assertIn("удалён", self.cmd("/agent del critic"))
        self.assertNotIn("critic", self.ag.names())

    def test_run_delivers_result_with_files(self):
        out = self.cmd("/agent designer нарисуй схему")
        self.assertIn("Поручил designer", out)
        self.wait()
        self.assertEqual(self.calls[0][:2], ("designer", "нарисуй схему"))
        reply = self.app.outbox.get_nowait()
        self.assertIn("ИТОГ-текст", reply.text)
        self.assertEqual(sorted(f.name for f in reply.files), ["card.svg", "notes.md"])
        runs = json.loads((self.home / "data" / "state" / "agent_runs.json").read_text(encoding="utf-8"))
        self.assertTrue(runs[0]["ok"])

    def test_busy_and_daily_limit(self):
        self.ag.busy = "designer"
        self.assertIn("по одному", self.cmd("/agent researcher найди"))
        self.ag.busy = None
        self.app.cfg.data["agents"] = {"per_day": 0}
        self.assertIn("agents.per_day", self.cmd("/agent researcher найди"))

    def test_tools_and_isolation(self):
        allowed, settings, preview = self.ag.tools_for(self.ag.get("designer"))
        deny = settings["permissions"]["deny"]
        self.assertIn("WebSearch", deny)
        self.assertTrue(any(str(self.home.resolve().as_posix()) in d for d in deny))
        self.assertTrue(any("preview.py" in t for t in allowed))
        self.assertIn("preview.py", preview)
        allowed, settings, _ = self.ag.tools_for(self.ag.get("researcher"))
        self.assertIn("WebFetch", allowed)
        self.assertNotIn("WebFetch", settings["permissions"]["deny"])
        wd = self.ag.prepare_workdir(self.ag.get("designer"))
        self.assertTrue((wd / ".claude" / "skills" / "apogeus-visual" / "SKILL.md").exists())
        self.assertFalse(wd.resolve().is_relative_to(self.home.resolve()))  # Workdir is outside home with secrets


class SkillTests(AgentsBase):
    def test_learn_copies_builtin_and_prepends(self):
        self.assertIn("встроенный", self.cmd("/skills"))
        self.cmd("/learn apogeus-visual: подписи дней крупнее")
        self.cmd("/learn apogeus-visual: без серых рамок")
        own = self.home / "skills" / "apogeus-visual" / "SKILL.md"
        text = own.read_text(encoding="utf-8")
        self.assertLess(text.index("без серых рамок"), text.index("подписи дней крупнее"))
        self.assertIn("(твой)", self.cmd("/skills"))
        self.assertEqual(self.ag.skill_path("apogeus-visual"), own)

    def test_new_skill_and_errors(self):
        self.assertIn("создан", self.cmd("/skill new game-tone: тон текстов для игр\nКоротко, без канцелярита."))
        meta, body = parse_front((self.home / "skills" / "game-tone" / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual(meta["name"], "game-tone")
        self.assertIn("Коротко", body)
        self.assertIn("уже есть", self.cmd("/skill new game-tone: x"))
        self.assertIn("нет скилла", self.cmd("/learn nope: x"))
        with self.assertRaises(AgentError):
            self.ag.learn("game-tone", "x" * 500)


class DirectiveTests(AgentsBase):
    def test_assistant_delegates_and_learns(self):
        self.app.provider.reply = ("Поручил дизайнеру.\n@agent designer: карточка дня, 1080, тёмная\n"
                                   "@learn apogeus-visual: владелец смотрит с телефона")
        out = self.cmd("сделай красиво")
        self.assertNotIn("@agent", out)
        self.assertNotIn("@learn", out)
        self.assertIn("Поручил designer", out)
        self.assertIn("Запомнил в скилл apogeus-visual", out)
        self.wait()
        self.assertEqual(self.calls[0][1], "карточка дня, 1080, тёмная")
        system = self.app.provider.calls[-1][0]
        self.assertIn("@agent <имя>", system)
        self.assertIn("researcher", system)

    def test_multiline_task_block_arrives_whole(self):
        self.app.provider.reply = ("Поручил.\n@agent designer: карточка дня\n- пункт 1\n- пункт 2, конец-задачи\n@end\n"
                                   "@learn apogeus-visual: крупнее")
        out = self.cmd("сделай")
        self.assertNotIn("@end", out)
        self.assertIn("Запомнил в скилл", out)
        self.wait()
        self.assertEqual(self.calls[0][1], "карточка дня\n- пункт 1\n- пункт 2, конец-задачи")
        self.assertIn("конец-задачи", out)  # Owner sees the end of the task

    def test_one_line_without_end_unchanged_and_foreign_end_not_swallowed(self):
        self.app.provider.reply = "ок\n@agent designer: коротко\nтекст после"
        self.cmd("сделай")
        self.wait()
        self.assertEqual(self.calls[0][1], "коротко")
        self.calls.clear()
        self.app.provider.reply = ("@agent designer: коротко\n@skill test-x | описание\nтело\n@end")
        self.cmd("сделай")
        self.wait()
        self.assertEqual(self.calls[0][1], "коротко")

    def test_receipt_shows_size_and_tail(self):
        out = self.cmd("/agent designer " + "слово " * 40 + "ФИНАЛ")
        self.wait()
        self.assertIn("задача 245 симв.", out)
        self.assertIn("ФИНАЛ»", out)
        self.assertNotIn("⚠", out)

    def test_owner_command_keeps_newlines(self):
        out = self.cmd("/agent designer\nстрока один\nстрока два")
        self.wait()
        self.assertIn("Поручил designer", out)
        self.assertEqual(self.calls[0][1], "строка один\nстрока два")

    def test_too_long_task_truncated_with_warning(self):
        from apogeus.selfdev.agents import AGENT_TASK_MAX
        out = self.cmd("/agent designer " + "я" * (AGENT_TASK_MAX + 500))
        self.wait()
        self.assertEqual(len(self.calls[0][1]), AGENT_TASK_MAX)
        self.assertIn(f"передано {AGENT_TASK_MAX} из {AGENT_TASK_MAX + 500}", out)
        self.assertIn("⚠", out)

    def test_unknown_agent_is_a_note_not_a_crash(self):
        self.app.provider.reply = "ок\n@agent ghost: что-то"
        self.assertIn("агенту не поручено", self.cmd("сделай"))


class SkillFromDialogTests(AgentsBase):
    REPLY = ("Сделаю скилл оценки мира.\n@skill test-world-skill | Оценка мира по 5 вопросам; слои «установлено / "
             "спорно / позиция».\n# Оценка мира\n\nПять вопросов: реальность, устройство, этика, эстетика, "
             "справедливость.\n@end")

    def path(self, name="test-world-skill"):
        return self.home / "skills" / name / "SKILL.md"

    def test_directive_gives_button_and_writes_nothing(self):
        self.app.provider.reply = self.REPLY
        r = self.app.assistant.handle_full("заведи скилл про оценку мира")
        self.assertNotIn("@skill", r.text)
        self.assertNotIn("@end", r.text)
        self.assertIn("test-world-skill", r.text)
        self.assertEqual(r.buttons[0][0][0], "Создать")
        self.assertFalse(self.path().exists())

    def test_tap_creates_once_with_one_line_answer(self):
        self.app.provider.reply = self.REPLY
        r = self.app.assistant.handle_full("заведи скилл")
        data = r.buttons[0][0][1]
        reply, _ = self.app.assistant.handle_callback(data)
        self.assertEqual(reply.text, "Скилл создан.")
        text = self.path().read_text(encoding="utf-8")
        meta, body = parse_front(text)
        self.assertEqual(meta["name"], "test-world-skill")
        self.assertIn("Пять вопросов", body)
        self.assertIn("## Уроки", body)
        self.assertIn("test-world-skill", [n for n, _w, _d in self.ag.skills()])
        reply, _ = self.app.assistant.handle_callback(data)
        self.assertIn("устарела", reply.text)

    def test_cancel_writes_nothing(self):
        self.app.provider.reply = self.REPLY
        r = self.app.assistant.handle_full("заведи скилл")
        reply, _ = self.app.assistant.handle_callback(r.buttons[0][1][1])
        self.assertIn("не создаю", reply.text)
        self.assertFalse(self.path().exists())

    def test_update_keeps_lessons_and_backs_up(self):
        self.ag.new_skill("test-world-skill", "старое", "# Старое")
        self.ag.learn("test-world-skill", "всегда давай источник")
        self.app.provider.reply = self.REPLY
        r = self.app.assistant.handle_full("перепиши скилл")
        self.assertEqual(r.buttons[0][0][0], "Обновить")
        reply, _ = self.app.assistant.handle_callback(r.buttons[0][0][1])
        self.assertEqual(reply.text, "Скилл обновлён.")
        text = self.path().read_text(encoding="utf-8")
        self.assertIn("Пять вопросов", text)
        self.assertNotIn("# Старое", text)
        self.assertIn("всегда давай источник", text)
        self.assertEqual(len(list((self.home / "skills" / ".trash").glob("test-world-skill-*.md"))), 1)

    def test_bad_draft_gives_no_button(self):
        for bad in ("@skill Bad_Name | x\nтекст\n@end", "@skill good-one | x\n---\nname: y\n---\nz\n@end",
                    "@skill good-one | x\n\n@end"):
            self.app.provider.reply = "ок\n" + bad
            r = self.app.assistant.handle_full("скилл")
            self.assertFalse(r.buttons, bad)
        self.assertFalse((self.home / "skills" / "good-one").exists())

    def test_system_prompt_explains_directive(self):
        self.app.provider.reply = "ок"
        self.app.assistant.handle_full("привет")
        self.assertIn("@skill <имя-латиницей>", self.app.provider.calls[-1][0])


class AgentFromDialogTests(AgentsBase):
    REPLY = ("Заведу критика.\n@newagent ux-critic | Критик интерфейсов: ищет слабые места карточек | "
             "apogeus-visual, apogeus-output | web\nТы — критик интерфейсов. Смотришь картинку, называешь 3 "
             "слабых места и правку к каждому.\n@end")

    def path(self, name="ux-critic"):
        return self.home / "agents" / f"{name}.md"

    def test_directive_gives_card_and_writes_nothing(self):
        self.app.provider.reply = self.REPLY
        r = self.app.assistant.handle_full("заведи критика")
        for bad in ("@newagent", "@end", "SKILL.md", ".md", "критик интерфейсов. Смотришь"):
            self.assertNotIn(bad, r.text)
        self.assertIn("ux-critic", r.text)
        self.assertIn("Права: интернет", r.text)
        self.assertEqual([b[0] for b in r.buttons[0]], ["Создать", "Отмена"])
        self.assertFalse(self.path().exists())

    def test_tap_creates_once_and_agent_works(self):
        self.app.provider.reply = self.REPLY
        r = self.app.assistant.handle_full("заведи критика")
        data = r.buttons[0][0][1]
        reply, _ = self.app.assistant.handle_callback(data)
        self.assertEqual(reply.text, "Агент создан.")
        a = self.ag.get("ux-critic")
        self.assertEqual(a["tools"], ["web"])
        self.assertEqual(a["skills"], ["apogeus-visual", "apogeus-output"])
        self.assertIn("3 слабых места", a["role"])
        reply, _ = self.app.assistant.handle_callback(data)
        self.assertIn("устарела", reply.text)

    def test_cancel_writes_nothing(self):
        self.app.provider.reply = self.REPLY
        r = self.app.assistant.handle_full("заведи")
        reply, _ = self.app.assistant.handle_callback(r.buttons[0][1][1])
        self.assertIn("не создаю", reply.text)
        self.assertFalse(self.path().exists())

    def test_update_keeps_limits_and_backs_up(self):
        self.ag.save("ux-critic", {"description": "старый", "tools": [], "skills": [], "budget_usd": 2,
                                   "model": "opus"}, "Старая роль")
        self.app.provider.reply = self.REPLY
        r = self.app.assistant.handle_full("переделай")
        self.assertEqual(r.buttons[0][0][0], "Обновить")
        reply, _ = self.app.assistant.handle_callback(r.buttons[0][0][1])
        self.assertEqual(reply.text, "Агент обновлён.")
        a = self.ag.get("ux-critic")
        self.assertEqual((a["model"], a["budget_usd"]), ("opus", 2.0))
        self.assertNotIn("Старая роль", a["role"])
        self.assertEqual(len(list((self.home / "agents" / ".trash").glob("ux-critic-*.md"))), 1)

    def test_model_line_and_tier_saved(self):
        self.app.provider.reply = self.REPLY.replace("| web\n", "| web | лёгкая\n")
        r = self.app.assistant.handle_full("заведи критика")
        self.assertIn("Модель: лёгкая", r.text)
        self.app.assistant.handle_callback(r.buttons[0][0][1])
        self.assertEqual(self.ag.get("ux-critic")["model"], "haiku")

    def test_model_default_and_update_keeps_old(self):
        self.app.provider.reply = self.REPLY
        r = self.app.assistant.handle_full("заведи")
        self.assertIn("Модель: обычная", r.text)
        self.app.assistant.handle_callback(r.buttons[0][0][1])
        self.assertEqual(self.ag.get("ux-critic")["model"], "sonnet")

    def test_unknown_model_rejected(self):
        self.app.provider.reply = "ок\n@newagent ux-critic | Роль | | web | гигантская\nТекст\n@end"
        r = self.app.assistant.handle_full("агент")
        self.assertIn("нет модели", r.text)
        self.assertFalse(self.path().exists())

    def test_rights_line_always_present(self):
        self.app.provider.reply = "ок\n@newagent plain-one | Роль | | \nИнструкция\n@end"
        r = self.app.assistant.handle_full("агент")
        self.assertIn("Права: запись файлов", r.text)
        self.assertNotIn("интернет", r.text)

    def test_bad_draft_is_rejected_with_reason(self):
        cases = {
            "@newagent ux-critic | Роль | no-such-skill | web\nТекст\n@end": "нет скилла",
            "@newagent ux-critic | Роль | | shell\nТекст\n@end": "нет инструмента",
            "@newagent Bad_Name | Роль | | web\nТекст\n@end": "имя агента",
            "@newagent ux-critic | Роль | web\nТекст\n@end": "четыре поля",
            "@newagent ux-critic | Роль | | web\n\n@end": "пуста",
        }
        for bad, why in cases.items():
            self.app.provider.reply = "ок\n" + bad
            r = self.app.assistant.handle_full("агент")
            self.assertFalse(r.buttons, bad)
            self.assertIn("агент не оформлен", r.text, bad)
            self.assertIn(why, r.text, bad)
        self.assertFalse(self.path().exists())

    def test_system_prompt_explains_directive(self):
        self.app.provider.reply = "ок"
        self.app.assistant.handle_full("привет")
        self.assertIn("@newagent <имя-латиницей>", self.app.provider.calls[-1][0])


class OfferTests(AgentsBase):
    def test_offer_becomes_button_and_runs_on_tap(self):
        self.app.provider.reply = "Можно так.\n@offer /disk set low_gb 40\n@offer /ship 3"
        r = self.app.assistant.handle_full("установи порог 40 ГБ")
        self.assertNotIn("@offer", r.text)
        self.assertEqual(len(r.buttons), 1)  # /ship is not offered via button
        self.assertIn("кнопкой не предлагаю", r.text)
        label, data = r.buttons[0][0]
        self.assertIn("/disk set low_gb 40", label)
        reply, toast = self.app.assistant.handle_callback(data)
        self.assertIn("40 ГБ", reply.text)
        reply, toast = self.app.assistant.handle_callback(data)  # One-shot
        self.assertIn("устарела", reply.text)

    def test_ask_gets_buttons(self):
        from apogeus.permissions import Action, Level
        done = []
        a = self.app.assistant
        a.command = lambda name, args, *, from_offer=False: a.permissions.submit(
            Action("x.run", Level.ASK, "запустить x", lambda: done.append(1) or "готово", external=True)).text
        r = a.handle_full("/run x")
        (yes, ydata), (no, ndata) = r.buttons[0]
        self.assertTrue(ydata.startswith("perm:yes:"))
        reply, _ = a.handle_callback(ydata)
        self.assertEqual(done, [1])
        reply, _ = a.handle_callback(ydata)
        self.assertIn("уже не ждёт", reply.text)


class StandardsTests(AgentsBase):
    """Стандарты владельца видит тот, кто ставит задачи, — не только исполнители (было: постеры после погоды)."""

    def test_standards_and_lessons_in_chat_prompt(self):
        self.cmd("/learn apogeus-visual: несколько вещей — одной карточкой")
        self.app.assistant.handle("пришли подборку фильмов")
        system = self.app.provider.calls[-1][0]
        self.assertIn("Стандарты владельца", system)
        self.assertIn("One message per result", system)
        self.assertIn("Владелец увидит", system)
        self.assertIn("[apogeus-visual] 05.11: несколько вещей — одной карточкой".replace("05.11", time.strftime("%d.%m")),
                      system)
        self.assertNotIn("name: apogeus-output", system)  # Strip skill frontmatter

    def test_agent_gets_output_skill_and_previous_result(self):
        a = self.ag.get("researcher")  # No skills configured
        wd1 = self.ag.prepare_workdir(a)
        self.assertTrue((wd1 / ".claude" / "skills" / "apogeus-output" / "SKILL.md").exists())
        (wd1 / "out" / "page.html").write_text("<p>x</p>", encoding="utf-8")
        time.sleep(1.1)  # Run directories use second-level timestamps
        wd2 = self.ag.prepare_workdir(a)
        self.assertTrue((wd2 / "prev" / "page.html").exists())

    def test_previous_and_inbox_read_ordinary_output_with_their_own_limits(self):
        researcher = self.ag.get("researcher")
        out = self.ag.prepare_workdir(researcher) / "out"
        (out / "assets" / "empty").mkdir(parents=True)
        (out / "assets" / "icon.bin").write_bytes(b"asset")
        (out / "01.txt").write_bytes(b"old")
        os.utime(out / "01.txt", (1, 1))
        (out / "02.md").write_bytes(b"report")
        (out / "03.txt").write_bytes(b"x")
        fixtures = self.home / "fixtures"
        fixtures.mkdir()
        (fixtures / "sample").write_bytes(b"sample")
        (out / "00.txt").hardlink_to(fixtures / "sample")
        directory_link(out / "linked", fixtures)
        _, files, _ = self.ag._finalize_agent_result("done", out.parent)
        self.assertEqual(files, [("01.txt", b"old"), ("02.md", b"report"), ("03.txt", b"x")])

        prev = self.ag.prepare_workdir(researcher) / "prev"
        self.assertEqual((prev / "assets" / "icon.bin").read_bytes(), b"asset")
        self.assertTrue((prev / "assets" / "empty").is_dir())
        self.assertEqual((prev / "01.txt").read_bytes(), b"old")
        self.assertFalse((prev / "linked").exists())
        self.assertFalse((prev / "00.txt").exists())

        with mock.patch.object(agents, "INBOX_MAX_BYTES", 6):
            wd = self.ag.prepare_workdir(self.ag.get("designer"))
        inbox = wd / "inbox" / "researcher"
        self.assertEqual([p.name for p in inbox.iterdir()], ["02.md"])
        self.assertEqual((inbox / "02.md").read_bytes(), b"report")


class PickTests(AgentsBase):
    def test_menu_commands_without_number_offer_buttons(self):
        p = self.app.proposals
        p.add("Один", "x", "owner")
        p.add("Два", "y", "owner")
        p.update(2, status="ready")
        r = self.app.assistant.handle_full("/improve")
        self.assertEqual(len(r.buttons), 1)
        self.assertIn("№1 Один", r.buttons[0][0][0])
        r = self.app.assistant.handle_full("/diff")
        self.assertIn("№2", r.buttons[0][0][0])
        self.assertEqual(len(self.app.assistant.handle_full("/proposal").buttons), 2)
        p.update(1, status="deployed")
        self.assertIn("нечего", self.app.assistant.handle_full("/improve").text)

    def test_limit_and_propose_get_start_button(self):
        a = self.app
        a.improver.problem = lambda: None
        a.cfg.data["dev"] = {"auto_per_day": 0}
        a.provider.reply = "Положу в бэклог.\n@develop Обложки: присылать постеры"
        r = a.assistant.handle_full("хочу обложки")
        self.assertIn("лимит", r.text)
        label, data = r.buttons[0][0]
        self.assertIn("Запустить №1", label)
        started = []
        a.improver._build_safe = lambda pid: started.append(pid)
        a.assistant.handle_callback(data)
        self.assertEqual(started, [1])
        a.improver.busy = None
        a.provider.reply = "Записал.\n@propose Идея: что-то сделать"
        r = a.assistant.handle_full("идея")
        self.assertIn("Запустить №2", r.buttons[0][0][0])


class PreviewReportTests(AgentsBase):
    def test_ready_report_carries_previews(self):
        wt = Path(self._t.name) / "wt"
        (wt / ".preview").mkdir(parents=True)
        t0 = time.time()
        (wt / ".preview" / "card.png").write_bytes(b"PNG")
        shots = self.app.improver.previews(wt, t0)
        self.assertEqual(shots, [("card.png", b"PNG")])
        self.assertEqual(self.app.improver.previews(wt, t0 + 3600), [])  # Do not treat an old preview as new
        self.app.improver.notify("готово", buttons=[[("Diff", "ai:diff:1:x")]], files=shots)
        reply = self.app.outbox.get_nowait()
        self.assertEqual([f.kind for f in reply.files], ["card"])
        self.assertEqual(reply.buttons, [[("Diff", "ai:diff:1:x")]])


if __name__ == "__main__":
    unittest.main()

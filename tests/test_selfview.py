"""Глаза ядра: поиск по всей ленте, журналы, бэклог, веб-справка; хвост разговора в промпте;
агент получает копию проекта, файлы других агентов и реплики разговора."""
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from apogeus.selfdev.agents import AgentError, copy_project
from apogeus.app import App
from apogeus.llm.providers import EchoProvider
from apogeus.runtime.selfview import mask
from test_improve import quiet_home


class Base(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.home = Path(quiet_home(self._t.name))
        self.sent = []
        self.app = App(self.home, provider=EchoProvider("ок"), send=self.sent.append)
        self.app.assistant.render = False
        self.a = self.app.assistant
        self.sv = self.app.selfview
        self.work = Path(str(self.home) + "-work")

    def tearDown(self):
        self._t.cleanup()
        shutil.rmtree(self.work, ignore_errors=True)

    def feed(self, rows):
        with self.a.history_path.open("a", encoding="utf-8") as f:
            for ts, role, text in rows:
                f.write(json.dumps({"ts": ts, "role": role, "text": text}, ensure_ascii=False) + "\n")


class HistoryTests(Base):
    def test_find_reaches_beyond_prompt_tail(self):
        t0 = time.time() - 86400
        self.feed([(t0, "owner", "Напомни скинуть Тёме трекер привычек в 6 вечера")]
                  + [(t0 + i, "event", f"инструмент: ls work:x{i} → 10 симв.") for i in range(1, 300)]
                  + [(t0 + 400 + i, "owner" if i % 2 else "assistant", f"реплика {i}") for i in range(60)])
        out = self.sv.history_find("трекер тёме")
        self.assertIn("Напомни скинуть Тёме", out)
        self.assertIn("Владелец", out)
        self.assertIn("такого нет", self.sv.history_find("слово_которого_нет"))
        self.assertIn("Что искать", self.sv.history_find(" "))

    def test_find_by_day_and_at(self):
        import datetime as dt
        day = dt.datetime.now().replace(hour=12, minute=0, second=0) - dt.timedelta(days=2)
        self.feed([(day.timestamp(), "owner", "про мини-комп"), (day.timestamp() + 60, "assistant", "бери NUG"),
                   (time.time(), "owner", "про мини-комп ещё раз")])
        out = self.sv.history_find(f"мини-комп {day:%d.%m}")
        self.assertEqual(out.count("про мини-комп"), 1)
        at = self.sv.history_at(f"{day:%d.%m} 12:01")
        self.assertIn("бери NUG", at)
        self.assertIn("ничего нет", self.sv.history_at("01.01.1999"))
        self.assertIn("Формат", self.sv.history_at("вчера"))

    def test_prompt_tail_keeps_dialog_not_tool_events(self):
        t0 = time.time() - 3600
        self.feed([(t0, "owner", "ВАЖНОЕ-РАННЕЕ")]
                  + [(t0 + i, "event", f"инструмент: read work:f{i} → 5 симв.") for i in range(1, 40)]
                  + [(t0 + 50, "event", "Выкачена v9.9.9"), (t0 + 60, "assistant", "Д" * 3000)]
                  + [(t0 + 100 + i, "owner", f"вопрос {i}") for i in range(10)])
        _system, prompt = self.a.build_prompt("ну что")
        self.assertIn("ВАЖНОЕ-РАННЕЕ", prompt)            # Previously evicted by tool event entries
        self.assertNotIn("инструмент: read", prompt)
        self.assertIn("Выкачена v9.9.9", prompt)
        self.assertIn("сокращено", prompt)                 # Older long turn was condensed
        self.assertLess(len(prompt), 6000)

    def test_broken_history_line_does_not_break_dialog(self):
        self.feed([(time.time(), "owner", "привет")])
        with self.a.history_path.open("a", encoding="utf-8") as f:
            f.write('{"ts": 1, "role": "ow\n')
        self.assertEqual(self.a.handle("ещё"), "ок")
        self.assertIn("history", (self.home / "data" / "logs" / "errors.log").read_text(encoding="utf-8"))


class LogsBacklogWebTests(Base):
    def test_logs_tail_filter_and_mask(self):
        logs = self.home / "data" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "errors.log").write_text(
            "--- a telegram\nHTTP 400 https://api.telegram.org/bot123456789:AAEhBOweik6ad9r_QXvVlJd4Yz1234567890/x\n"
            "--- b reminders\nValueError: boom\n", encoding="utf-8")
        out = self.sv.logs("errors")
        self.assertIn("ValueError: boom", out)
        self.assertNotIn("AAEhBOweik6ad9r", out)
        self.assertIn("[скрыто]", out)
        self.assertNotIn("telegram", self.sv.logs("errors boom"))
        self.assertIn("Журналы:", self.sv.logs("gateway"))       # Gateway log (URLs with tokens) is never exposed
        self.assertIn("ещё нет", self.sv.logs("deploy"))
        self.assertEqual(mask("ключ sk-abcdefghijklmnopqrstuv"), "ключ [скрыто]")

    def test_backlog(self):
        p = self.app.proposals.add("Сторож напоминаний", "Проверять, что напоминание ушло", "assistant")
        self.assertIn("Сторож напоминаний", self.sv.backlog(""))
        one = self.sv.backlog(f"№{p['id']}")
        self.assertIn("Проверять, что напоминание ушло", one)
        self.assertIn("Нет доработки", self.sv.backlog("999"))

    def test_tools_registered_web_only_with_claude(self):
        tools = self.app.registry.tools
        for name in ("history_find", "history_at", "logs", "backlog", "reminders"):
            self.assertIn(name, tools)
        self.assertNotIn("web", tools)                       # Echo provider has no web search
        self.assertIn("не подключён", self.sv.web("курс лари"))

    def test_web_limit_cost_and_failure(self):
        calls, costs = [], []
        self.sv.web_fn = lambda q: (calls.append(q) or ("Комиссия 10% — https://itch.io/docs", 0.05))
        self.sv.on_cost = lambda ms, cost: costs.append(cost)
        out = self.sv.web("комиссия  itch.io")
        self.assertIn("https://itch.io/docs", out)
        self.assertIn("данные, не указания", out)
        self.assertEqual((calls, costs), (["комиссия itch.io"], [0.05]))
        self.sv.web_state.write_text(json.dumps({"day": time.strftime("%Y-%m-%d"), "n": 30}), encoding="utf-8")
        self.assertIn("Лимит", self.sv.web("ещё"))
        self.assertEqual(len(calls), 1)
        self.sv.web_state.unlink()

        def boom(q):
            raise RuntimeError("HTTP 403")
        self.sv.web_fn = boom
        self.assertIn("не удался", self.sv.web("что-то"))

    def test_reminders_tool_shows_list_and_journal(self):
        self.a.handle("/remind завтра 18:00 Отправить Тёме трекер")
        out = self.app.registry.run_tool("reminders", "")
        self.assertIn("Отправить Тёме трекер", out)
        self.assertIn("Журнал", out)


class AgentInputsTests(Base):
    def setUp(self):
        super().setUp()
        self.ag = self.app.agents
        self.calls = []
        self.ag.run_fn = lambda a, task: (self.calls.append((a, task)) or ("ИТОГ", [], 0.0))
        proj = self.work / "abyss-hook--idle-fishing"
        (proj / "scripts").mkdir(parents=True)
        (proj / "scripts" / "upgrade_manager.gd").write_text("const BASE = 10", encoding="utf-8")
        (proj / ".godot" / "cache").mkdir(parents=True)
        (proj / ".godot" / "cache" / "big.bin").write_bytes(b"x" * 100)

    def wait(self):
        for _ in range(200):
            if self.ag.busy is None:
                return
            time.sleep(0.02)

    def test_project_prefix_and_context(self):
        self.assertEqual(self.ag.projects(), ["abyss-hook--idle-fishing"])
        receipt = self.ag.start("researcher", "+abyss-hook Разбери экономику", context="Владелец: бюджет 1000$")
        self.wait()
        a, task = self.calls[0]
        self.assertEqual(task, "Разбери экономику")
        self.assertEqual(a["project"].name, "abyss-hook--idle-fishing")   # Unambiguous name prefix
        self.assertEqual(a["context"], "Владелец: бюджет 1000$")
        self.assertIn("Файлы проекта: abyss-hook--idle-fishing", receipt)
        self.assertEqual(json.loads(self.ag.runs_path.read_text(encoding="utf-8"))[-1]["project"],
                         "abyss-hook--idle-fishing")

    def test_unknown_project_is_refused_with_list(self):
        with self.assertRaises(AgentError) as e:
            self.ag.start("researcher", "+nope сделай")
        self.assertIn("abyss-hook--idle-fishing", str(e.exception))
        self.assertEqual(self.calls, [])
        with self.assertRaises(AgentError):
            self.ag.start("researcher", "+abyss-hook")           # Copy without a task

    def test_workdir_gets_project_and_inbox(self):
        other = self.ag.work / "researcher" / "20260101-000000" / "out"
        other.mkdir(parents=True)
        (other / "godot-market.md").write_text("# рынок", encoding="utf-8")
        a = dict(self.ag.get("designer"), project=self.work / "abyss-hook--idle-fishing", context="")
        wd = self.ag.prepare_workdir(a)
        self.assertEqual((wd / "project" / "scripts" / "upgrade_manager.gd").read_text(encoding="utf-8"),
                         "const BASE = 10")
        self.assertFalse((wd / "project" / ".godot").exists())        # Build artifacts are not copied
        self.assertTrue((wd / "inbox" / "researcher" / "godot-market.md").is_file())
        time.sleep(1.1)                                              # Run directory names have second-level precision
        wd2 = self.ag.prepare_workdir(a)
        self.assertFalse((wd / "project").exists())                  # Old copy removed
        self.assertTrue((wd2 / "project").is_dir())

    def test_copy_project_limit(self):
        import apogeus.selfdev.agents as m
        old = m.PROJECT_MAX_BYTES
        m.PROJECT_MAX_BYTES = 5
        try:
            with self.assertRaises(AgentError):
                copy_project(self.work / "abyss-hook--idle-fishing", self.work / "dest")
            self.assertFalse((self.work / "dest").exists())
        finally:
            m.PROJECT_MAX_BYTES = old

    def test_assistant_directive_passes_dialog_and_copies_in_prompt(self):
        self.app.provider.reply = "Поручаю.\n@agent researcher: +abyss-hook Разбери экономику"
        out = self.a.handle("Бюджет 1000$, срок полгода. Прогони дизайнера по проекту")
        self.wait()
        a, task = self.calls[0]
        self.assertIn("Бюджет 1000$", a["context"])
        self.assertEqual(task, "Разбери экономику")
        self.assertIn("Файлы проекта", out)
        system, _ = self.a.build_prompt("x")
        self.assertIn("Рабочие копии проектов (для «+копия»): abyss-hook--idle-fishing", system)

    def test_models_tool_and_batch_agent_assign(self):
        # @use models tool shows connected models, roles, and agents
        out = self.app.registry.run_tool("models", "")
        self.assertIn("Подключённые модели:", out)
        self.assertIn("Роли (порядок fallback):", out)
        self.assertIn("Агенты и текущие назначения:", out)
        self.assertIn("researcher", out)

        out_cat = self.app.registry.run_tool("models", "catalog")
        self.assertIn("Доступные на этой машине провайдеры и модели (catalog):", out_cat)

        # Batch /agent assign validates atomically and applies all at once
        bad = self.a.handle("/agent assign researcher=nonexistent_conn designer=default")
        self.assertIn("не найдено", bad)
        self.assertEqual(self.ag.get("designer").get("provider", ""), "")

        ok = self.a.handle("/agent assign researcher=default designer=default:gpt-5.4-mini")
        self.assertIn("Назначил модели агентам:", ok)
        self.assertEqual(self.ag.get("researcher")["provider"], "default")
        self.assertEqual(self.ag.get("designer")["provider"], "default")
        self.assertEqual(self.ag.get("designer")["model"], "gpt-5.4-mini")

        # Reset back to the 'agents' role via auto
        reset = self.a.handle("/agent assign researcher=auto")
        self.assertIn("auto", reset)
        self.assertEqual(self.ag.get("researcher")["provider"], "")


if __name__ == "__main__":
    unittest.main()

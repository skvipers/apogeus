import json
import re
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from modules.system.nanobrain import bridge as nb
from apogeus.app import App
from test_improve import quiet_home
from test_reflect import Sequence

Z_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def lines(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.errors = []
        self.b = nb.Bridge(Path(self._t.name), lambda w, e: self.errors.append((w, str(e))))

    def tearDown(self):
        self._t.cleanup()

    def check_event(self, ev, etype):
        self.assertEqual(tuple(ev), nb.EVENT_FIELDS)  # Exactly these top-level fields, nothing extra
        self.assertEqual(ev["schema_version"], "0.1")
        self.assertEqual(uuid.UUID(ev["event_id"]).version, 4)
        self.assertRegex(ev["timestamp"], Z_RE)
        self.assertEqual(ev["event_type"], etype)
        self.assertEqual(ev["source"], "apogeus")
        self.assertIsInstance(ev["payload"], dict)

    def test_thought_written_and_line_removed(self):
        text = ("Ответ владельцу.\n@thought hypothesis | Похоже, он катается чаще в выходные | "
                "моноколесо, Ритм | 0,7")
        clean, n = self.b.extract(text)
        self.assertEqual((clean, n), ("Ответ владельцу.", 1))
        [t] = lines(self.b.thoughts_path)
        self.assertEqual(tuple(t), nb.THOUGHT_FIELDS)
        self.assertEqual((t["schema_version"], t["source"], t["kind"]), ("0.1", "apogeus", "hypothesis"))
        self.assertEqual(t["tags"], ["моноколесо", "ритм"])
        self.assertEqual(t["confidence"], 0.7)
        [ev] = lines(self.b.events_path)
        self.check_event(ev, "thought_recorded")
        self.assertEqual(ev["payload"]["thought_id"], t["id"])
        # One line per event
        self.assertEqual(len(self.b.events_path.read_bytes().splitlines()), 1)

    def test_no_thought_is_normal(self):
        self.assertEqual(self.b.extract("Просто ответ."), ("Просто ответ.", 0))
        self.assertFalse(self.b.events_path.exists())
        self.assertEqual(self.errors, [])

    def test_bad_thought_dropped_quietly_but_logged(self):
        clean, n = self.b.extract("Ок.\n@thought mood | грусть | x | 2\n@thought observation | a | | 1.5")
        self.assertEqual((clean, n), ("Ок.", 0))
        self.assertFalse(self.b.thoughts_path.exists())
        self.assertEqual(len(self.errors), 2)

    def test_unknown_event_type_refused(self):
        self.assertIsNone(self.b.event("hello"))
        self.assertFalse(self.b.events_path.exists())

    def test_seeds_become_candidates_and_are_decided(self):
        self.b.dir.mkdir(parents=True)
        self.b.seeds_path.write_text(
            json.dumps({"id": "s1", "content": "Спросить про новый маршрут", "thought_ids": ["t1"]},
                       ensure_ascii=False) + "\nне json\n" + '{"id": "s2", "con', encoding="utf-8")
        self.assertEqual(self.b.take_seeds(), 1)
        self.assertEqual(self.b.take_seeds(), 0)  # Offset saved; incomplete trailing line without \n waits
        extra, ids = self.b.seeds_for_reflect()
        self.assertEqual(ids, ["s1"])
        self.assertIn("Спросить про новый маршрут", extra)
        self.b.reflection_finished("r1", spoke=False, fallback=False)
        evs = lines(self.b.events_path)
        self.assertEqual([e["event_type"] for e in evs],
                         ["candidate_created", "reflection_finished", "candidate_decided"])
        self.assertEqual(evs[2]["payload"], {"seed_id": "s1", "decision": "not_offered"})
        for e, t in zip(evs, [e["event_type"] for e in evs]):
            self.check_event(e, t)
        self.assertEqual(self.b.seeds_for_reflect(), ("", []))

    def test_seeds_flat_and_wrapped_forms(self):
        _, ids = self.seed({"id": "f1", "content": "Плоская тема"},
                           {"conversation_seed": {"id": "w1", "content": "Тема в обёртке"}},
                           {"conversation_seed": {"seed_id": "w2", "content": "С мыслями", "thought_ids": ["t9"]}})
        self.assertEqual(ids, ["f1", "w1", "w2"])
        created = [e["payload"] for e in lines(self.b.events_path) if e["event_type"] == "candidate_created"]
        self.assertEqual([c["thought_ids"] for c in created], [[], [], ["t9"]])  # thought_ids is optional
        log = self.b.service_log.read_text(encoding="utf-8")
        self.assertIn(nb.SEED_TAKEN_PREFIX + "f1 (строка 1, плоская)", log)
        self.assertIn(nb.SEED_TAKEN_PREFIX + "w1 (строка 2, обёртка)", log)
        self.assertNotIn(nb.SEED_SKIP_PREFIX, log)
        self.assertEqual(self.errors, [])
        self.assertNotIn("form", json.dumps(self.b._state()["seeds"]))  # Internal field is not persisted

    def test_bad_seed_lines_skipped_with_reason(self):
        self.b.dir.mkdir(parents=True)
        self.b.seeds_path.write_text(
            "не json\n"
            '{"id": "x1"}\n'
            '{"conversation_seed": "строка"}\n'
            '{"conversation_seed": {"content": "без id"}}\n'
            "[1, 2]\n"
            "\n"
            '{"id": "ok", "content": "Нормальная"}\n', encoding="utf-8")
        self.assertEqual(self.b.take_seeds(), 1)
        log = self.b.service_log.read_text(encoding="utf-8")
        skip = nb.SEED_SKIP_PREFIX
        self.assertIn(skip + "строка 1: не JSON", log)
        self.assertIn(skip + "id 'x1' (строка 2): нет content", log)
        self.assertIn(skip + "строка 3: conversation_seed не объект", log)
        self.assertIn(skip + "строка 4: нет id", log)
        self.assertIn(skip + "строка 5: запись не объект", log)
        self.assertIn(nb.SEED_TAKEN_PREFIX + "ok (строка 7, плоская)", log)
        self.assertEqual(len(self.errors), 1)
        self.assertIn("пропущено записей 5", self.errors[0][1])
        # Line numbers continue across incremental reads
        with self.b.seeds_path.open("a", encoding="utf-8") as f:
            f.write("{битая\n")
        self.b.take_seeds()
        self.assertIn(skip + "строка 8: не JSON", self.b.service_log.read_text(encoding="utf-8"))

    def test_bad_utf8_seed_line_logged(self):
        self.b.dir.mkdir(parents=True)
        self.b.seeds_path.write_bytes(b'{"id": "\xff"}\n')
        self.assertEqual(self.b.take_seeds(), 0)
        self.assertIn(nb.SEED_SKIP_PREFIX + "строка 1: не UTF-8", self.b.service_log.read_text(encoding="utf-8"))

    def seed(self, *objs):
        self.b.dir.mkdir(parents=True, exist_ok=True)
        self.b.seeds_path.write_text("".join(json.dumps(o, ensure_ascii=False) + "\n" for o in objs),
                                     encoding="utf-8")
        self.b.take_seeds()
        return self.b.seeds_for_reflect()

    def sent_payload(self):
        return [e for e in lines(self.b.events_path) if e["event_type"] == "message_sent"][-1]["payload"]

    def test_message_sent_carries_seed_id_of_marked_topic(self):
        extra, ids = self.seed({"seed_id": "a1", "content": "Про маршрут"},
                               {"seed_id": "b2", "content": "Про книгу", "thought_ids": ["t1", "t2"]})
        self.assertIn("2. Про книгу", extra)
        self.assertIn("@seed N", extra)
        clean, sid = self.b.take_seed_mark("Дочитал ту книгу?\n@seed 2")
        self.assertEqual((clean, sid), ("Дочитал ту книгу?", "b2"))
        self.b.reflection_finished("r1", spoke=True, fallback=False, sent_text=clean, seed_id=sid)
        self.assertEqual(self.sent_payload()["seed_id"], "b2")
        self.assertIn(nb.SEED_LOG_PREFIX, self.b.service_log.read_text(encoding="utf-8"))
        self.assertIn("seed_id — id темы", self.b.export()[2].decode("utf-8"))  # Description included in /nanobrain export
        self.check_event([e for e in lines(self.b.events_path) if e["event_type"] == "message_sent"][0],
                         "message_sent")

    def test_no_topic_no_seed_id_field_and_seed_requeued(self):
        self.seed({"id": "a1", "content": "Про маршрут"}, {"id": "b2", "content": "Про книгу"})
        clean, sid = self.b.take_seed_mark("Просто погода.")
        self.assertIsNone(sid)
        self.b.reflection_finished("r1", spoke=True, fallback=False, sent_text=clean, seed_id=sid)
        self.assertNotIn("seed_id", self.sent_payload())
        self.assertNotIn(nb.SEED_LOG_PREFIX, self.b.service_log.read_text(encoding="utf-8"))
        # Unused seeds are not burned as offered; they return to the queue for the next reflection
        self.assertEqual([e for e in lines(self.b.events_path) if e["event_type"] == "candidate_decided"], [])
        extra2, ids2 = self.b.seeds_for_reflect()
        self.assertEqual(ids2, ["a1", "b2"])
        self.assertIn("Про маршрут", extra2)
        # On the second reflection the model picks only b2 — only b2 closes while a1 stays queued
        clean2, sid2 = self.b.take_seed_mark("Как книга?\n@seed 2")
        self.b.reflection_finished("r2", spoke=True, fallback=False, sent_text=clean2, seed_id=sid2)
        decided = [e["payload"] for e in lines(self.b.events_path) if e["event_type"] == "candidate_decided"]
        self.assertEqual(decided, [{"seed_id": "b2", "decision": "offered"}])
        self.assertEqual(self.b.seeds_for_reflect()[1], ["a1"])

    def test_wrong_mark_is_cut_and_logged(self):
        self.seed({"id": "a1", "content": "Про маршрут"})
        clean, sid = self.b.take_seed_mark("Текст.\n@seed 7")
        self.assertEqual((clean, sid), ("Текст.", None))
        self.assertEqual(len(self.errors), 1)
        self.b.reflection_finished("r1", spoke=False, fallback=True, sent_text="запасной", seed_id="a1")
        self.assertNotIn("seed_id", self.sent_payload())  # Fallback text is off-topic

    def test_thought_ids_optional_and_odd_shapes_pass(self):
        _, ids = self.seed({"seed_id": "x1", "content": "a"}, {"seed_id": "x2", "content": "b", "thought_ids": None},
                           {"seed_id": "x3", "content": "c", "thought_ids": "t9"},
                           {"seed_id": "x4", "content": "d", "thought_ids": [1, "t1", ""]})
        self.assertEqual(ids, ["x1", "x2", "x3"])
        created = [e["payload"]["thought_ids"] for e in lines(self.b.events_path)
                   if e["event_type"] == "candidate_created"]
        self.assertEqual(created, [[], [], ["t9"], ["t1"]])
        self.assertEqual(self.errors, [])

    def test_user_response_only_on_explicit_reaction(self):
        self.b.reflection_finished("r1", spoke=True, fallback=False, sent_text="Дождь к вечеру кончится.")
        self.b.owner_text("ок")
        self.b.owner_text("👍")
        self.b.owner_reaction("👍", "Дождь к вечеру кончится.")
        self.b.owner_text("/status")
        self.assertNotIn("user_response", [e["event_type"] for e in lines(self.b.events_path)])
        self.b.owner_text("Отлично, тогда поеду после шести")
        self.b.owner_text("и ещё одно")  # Second reply is no longer an evaluation of that same message
        evs = [e for e in lines(self.b.events_path) if e["event_type"] == "user_response"]
        self.assertEqual(len(evs), 1)
        p = evs[0]["payload"]
        self.assertEqual(p["response"], "text")
        self.assertNotIn("text", p)  # Owner text is not written to the log
        sent = [e for e in lines(self.b.events_path) if e["event_type"] == "message_sent"][0]
        self.assertEqual(p["message_event_id"], sent["event_id"])

    def test_reaction_on_initiative_message(self):
        self.b.reflection_finished("r1", spoke=True, fallback=False, sent_text="Дождь к вечеру кончится.")
        self.b.owner_reaction("🔥", "Другое сообщение")
        self.b.owner_reaction("🔥", "Дождь к вечеру кончится.")
        evs = [e for e in lines(self.b.events_path) if e["event_type"] == "user_response"]
        self.assertEqual([e["payload"]["emoji"] for e in evs], ["🔥"])

    def test_old_message_not_rated(self):
        self.b.reflection_finished("r1", spoke=True, fallback=False, sent_text="x")
        s = json.loads(self.b.state_path.read_text(encoding="utf-8"))
        s["awaiting"]["ts"] = time.time() - nb.RESPONSE_WINDOW_S - 5
        self.b.state_path.write_text(json.dumps(s), encoding="utf-8")
        self.b.owner_text("Развёрнутый ответ владельца")
        self.assertNotIn("user_response", [e["event_type"] for e in lines(self.b.events_path)])


class AppBridgeTests(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.sent = []

    def tearDown(self):
        self._t.cleanup()

    def app(self, replies):
        self.provider = Sequence(replies)
        app = App(quiet_home(self._t.name), provider=self.provider, send=self.sent.append)
        app.assistant.render = False
        return app

    def test_custom_source_from_config(self):
        home = Path(self._t.name) / "custom"
        (home / "config").mkdir(parents=True)
        (home / "config" / "apogeus.toml").write_text('[nanobrain]\nsource = "aethon"\n', encoding="utf-8")
        app = App(home, provider=Sequence(["Ок.\n@thought observation | проверка | тест | 0.5"]), send=self.sent.append)
        app.assistant.render = False
        app.assistant.handle_full("привет")
        b = app.assistant.nanobrain
        [t] = lines(b.thoughts_path)
        [ev] = lines(b.events_path)
        self.assertEqual((t["source"], ev["source"]), ("aethon", "aethon"))
        self.assertIn('source = "aethon"', b.export()[2].decode("utf-8"))

    def test_dialog_thought_is_silent(self):
        app = self.app(["Понял, завтра напомню.\n@thought open_question | Зачем ему два бота? | боты | 0.4"])
        out = app.assistant.handle_full("напомни завтра")
        self.assertEqual(out.text, "Понял, завтра напомню.")  # Owner sees nothing new
        self.assertNotIn("@thought", app.assistant.history_path.read_text(encoding="utf-8"))
        b = app.assistant.nanobrain
        self.assertEqual(len(lines(b.thoughts_path)), 1)
        self.assertIn("@thought вид", self.provider.calls[0][0])  # Model knows about the directive
        # @thought reminder sits at the very end of the system prompt (after VOICE_REMINDER)
        sys_prompt = self.provider.calls[0][0]
        self.assertGreater(sys_prompt.rfind("@thought"), sys_prompt.rfind("## Перед ответом"))

    def test_initiative_reflection_events_and_seed_in_digest(self):
        app = self.app(["Дождь кончится к шести — можно ехать."])
        b = app.assistant.nanobrain
        b.dir.mkdir(parents=True)
        b.seeds_path.write_text(json.dumps({"id": "s9", "content": "Как прошла поездка в субботу?"},
                                           ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertTrue(app.registry.reflect("Инициатива", "Погода: дождь до 18:00", ""))
        for _ in range(200):
            if not app._reflecting:
                break
            time.sleep(0.02)
        app.drain_outbox(None)
        app.notifier.flush()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Как прошла поездка в субботу?", self.provider.calls[0][1])
        types = [e["event_type"] for e in lines(b.events_path)]
        self.assertEqual(types, ["candidate_created", "reflection_started", "reflection_finished", "message_sent"])
        for e in lines(b.events_path):
            self.assertEqual(set(e), set(nb.EVENT_FIELDS))
        self.assertNotIn("seed_id", lines(b.events_path)[-1]["payload"])
        # Topic was not chosen by the model — stays queued for the next reflection
        self.assertEqual([p["seed_id"] for p in b._state().get("seeds", [])], ["s9"])

    def test_initiative_by_seed_marks_message_and_hides_line(self):
        app = self.app(["Как прошла поездка в субботу? Видел, дождь кончился.\n@seed 1"])
        b = app.assistant.nanobrain
        b.dir.mkdir(parents=True)
        b.seeds_path.write_text(json.dumps({"seed_id": "s9", "content": "Как прошла поездка?",
                                            "thought_ids": ["t1"]}, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertTrue(app.registry.reflect("Инициатива", "Погода: дождь до 18:00", ""))
        for _ in range(200):
            if not app._reflecting:
                break
            time.sleep(0.02)
        app.drain_outbox(None)
        app.notifier.flush()
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("@seed", str(self.sent[0]))
        self.assertNotIn("@seed", app.assistant.history_path.read_text(encoding="utf-8"))
        self.assertEqual(lines(b.events_path)[-1]["payload"]["seed_id"], "s9")

    def test_export_command_one_file_with_tails_and_no_secrets(self):
        app = self.app(["Понял.\n@thought observation | токен 123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA тут | x | 0.5"])
        app.assistant.handle_full("привет")
        b = app.assistant.nanobrain
        for i in range(30):
            b.event("reflection_started", {"module": f"m{i}"})
        r = app.assistant.handle_full("/nanobrain")
        self.assertEqual(len(r.files), 1)  # Single message: document + caption
        self.assertTrue(r.file_caption)
        self.assertEqual(r.files[0].name, nb.EXPORT_NAME)
        self.assertIn("мыслей 1, событий 31", r.text)
        self.assertNotIn("data/", r.text)  # No file paths exposed to owner
        doc = r.files[0].data.decode("utf-8")
        self.assertIn("@thought <kind>", doc)
        self.assertNotIn("AAAAAAAAAAAAAAAAAAAA", doc)
        self.assertIn("[скрыто]", doc)
        events = doc.split("### initiative.events.jsonl")[1].split("```jsonl\n")[1].split("\n```")[0].splitlines()
        self.assertEqual(len(events), nb.EXPORT_LINES)
        self.assertEqual(json.loads(events[-1])["payload"], {"module": "m29"})  # Latest entries, not earliest
        log = (b.service_log).read_text(encoding="utf-8")
        self.assertIn(nb.SERVICE_PREFIX + "файл собран", log)

    def test_export_count_arg_and_empty(self):
        app = self.app(["-"])
        r = app.assistant.handle_full("/nanobrain")
        self.assertEqual(len(r.files), 1)
        self.assertIn("журналов ещё нет", r.text)
        self.assertIn("Файла ещё нет", r.files[0].data.decode("utf-8"))
        b = app.assistant.nanobrain
        for i in range(5):
            b.event("reflection_started", {"module": f"m{i}"})
        r = app.assistant.handle_full("/nanobrain 2")
        self.assertIn("последние 2", r.files[0].data.decode("utf-8"))
        r = app.assistant.handle_full("/nanobrain много")
        self.assertFalse(r.files)
        self.assertIn("Пример", r.text)

    def test_module_can_be_disabled_via_config(self):
        home = Path(self._t.name) / "disabled"
        (home / "config").mkdir(parents=True)
        (home / "config" / "apogeus.toml").write_text('[modules]\ndisabled = ["nanobrain"]\n', encoding="utf-8")
        p = Sequence(["Просто ответ."])
        app = App(home, provider=p, send=self.sent.append)
        app.assistant.render = False
        self.assertNotIn("nanobrain", app.registry.manifests)
        self.assertIsNone(app.assistant.nanobrain)
        self.assertNotIn("thought", app.registry.directives)
        system, _ = app.assistant.build_prompt("привет")
        self.assertNotIn("## Мысли для себя", system)
        self.assertIn("Не знаю команды", app.assistant.handle("/nanobrain"))
        # Dialog and reactions work without error when the module is disabled
        self.assertEqual(app.assistant.handle("привет"), "Просто ответ.")
        app.assistant.record_reaction("🔥", "Просто ответ.")

    def test_periodic_topics_without_dialog(self):
        app = self.app([])
        run = next(job.fn for job in app.registry.jobs if job.name == "background_topics")
        self.provider.replies = [json.dumps({"seeds": [{"content": "Как появляется радуга?"}]})]
        run()
        self.assertEqual(len(self.provider.replies), 1)
        self.assertIn("1 до 7", app.assistant.handle("/nanobrain topics 8"))
        self.assertIn("7", app.assistant.handle("/nanobrain topics 7"))
        run()
        self.assertIn("Как появляется радуга?", app.registry.run_tool("nanobrain_status", ""))
        self.provider.replies = ["unused"]
        run()
        self.assertEqual(self.provider.replies, ["unused"])
        self.assertIn("выключены", app.assistant.handle("/nanobrain topics off"))

    def test_builtin_reflection_generates_seeds_and_stats(self):
        from modules.system.nanobrain import engine as nb_engine

        # 1. Group thoughts by shared tags (Union-Find)
        notes = [
            {"id": "t1", "content": "Мысль 1", "tags": ["a", "b"]},
            {"id": "t2", "content": "Мысль 2", "tags": ["b", "c"]},
            {"id": "t3", "content": "Мысль 3", "tags": ["x"]},
        ]
        groups = nb_engine.group_thoughts(notes)
        self.assertEqual([[n["id"] for n in g] for g in groups], [["t1", "t2"], ["t3"]])

        # 2. Pipe '|' inside @thought content does not break the parser
        parsed = nb.parse_thought("observation | A | B | тег1, тег2 | 0.8")
        self.assertIsInstance(parsed, dict)
        self.assertEqual(parsed["content"], "A | B")

        # 3. End-to-end cycle in App: @thought -> /nanobrain think -> queued seed -> /nanobrain stats
        def fake_seed_reply(thought_id):
            return json.dumps({"seeds": [
                {"content": "Как продвигается идея с маршрутом?", "thought_ids": [thought_id],
                 "initiative_type": "question", "confidence": 0.85},
                {"content": "Подделка с чужим id", "thought_ids": ["nonexistent"], "confidence": 0.9},
            ]}, ensure_ascii=False)

        app = self.app(["Записал.\n@thought open_question | Интересно, как идёт маршрут? | маршрут | 0.8"])
        app.assistant.handle_full("поговорим про маршрут")
        b = app.assistant.nanobrain
        [t_row] = lines(b.thoughts_path)
        # Mock the model for /nanobrain think (returns JSON inside a Markdown fence)
        self.provider.replies = ["```json\n" + fake_seed_reply(t_row["id"]) + "\n```"]
        out = app.assistant.handle("/nanobrain think")
        self.assertIn("создано тем для инициативы: 1", out)
        # Repeated /nanobrain think skips already-processed thoughts
        self.assertIn("Новых неразобранных мыслей нет", app.assistant.handle("/nanobrain think"))
        # Generated seed is queued and visible in /nanobrain stats and nanobrain_status tool
        stats = app.assistant.handle("/nanobrain stats")
        self.assertIn("Мыслей: 1 (новых неразобранных: 0)", stats)
        self.assertIn("в очереди сейчас 1", stats)
        tool_out = app.registry.run_tool("nanobrain_status", "")
        self.assertIn("Очередь тем", tool_out)
        self.assertIn("Как продвигается идея с маршрутом?", tool_out)
        # Seeds do NOT enter the initiative pending queue
        app.registry.dispatch_events()
        ini_state_path = app.cfg.data_dir / "modules" / "initiative" / "state.json"
        if ini_state_path.exists():
            ini_st = json.loads(ini_state_path.read_text(encoding="utf-8"))
            self.assertFalse(any(str(p.get("key", "")).startswith("nb:") for p in ini_st.get("pending", [])))

    def test_spontaneous_scheduler_organic_timing_and_guardrails(self):
        import datetime as dt
        from modules.system.nanobrain import module as nb_mod

        cfg = nb_mod.normalize_config({
            "spontaneous_per_day": 2,
            "min_gap_min": 180,
            "owner_quiet_min": 25,
            "delay_min": 45,
            "delay_max": 180,
        })
        t0 = dt.datetime(2026, 11, 27, 14, 0)
        fixed_rand = lambda lo, hi: (lo + hi) / 2  # 112.5 min

        # No seeds -> idle
        dec, st = nb_mod.evaluate_spontaneous({}, cfg, now=t0, is_quiet=False, has_seeds=False, rand_fn=fixed_rand)
        self.assertEqual(dec, "idle")

        # Seeds present -> schedules a jittered timestamp
        dec, st = nb_mod.evaluate_spontaneous(st, cfg, now=t0, is_quiet=False, has_seeds=True, rand_fn=fixed_rand)
        self.assertEqual(dec, "scheduled")
        self.assertGreater(st["next_ping_at"], t0.timestamp())

        # Before scheduled time -> waiting
        dec, st = nb_mod.evaluate_spontaneous(
            st, cfg, now=t0 + dt.timedelta(minutes=60), is_quiet=False, has_seeds=True, rand_fn=fixed_rand
        )
        self.assertEqual(dec, "waiting")

        # During quiet hours -> do not fire, shift forward
        due = dt.datetime.fromtimestamp(st["next_ping_at"] + 5)
        dec, st = nb_mod.evaluate_spontaneous(st, cfg, now=due, is_quiet=True, has_seeds=True, rand_fn=fixed_rand)
        self.assertEqual(dec, "quiet")
        self.assertGreater(st["next_ping_at"], due.timestamp())

        # Owner just wrote -> do not interrupt an active chat
        due = dt.datetime.fromtimestamp(st["next_ping_at"] + 5)
        st["last_owner_ts"] = (due - dt.timedelta(minutes=5)).timestamp()
        dec, st = nb_mod.evaluate_spontaneous(st, cfg, now=due, is_quiet=False, has_seeds=True, rand_fn=fixed_rand)
        self.assertEqual(dec, "active_chat")

        # Owner has been quiet long enough and due time arrived -> fire!
        due = dt.datetime.fromtimestamp(st["next_ping_at"] + 5)
        st["last_owner_ts"] = (due - dt.timedelta(minutes=60)).timestamp()
        dec, st = nb_mod.evaluate_spontaneous(st, cfg, now=due, is_quiet=False, has_seeds=True, rand_fn=fixed_rand)
        self.assertEqual(dec, "fire")

        # After sending, enforces min_gap and daily cap
        st["sent_today"] = 1
        st["last_ping_ts"] = due.timestamp()
        st["next_ping_at"] = (due + dt.timedelta(minutes=30)).timestamp()
        dec, st = nb_mod.evaluate_spontaneous(
            st, cfg, now=due + dt.timedelta(minutes=31), is_quiet=False, has_seeds=True, rand_fn=fixed_rand
        )
        self.assertEqual(dec, "gap")

        st["sent_today"] = 2
        dec, st = nb_mod.evaluate_spontaneous(
            st, cfg, now=due + dt.timedelta(hours=5), is_quiet=False, has_seeds=True, rand_fn=fixed_rand
        )
        self.assertEqual(dec, "daily_limit")

    def test_spontaneous_pulse_triggers_model_only_reflect_without_fallback(self):
        app = self.app([])
        b = app.assistant.nanobrain
        b.seeds_path.parent.mkdir(parents=True, exist_ok=True)
        b.seeds_path.write_text(json.dumps({"id": "seed-spont-1", "content": "Спросить про новый уровень"}) + "\n", encoding="utf-8")
        # Set check deadline in the past and owner silence > 25 min
        sched_path = app.cfg.data_dir / "modules" / "nanobrain" / "scheduler.json"
        sched_path.write_text(json.dumps({
            "day": time.strftime("%Y-%m-%d"),
            "sent_today": 0,
            "last_owner_ts": time.time() - 3600,
            "next_ping_at": time.time() - 60,
        }), encoding="utf-8")
        # Disable quiet hours for this test
        app.registry.quiet_hours = lambda: "00:00-00:00"
        calls = []
        app.registry.reflect = lambda mod, digest, fallback="", **kw: (calls.append((mod, digest, fallback, kw)) or True)
        pulse = next(j.fn for j in app.registry.jobs if j.name == "spontaneous_pulse")
        pulse()
        self.assertEqual(len(calls), 1)
        mod_name, digest, fallback, kw = calls[0]
        self.assertEqual(fallback, "")  # Strictly no templated fallback!
        self.assertTrue(kw.get("include_seeds"))
        self.assertIn("Nano Brain", digest)

    def test_system_tier_manifest_defaults_and_no_fork(self):
        from apogeus.modsystem import ManifestError
        from apogeus.selfdev.improve import protected_edit_violations

        app = self.app([])
        m = app.registry.manifests["nanobrain"]
        self.assertEqual(m.tier, "system")
        self.assertEqual(m.status, "active")
        self.assertEqual(m.origin, "release")
        self.assertFalse(m.allow_fork)
        self.assertFalse(m.forkable)
        self.assertFalse(m.modifiable)
        self.assertEqual(m.review_after, "")
        self.assertNotIn("nanobrain", app.registry.always_enabled)
        self.assertNotIn("экспериментальн", m.hypothesis.lower())
        self.assertEqual(m.contracts, {"provides": ["nanobrain", "nanobrain.seeds_for_reflect", "config:nanobrain"]})

        cfg = app.registry.providers["config:nanobrain"]()
        self.assertEqual(cfg["topic_days"], 0)
        self.assertTrue(cfg["auto_reflect"])
        self.assertTrue(cfg["spontaneous_enabled"])
        self.assertEqual(cfg["spontaneous_per_day"], 2)

        with self.assertRaises(ManifestError):
            app.registry.fork_module("nanobrain")
        self.assertIn("нельзя", app.assistant.modules_command("fork nanobrain"))
        repo_root = Path(__file__).resolve().parent.parent
        violations = protected_edit_violations(repo_root, ["modules/system/nanobrain/module.py"])
        self.assertTrue(violations and "системный модуль «nanobrain»" in violations[0])

    def test_upgrade_from_previously_forked_instance_uses_system_and_preserves_data(self):
        home = Path(self._t.name) / "upgraded_fork"
        quiet_home(home)
        fork_dir = home / "modules" / "nanobrain"
        fork_dir.mkdir(parents=True)
        (fork_dir / "module.toml").write_text(
            'id = "nanobrain"\n'
            'name = "Nano Brain"\n'
            'status = "experimental"\n'
            'tier = "custom"\n'
            'license = "MIT"\n'
            'allow_fork = false\n'
            'hypothesis = "Старый форк"\n'
            'created = 2026-11-18\n\n'
            '[forked_from]\n'
            'id = "nanobrain"\n'
            'origin = "release"\n'
            'license = "MIT"\n'
            'forked_at = "2026-12-01"\n',
            encoding="utf-8",
        )
        fork_code = fork_dir / "module.py"
        fork_code.write_text(
            'def setup(api):\n    api.command("nanobrain_fork_marker", "m")(lambda a: "custom")\n',
            encoding="utf-8",
        )
        nb_dir = home / "data" / "nanobrain"
        nb_dir.mkdir(parents=True, exist_ok=True)
        thought = {
            "schema_version": "0.1", "id": "t-existing-1", "source": "apogeus",
            "kind": "observation", "content": "Сохранённая мысль до обновления",
            "tags": ["апгрейд"], "confidence": 0.8,
        }
        (nb_dir / "thoughts.jsonl").write_text(json.dumps(thought, ensure_ascii=False) + "\n", encoding="utf-8")
        (home / "data" / "state").mkdir(parents=True, exist_ok=True)
        (home / "data" / "state" / "nanobrain.json").write_text(
            json.dumps({"seen": ["old-seed-1"], "seeds": []}), encoding="utf-8",
        )
        mod_data = home / "data" / "modules" / "nanobrain"
        mod_data.mkdir(parents=True, exist_ok=True)
        (mod_data / "config.json").write_text(json.dumps({"topic_days": 3}), encoding="utf-8")

        app = App(home, provider=Sequence([]), send=self.sent.append)
        app.assistant.render = False
        self.assertEqual(app.registry.manifests["nanobrain"].tier, "system")
        self.assertEqual(app.registry.manifests["nanobrain"].origin, "release")
        self.assertEqual(app.registry.manifests["nanobrain"].status, "active")
        self.assertNotIn("nanobrain_fork_marker", app.registry.commands)
        self.assertTrue(any("nanobrain" in e and "нельзя перекрыть" in e for e in app.registry.errors))
        self.assertTrue(fork_code.is_file())
        self.assertIn("Мыслей: 1 (новых неразобранных: 1)", app.assistant.handle("/nanobrain stats"))
        self.assertIn("3", app.assistant.handle("/nanobrain topics"))
        self.assertIn("old-seed-1", app.registry.run_tool("nanobrain_status", ""))

    def test_upgrade_previously_disabled_and_forked_stays_disabled(self):
        home = Path(self._t.name) / "upgraded_disabled_fork"
        quiet_home(home)
        (home / "config").mkdir(parents=True, exist_ok=True)
        (home / "config" / "apogeus.toml").write_text('[modules]\ndisabled = ["nanobrain"]\n', encoding="utf-8")
        fork_dir = home / "modules" / "nanobrain"
        fork_dir.mkdir(parents=True)
        (fork_dir / "module.toml").write_text(
            'id = "nanobrain"\nname = "Nano Brain"\nstatus = "experimental"\ntier = "custom"\n'
            'license = "MIT"\nallow_fork = false\nhypothesis = "Старый форк"\ncreated = 2026-11-18\n'
            '[forked_from]\nid = "nanobrain"\norigin = "release"\n',
            encoding="utf-8",
        )
        (fork_dir / "module.py").write_text(
            'def setup(api):\n    api.command("nanobrain_fork_marker", "m")(lambda a: "custom")\n',
            encoding="utf-8",
        )
        nb_dir = home / "data" / "nanobrain"
        nb_dir.mkdir(parents=True, exist_ok=True)
        thoughts_file = nb_dir / "thoughts.jsonl"
        thoughts_file.write_text('{"id":"t1","content":"kept"}\n', encoding="utf-8")

        app = App(home, provider=Sequence(["Обычный ответ."]), send=self.sent.append)
        app.assistant.render = False
        self.assertNotIn("nanobrain", app.registry.manifests)
        self.assertIsNone(app.assistant.nanobrain)
        self.assertNotIn("nanobrain_fork_marker", app.registry.commands)
        self.assertIn("Не знаю команды", app.assistant.handle("/nanobrain"))
        self.assertTrue((fork_dir / "module.py").is_file())
        self.assertEqual(thoughts_file.read_text(encoding="utf-8"), '{"id":"t1","content":"kept"}\n')


if __name__ == "__main__":
    unittest.main()

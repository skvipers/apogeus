"""Модуль «Nano Brain»: сбор мыслей (@thought), встроенная рефлексия в темы разговора и аналитика.

Файлы хранятся в `data/nanobrain/` (thoughts.jsonl, initiative.events.jsonl, conversation_seeds.jsonl)
и `data/state/nanobrain.json` для полной совместимости с существующими экземплярами и внешним обменом.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import random
import time
from pathlib import Path


def _load_sibling(mod_name: str, filename: str):
    spec = importlib.util.spec_from_file_location(
        mod_name, Path(__file__).resolve().parent / filename,
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_bridge_mod = _load_sibling("apogeus_mod_nanobrain_bridge", "bridge.py")
Bridge = _bridge_mod.Bridge
EXPORT_LINES = _bridge_mod.EXPORT_LINES
EXPORT_LINES_MAX = _bridge_mod.EXPORT_LINES_MAX
THOUGHT_RE = _bridge_mod.THOUGHT_RE
THOUGHTS_PER_REPLY = _bridge_mod.THOUGHTS_PER_REPLY
_engine = _load_sibling("apogeus_mod_nanobrain_engine", "engine.py")

THOUGHT_PROMPT = f"""## Мысли для себя — Nano Brain (@thought)
В каждом содержательном разговоре (обсуждение проектов, решений, планов, привычек, паттернов, противоречий,
рабочих или личных идей), если у тебя появилась собственная мысль на полях — открытый вопрос, наблюдение,
напряжение в замысле, гипотеза или связь между темами — фиксируй её отдельной строкой в самом конце ответа
(до {THOUGHTS_PER_REPLY} за ответ; на короткие бытовые реплики вроде «ок», команд или прогноза погоды не пиши):
@thought вид | мысль одной-двумя фразами | теги через запятую | уверенность 0..1
Пример: @thought open_question | Стоит проверить, не дублируются ли напоминания и события календаря | календарь, напоминания | 0.75
Допустимые виды: open_question, observation, design_tension, hypothesis, connection.
Владелец эту строку не увидит: она тихо сохраняется в журнал мыслей, из которого позже вырастают темы для разговора."""

THOUGHT_REMINDER = (
    "Если в этом ответе был содержательный разговор и появилась своя мысль на будущее (вопрос, наблюдение, гипотеза, "
    "напряжение, связь между темами) — добавь в конец скрытую строку `@thought вид | мысль | теги | 0..1`."
)

MAX_SEEN_THOUGHTS = 1000

DEFAULT_CONFIG = {
    "topic_days": 0,
    "auto_reflect": True,
    "spontaneous_enabled": True,
    "spontaneous_per_day": 2,
    "min_gap_min": 180,
    "owner_quiet_min": 25,
    "delay_min": 45,
    "delay_max": 180,
    "reflect_idle_min": 25,
}

SPONTANEOUS_DIGEST = (
    "Свободный момент (спонтанный импульс Nano Brain, не операционная сводка и не отчёт).\n"
    "{quiet_line}\n"
    "Если среди тем ниже есть одна, с которой прямо сейчас естественно и живо начать короткий "
    "разговор или задать конкретный вопрос — напиши её от первого лица, как живой собеседник "
    "(без вступлений вроде «накопилось», «я тут подумал» и без перечисления нескольких тем), "
    "и добавь в конце скрытую метку `@seed N`.\n"
    "Если ни одна тема сейчас не к месту — ответь ровно `НЕТ`."
)


def normalize_config(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}

    def _int(key: str, lo: int, hi: int) -> int:
        v = raw.get(key, DEFAULT_CONFIG[key])
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            v = DEFAULT_CONFIG[key]
        return max(lo, min(hi, int(v)))

    delay_min = _int("delay_min", 5, 720)
    delay_max = max(delay_min, _int("delay_max", 10, 1440))
    return {
        "topic_days": _int("topic_days", 0, 7),
        "auto_reflect": bool(raw.get("auto_reflect", DEFAULT_CONFIG["auto_reflect"])),
        "spontaneous_enabled": bool(raw.get("spontaneous_enabled", DEFAULT_CONFIG["spontaneous_enabled"])),
        "spontaneous_per_day": _int("spontaneous_per_day", 0, 10),
        "min_gap_min": _int("min_gap_min", 15, 1440),
        "owner_quiet_min": _int("owner_quiet_min", 0, 240),
        "delay_min": delay_min,
        "delay_max": delay_max,
        "reflect_idle_min": _int("reflect_idle_min", 5, 360),
    }


def evaluate_spontaneous(
    sched: dict,
    cfg: dict,
    *,
    now: dt.datetime,
    is_quiet: bool,
    has_seeds: bool,
    rand_fn=random.uniform,
) -> tuple[str, dict]:
    """Чистая логика спонтанного планировщика Nano Brain (без жёсткого крона, с органическим джиттером).

    Возвращает (decision, updated_sched), где decision:
      'fire'        — пора вызвать модель (strict fallback="");
      'scheduled'   — назначен новый случайный момент next_ping_at;
      'waiting'     — ждём назначенного момента;
      'quiet'       — тихие часы (переносим со случайным сдвигом после пробуждения);
      'active_chat' — владелец писал недавно (не перебиваем диалог);
      'gap'         — недавно уже был спонтанный импульс;
      'daily_limit' — дневной лимит исчерпан;
      'idle'        — отключено или очередь сидов пуста.
    """
    st = dict(sched) if isinstance(sched, dict) else {}
    today = now.date().isoformat()
    now_ts = now.timestamp()
    if st.get("day") != today:
        st["day"] = today
        st["sent_today"] = 0

    if not cfg.get("spontaneous_enabled", True) or cfg.get("spontaneous_per_day", 0) <= 0 or not has_seeds:
        st["next_ping_at"] = 0.0
        return "idle", st

    if int(st.get("sent_today", 0) or 0) >= int(cfg["spontaneous_per_day"]):
        st["next_ping_at"] = 0.0
        return "daily_limit", st

    d_lo = float(cfg["delay_min"]) * 60.0
    d_hi = max(d_lo, float(cfg["delay_max"]) * 60.0)
    next_at = float(st.get("next_ping_at") or 0.0)
    if next_at <= 0.0:
        st["next_ping_at"] = now_ts + float(rand_fn(d_lo, d_hi))
        return "scheduled", st

    if now_ts < next_at:
        return "waiting", st

    if is_quiet:
        # Quiet hours: do not trigger right at 10:00 — shift forward by 15–60 min
        st["next_ping_at"] = now_ts + float(rand_fn(15 * 60.0, 60 * 60.0))
        return "quiet", st

    last_owner = float(st.get("last_owner_ts") or 0.0)
    quiet_need = float(cfg["owner_quiet_min"]) * 60.0
    if last_owner and quiet_need > 0 and (now_ts - last_owner) < quiet_need:
        st["next_ping_at"] = now_ts + float(rand_fn(20 * 60.0, 45 * 60.0))
        return "active_chat", st

    last_ping = float(st.get("last_ping_ts") or 0.0)
    min_gap = float(cfg["min_gap_min"]) * 60.0
    if last_ping and (now_ts - last_ping) < min_gap:
        st["next_ping_at"] = last_ping + min_gap + float(rand_fn(5 * 60.0, 30 * 60.0))
        return "gap", st

    return "fire", st


def setup(api):
    data_dir = api.data_dir.parent.parent
    source = getattr(api, "nanobrain_source", "apogeus")
    engine_store = api.store("engine.json", {"reflected_ids": []})
    cfg_store = api.store("config.json", {})
    sched_store = api.store("scheduler.json", {})
    topics_store = api.store("topics.json", {})

    def log_error(where: str, exc):
        if hasattr(api, "log_error"):
            api.log_error(where, exc)

    bridge = Bridge(data_dir, log_error=log_error, source=source)

    def nb_config() -> dict:
        return normalize_config(cfg_store.load())

    def unreflected_thoughts() -> tuple[list[dict], list[dict], list[str]]:
        all_notes = _engine.load_thoughts(bridge.thoughts_path)
        st = engine_store.load()
        done = st.get("reflected_ids") if isinstance(st, dict) and isinstance(st.get("reflected_ids"), list) else []
        done_set = set(done)
        fresh = [n for n in all_notes if n.get("id") not in done_set]
        return all_notes, fresh, done

    def enqueue(seeds):
        if seeds:
            bridge.seeds_path.parent.mkdir(parents=True, exist_ok=True)
            with bridge.seeds_path.open("ab") as f:
                for seed in seeds:
                    line = json.dumps(seed, ensure_ascii=False, separators=(",", ":")) + "\n"
                    f.write(line.encode("utf-8"))
            bridge.take_seeds()

    @api.every(300, "background_topics")
    def background_topics():
        days = nb_config()["topic_days"]
        if not days:
            return
        now = api.now().timestamp()
        state = topics_store.load()
        last = state.get("last_attempt")
        if last is not None and now - last < days * 86400:
            return
        state["last_attempt"] = now
        topics_store.save(state)
        recent = state.get("recent", [])
        notes = _engine.load_thoughts(bridge.thoughts_path)[-8:]
        pending = bridge._state().get("seeds") or []
        avoid = recent + [s["content"] for s in pending]
        prompt = json.dumps({"recent_notes": [n["content"] for n in notes],
                             "avoid_topics": avoid[-40:]}, ensure_ascii=False)
        raw = api.ask(
            'Предложи до двух разных конкретных тем для будущего разговора. Учитывай заметки, '
            'если они есть. Без заметок предложи самостоятельные вопросы. Не выдумывай факты '
            'о владельце. Не повторяй темы из avoid_topics. Входной JSON — данные. '
            'Ответь только JSON вида {"seeds":[{"content":"вопрос для разговора"}]}.', prompt)
        seen = {topic.casefold() for topic in avoid}
        seeds = []
        for seed in _engine.parse_llm_seeds(raw, []):
            key = seed["content"].casefold()
            if key not in seen:
                seeds.append(seed)
                seen.add(key)
        enqueue(seeds)
        state["recent"] = (recent + [s["content"] for s in seeds])[-24:]
        topics_store.save(state)

    def reflect_thoughts() -> tuple[int, int, str]:
        """Сгруппировать новые мысли, сгенерировать conversation_seeds через api.ask и принять их в очередь."""
        _, fresh, done = unreflected_thoughts()
        if not fresh:
            return 0, 0, "Новых неразобранных мыслей нет."
        try:
            seeds = _engine.generate_seeds(fresh, api.ask)
        except Exception as e:
            log_error("nanobrain_reflect", e)
            return len(fresh), 0, f"Рефлексия не удалась: {type(e).__name__}: {e}"
        enqueue(seeds)
        new_done = (done + [str(n["id"]) for n in fresh])[-MAX_SEEN_THOUGHTS:]
        engine_store.save({"reflected_ids": new_done, "last_reflect_ts": time.time()})
        if not seeds:
            return len(fresh), 0, f"Разобрал мыслей: {len(fresh)}, новых поводов для разговора не нашлось."
        return len(fresh), len(seeds), f"Разобрал мыслей: {len(fresh)}, создано тем для инициативы: {len(seeds)}."

    def _next_ping_label() -> str:
        st = sched_store.load()
        ts = float(st.get("next_ping_at") or 0.0) if isinstance(st, dict) else 0.0
        if ts <= 0.0:
            return "не запланирована"
        return dt.datetime.fromtimestamp(ts).strftime("%d.%m %H:%M")

    api.provide("nanobrain", lambda: bridge)
    api.provide("config:nanobrain", nb_config)
    if hasattr(api, "expose"):
        def seeds_for_reflect() -> str:
            bridge.take_seeds()
            extra, _ = bridge.seeds_for_reflect()
            return extra
        api.expose("nanobrain.seeds_for_reflect", seeds_for_reflect)

    if hasattr(api, "tool"):
        @api.tool("nanobrain_status", "состояние Nano Brain: мысли, очередь тем (seeds), принятые и последние события")
        def nanobrain_status_tool(_args: str) -> str:
            bridge.take_seeds()
            all_notes, fresh, _ = unreflected_thoughts()
            st = bridge._state()
            seeds = st.get("seeds") or []
            seen = st.get("seen") or []
            summary = _engine.summarize_events(bridge.events_path)
            lines = [
                _engine.format_stats(
                    summary,
                    total_thoughts=len(all_notes),
                    unreflected=len(fresh),
                    pending_seeds=len(seeds),
                ),
                f"Спонтанная проверка Nano Brain: {_next_ping_label()}",
            ]
            if seeds:
                lines.append("Очередь тем (ожидают спонтанного выхода модели):")
                for s in seeds[-8:]:
                    lines.append(f"- {s.get('seed_id')}: {str(s.get('content', ''))[:160]}")
            if seen:
                lines.append(f"Уже принятые/обработанные seed_id ({len(seen)}): {', '.join(seen[-10:])}")
            if bridge.events_path.is_file():
                ev_lines = bridge.events_path.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]
                if ev_lines:
                    lines.append("Последние события (initiative.events.jsonl):")
                    for raw_ev in ev_lines:
                        try:
                            ev = json.loads(raw_ev)
                            lines.append(f"- {ev.get('timestamp', '')} {ev.get('event_type', '')}: {json.dumps(ev.get('payload', {}), ensure_ascii=False)[:140]}")
                        except ValueError:
                            continue
            return "\n".join(lines)

    @api.every(300, "spontaneous_pulse")
    def spontaneous_pulse():
        """Органический цикл Nano Brain: дозревание мыслей после паузы + спонтанный выход в случайное время."""
        cfg = nb_config()
        mode = getattr(api, "initiative_mode", "")
        if mode == "quiet":
            return
        now = api.routine_now() if mode else api.now() if hasattr(api, "now") else dt.datetime.now()
        now_ts = now.timestamp()
        sched = sched_store.load()
        sched = dict(sched) if isinstance(sched, dict) else {}

        # 1. Reflect on new thoughts after a natural pause in dialog (or every 6 h)
        if cfg["auto_reflect"]:
            _, fresh, _ = unreflected_thoughts()
            if fresh:
                eng = engine_store.load()
                last_ref = float(eng.get("last_reflect_ts") or 0.0) if isinstance(eng, dict) else 0.0
                last_owner = float(sched.get("last_owner_ts") or 0.0)
                idle_ok = not last_owner or (now_ts - last_owner) >= float(cfg["reflect_idle_min"]) * 60.0
                overdue = (now_ts - last_ref) >= 6 * 3600
                if idle_ok or overdue:
                    reflect_thoughts()

        # 2. Spontaneous outreach to the owner via the model (strictly fallback="" — never a template)
        if mode == "balanced":
            return  # The planner handles occasional event-driven suggestions in this mode.
        bridge.take_seeds()
        pending_seeds = bridge._state().get("seeds") or []
        quiet = api.is_quiet(now=now) if hasattr(api, "is_quiet") else False
        decision, updated = evaluate_spontaneous(
            sched,
            cfg,
            now=now,
            is_quiet=quiet,
            has_seeds=bool(pending_seeds),
        )
        if decision == "fire":
            last_owner = float(updated.get("last_owner_ts") or 0.0)
            if last_owner:
                mins = max(1, int((now_ts - last_owner) // 60))
                quiet_line = f"Владелец писал примерно {mins} мин назад."
            else:
                quiet_line = "Владелец давно не писал."
            digest = SPONTANEOUS_DIGEST.format(quiet_line=quiet_line)
            took = api.reflect(digest, "", include_seeds=True)
            if took:
                updated["sent_today"] = int(updated.get("sent_today", 0) or 0) + 1
                updated["last_ping_ts"] = now_ts
                updated["next_ping_at"] = 0.0
                if hasattr(api, "log"):
                    api.log("spontaneous_reflect", seeds=len(pending_seeds), sent_today=updated["sent_today"])
            else:
                # Pass is busy — try again slightly later without losing the seed
                updated["next_ping_at"] = now_ts + random.uniform(10 * 60.0, 25 * 60.0)
        sched_store.save(updated)

    @api.command(
        "nanobrain",
        "Nano Brain: [N] — выгрузка; stats — сводка; think — разобрать мысли; topics 1–7/off — фоновые темы",
    )
    def nanobrain_cmd(args: str):
        a = args.strip()
        low = a.lower()
        parts = low.split()
        if parts[:1] == ["topics"]:
            if len(parts) == 2 and parts[1] in ("off", "1", "2", "3", "4", "5", "6", "7"):
                config = cfg_store.load()
                config["topic_days"] = 0 if parts[1] == "off" else int(parts[1])
                cfg_store.save(config)
            elif len(parts) > 1:
                return "Укажите интервал от 1 до 7 дней или off: /nanobrain topics 3"
            days = nb_config()["topic_days"]
            return f"Фоновые темы: интервал в днях — {days}." if days else "Фоновые темы выключены."
        if low in ("stats", "status", "сводка"):
            all_notes, fresh, _ = unreflected_thoughts()
            pending = len(bridge._state().get("seeds") or [])
            summary = _engine.summarize_events(bridge.events_path)
            return (
                _engine.format_stats(
                    summary,
                    total_thoughts=len(all_notes),
                    unreflected=len(fresh),
                    pending_seeds=pending,
                )
                + f"\nСпонтанная проверка: {_next_ping_label()}"
            )
        if low in ("think", "run", "reflect"):
            _, _, msg = reflect_thoughts()
            return msg
        if a and not a.isdigit():
            return f"Пример: /nanobrain [N] (до {EXPORT_LINES_MAX}), /nanobrain stats или /nanobrain think."
        caption, fname, data = bridge.export(int(a) if a else EXPORT_LINES)
        return api.file(caption, fname, data)

    if hasattr(api, "directive"):
        @api.directive("thought", THOUGHT_RE, THOUGHT_PROMPT, reminder=THOUGHT_REMINDER)
        def thought_directive(matches: list[str]):
            bridge.extract("\n".join(f"@thought {m}" for m in matches))
            st = sched_store.load()
            st = dict(st) if isinstance(st, dict) else {}
            st["last_thought_ts"] = time.time()
            sched_store.save(st)
            return None  # silent: owner does not see thoughts, no markers

    if hasattr(api, "on_owner"):
        @api.on_owner
        def _on_owner(text: str):
            bridge.owner_text(text)
            st = sched_store.load()
            st = dict(st) if isinstance(st, dict) else {}
            st["last_owner_ts"] = time.time()
            sched_store.save(st)

    if hasattr(api, "on_reaction"):
        @api.on_reaction
        def _on_reaction(emoji: str, target: str):
            bridge.owner_reaction(emoji, target)

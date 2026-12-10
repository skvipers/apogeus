"""Замер движка озвучки на этом ПК: скорость и размер на трёх фразах. Качество — на слух: файлы кладутся в
--out. Использование:
    python tools/tts_bench.py --home <дом>  [--out <папка>]
Берёт секцию [tts] из config/apogeus.toml дома; сравнить Piper и Silero — прогнать дважды с разными конфигами.
Ничего не устанавливает и в сеть не ходит."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from apogeus.config import Config  # noqa: E402
from apogeus.media.tts import Speaker, VoiceFail  # noqa: E402

PHRASES = ["Поставил на завтра, восемнадцать ноль-ноль: позвонить маме.",
           "Сегодня в Минске около пяти градусов, к вечеру дождь, зонт лучше взять с собой.",
           "Готово. Файл собран, там три раздела: цели, расходы и план на неделю. Если нужно, поправлю формулировки."]


def utf8_output():
    """Вывод — всегда UTF-8: ttsetup зовёт скрипт с -I (PYTHONIOENCODING не действует), а консоль/pipe на
    Windows — cp1251, и любой символ вне неё ронял замер посреди фраз (UnicodeEncodeError)."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)  # Mocked streams (e.g. StringIO in tests) lack reconfigure
        if reconf:
            reconf(encoding="utf-8", errors="replace")


def main() -> int:
    utf8_output()
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", required=True)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    cfg = Config.load(Path(a.home))
    problem = Speaker.config_problem(cfg)
    sp = Speaker.from_config(cfg)
    if problem or not sp:
        print(problem or "нет секции [tts]")
        return 1
    engine = getattr(sp, "engine", "") or Path(sp.command[0]).stem or "движок"   # silero runs via python
    t0 = time.time()
    print("прогрев:", "ok" if sp.warm() else "сбой", f"{time.time() - t0:.1f} с", flush=True)
    good = 0
    for i, p in enumerate(PHRASES, 1):
        tag = f"фраза {i}/{len(PHRASES)}"
        print(f"{tag}: старт, {len(p)} симв", flush=True)
        sp.trace = lambda what, sec, err, tag=tag: print(
            f"{tag}: {engine if what == 'синтез' else what} {sec:.1f} с — " + (f"сбой: {err}" if err else "ok"), flush=True)
        t0 = time.time()
        try:
            data = sp.speak(p)
        except VoiceFail as e:
            print(f"{tag}: сбой за {time.time() - t0:.1f} с — {e}", flush=True)
            continue
        dt = time.time() - t0
        good += 1
        print(f"{len(p):4d} симв -> {len(data) // 1024} КБ за {dt:.1f} с", flush=True)
        if a.out:
            Path(a.out).mkdir(parents=True, exist_ok=True)
            (Path(a.out) / f"bench_{len(p)}.ogg").write_bytes(data)
    print(f"итог: удачно {good} из {len(PHRASES)} фраз", flush=True)
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main())

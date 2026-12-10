"""Постоянный работник распознавания: модель загружается один раз и держится между голосовыми.

Запускается ядром (apogeus/media/voice.py, ключ `server` секции [voice]), сам вручную не нужен. Протокол по stdin/stdout,
по строке JSON на сообщение:
    старт:   → {"ready": true, "load_s": 12.3}              (после загрузки модели)
    запрос:  ← {"file": "путь"}   → {"text": "..."} или {"error": "..."}
Весь вывод ASCII (ensure_ascii), кодировка консоли не мешает. Нужен пакет faster-whisper в отдельном venv.
Пример в config/apogeus.toml:
    [voice]
    server = ["<voice-venv>/Scripts/python.exe", "tools/voice_server.py", "--model", "small", "--device", "cpu"]
"""
from __future__ import annotations

import argparse
import json
import sys
import time


def emit(obj: dict):
    sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="small")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--compute", default="int8")
    ap.add_argument("--lang", default="ru")
    ap.add_argument("--beam", type=int, default=1)  # 1 = greedy decoding, noticeably faster on CPU
    ap.add_argument("--threads", type=int, default=0)
    a = ap.parse_args(argv)
    t0 = time.time()
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(a.model, device=a.device, compute_type=a.compute, cpu_threads=a.threads)
    except Exception as e:  # Report fatal reason to core and exit so it falls back to the one-shot command
        emit({"fatal": f"{type(e).__name__}: {e}"[:300]})
        return 2
    emit({"ready": True, "load_s": round(time.time() - t0, 1), "model": a.model, "device": a.device,
          "compute": a.compute})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            path = json.loads(line)["file"]
            segs, _info = model.transcribe(path, language=a.lang or None, beam_size=a.beam, vad_filter=True)
            emit({"text": " ".join(s.text.strip() for s in segs).strip()})
        except Exception as e:  # One bad audio file must not crash the loaded model
            emit({"error": f"{type(e).__name__}: {e}"[:300]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

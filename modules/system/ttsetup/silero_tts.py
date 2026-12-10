"""Синтез Silero для APOGEUS: то же соглашение, что у Piper — текст в stdin (UTF-8), wav в --out.
Запускается python из отдельного окружения (engine/silero/venv, там torch); /ttsetup копирует скрипт
в engine/silero/. Сеть не нужна: модель — локальный файл --model (v4_ru.pt).
    python silero_tts.py --model v4_ru.pt --speaker baya --out x.wav < текст
Постоянный процесс (apogeus/media/tts.py, Speaker): torch и модель грузятся один раз, дальше запросы строками JSON:
    python silero_tts.py --model v4_ru.pt --speaker baya --serve
    → {"ready": true, "load_s": 9.8}  (или {"fatal": "..."} и выход)
    ← {"text": "...", "out": "x.wav"}  → {"ok": true, "sec": 0.6}  (или {"error": "..."})
"""
import argparse
import json
import sys
import time
import wave


def load(a):
    import torch  # noqa: E402 — available only inside the Silero venv
    torch.set_num_threads(max(1, a.threads))
    model = torch.package.PackageImporter(a.model).load_pickle("tts_models", "model")
    model.to(torch.device("cpu"))
    return torch, model


def synth(torch, model, text: str, speaker: str, rate: int, out: str):
    audio = model.apply_tts(text=text, speaker=speaker, sample_rate=rate, put_accent=True, put_yo=True)
    pcm = (audio.clamp(-1, 1) * 32767).to(torch.int16).numpy().tobytes()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def say(obj: dict):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve(a) -> int:
    t0 = time.time()
    try:
        torch, model = load(a)
    except Exception as e:  # noqa: BLE001 — report failure reason over protocol and exit
        say({"fatal": f"{type(e).__name__}: {e}"[:300]})
        return 3
    say({"ready": True, "load_s": round(time.time() - t0, 2)})
    for raw in sys.stdin.buffer:
        try:
            req = json.loads(raw.decode("utf-8"))
            text, out = str(req.get("text", "")).strip(), str(req["out"])
            if not text:
                raise ValueError("пустой текст")
            t1 = time.time()
            synth(torch, model, text, str(req.get("speaker") or a.speaker), a.rate, out)
            say({"ok": True, "sec": round(time.time() - t1, 2)})
        except Exception as e:  # noqa: BLE001 — one failed phrase must not crash the worker
            say({"error": f"{type(e).__name__}: {e}"[:300]})
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):      # Force UTF-8 for errors so ttsetup/tts.log does not receive garbled question marks
        reconf = getattr(stream, "reconfigure", None)
        if reconf:
            reconf(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--speaker", default="baya", choices=["baya", "aidar"])
    ap.add_argument("--out", default="")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--rate", type=int, default=24000, choices=[8000, 24000, 48000])
    ap.add_argument("--threads", type=int, default=4)
    a = ap.parse_args()
    if a.serve:
        return serve(a)
    if not a.out:
        print("нужен --out или --serve", file=sys.stderr)
        return 2
    text = sys.stdin.buffer.read().decode("utf-8").strip()
    if not text:
        print("пустой текст", file=sys.stderr)
        return 2
    torch, model = load(a)
    synth(torch, model, text, a.speaker, a.rate, a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

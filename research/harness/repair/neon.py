"""Extend the frozen repair pilot to a third, configured ACP model."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

import pilot

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "context"))
from live_core import capture_acp, configured


MODEL = "gemini-4-neon"


def infer(home, model, stage, prompt, cases, root, emit):
    provider = configured("neon", home, root / stage)
    row = {"type": "inference", "stage": stage, "model": model, "effort": pilot.EFFORT, "prompt": prompt}
    started = time.monotonic()
    with capture_acp(row):
        response = provider.complete(pilot.SYSTEM, prompt)
    if response.model != model or not isinstance(row.get("usage", {}).get("inputTokens"), int):
        raise RuntimeError("Missing server confirmation or usage data")
    answers = pilot.parse(response.text, [c.key for c in cases])
    row.update(output=response.text, pairs=answers, elapsed_s=round(time.monotonic() - started, 3))
    emit(row)
    print(model, stage, f"{len(cases)} tasks", flush=True)
    return answers


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--home", type=Path, default=pilot.ROOT / ".preview/neon-direct")
    args = p.parse_args()
    with (HERE / "observations.jsonl").open(encoding="utf-8") as file:
        original = json.loads(file.readline())
    for name, digest in original["frozen_files"].items():
        if hashlib.sha256((HERE / name).read_bytes()).hexdigest() != digest:
            p.error(f"Frozen file changed: {name}")
    with tempfile.TemporaryDirectory() as work, args.output.open("x", encoding="utf-8") as out:
        def emit(obj):
            print(json.dumps(obj, ensure_ascii=False), file=out, flush=True)
        emit({"type": "protocol", "utc": datetime.now(timezone.utc).isoformat(), "model": MODEL,
              "effort": pilot.EFFORT, "system": pilot.SYSTEM, "timeout": pilot.TIMEOUT, "max_attempts": 2,
              "order": ["specific", "general"], "frozen_files": original["frozen_files"]})
        with patch.object(pilot, "infer", infer):
            pilot.run(args.home, MODEL, Path(work), emit)


if __name__ == "__main__":
    main()

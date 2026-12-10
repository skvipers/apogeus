"""Replay the two complete Neon prompts under the pinned Astra provider.

python research/harness/astra/matched_batch.py NEON.json OUTPUT.json
"""
import argparse
import hashlib
import json
import tempfile
import time
from pathlib import Path

from benchmark import CodexProvider, EFFORT, MODEL, TIMEOUT, find_codex


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    fixture = json.loads(args.fixture.read_text(encoding="utf-8-sig"))
    expected = fixture["expected"]
    exe = find_codex({})
    if not exe:
        parser.error("Codex executable not found")
    results = []
    with tempfile.TemporaryDirectory() as work, args.output.open("x", encoding="utf-8") as out:
        provider = CodexProvider(MODEL, str(exe), TIMEOUT, Path(work), EFFORT)
        for variant in fixture["variants"]:
            prompt = variant["prompt"]
            t0 = time.monotonic()
            reply = provider.complete("", prompt)
            elapsed = time.monotonic() - t0
            if reply.model != MODEL:
                raise RuntimeError(f"Model identity mismatch: {reply.model}")
            lines = reply.text.strip().splitlines()
            results.append({
                "variant": variant["variant"], "model": reply.model, "effort": EFFORT,
                "prompt_utf8_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "response": reply.text, "elapsed_s": round(elapsed, 3), "usage": reply.usage,
                "exact_lines": sum(a == b for a, b in zip(lines, expected)),
                "line_count": len(lines), "all_exact": lines == expected,
            })
        json.dump(results, out, ensure_ascii=False, indent=2)
        out.write("\n")


if __name__ == "__main__":
    main()

"""Use the Apogeus ACP client against a managed Antigravity installation.

python research/harness/neon/probe.py --data-dir <instance-data> --mode options --output options-new.json
python research/harness/neon/probe.py --data-dir <instance-data> --mode prompts --output prompts-new.json
"""
import argparse
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2]))
from apogeus.llm import acp_client
from apogeus.llm.providers import find_antigravity

MODEL = "gemini-4-neon"


def run(cmd, prompt, key):
    # Observe the actual configuration returned by the real ACP server. Never
    # persist account identifiers, auth methods, trace text or session IDs.
    state = {}
    evidence = []
    rpc = acp_client._ACPClient.request
    row = {"requested": {key: "low"}, "evidence": evidence}

    def observe(client, method, params, **kwargs):
        if method == "session/prompt":
            if state.get("model") != MODEL:
                raise ValueError("unverified_model")
            if key == "thinking_level" and state.get(key) != "low":
                raise ValueError("unverified_level")
            forward = kwargs["on_notification"]
            events = {}
            row["notification_counts"] = events

            def count_event(msg):
                update = msg.get("params", {}).get("update", {})
                if update:
                    kind = update.get("sessionUpdate", "")
                    block = update.get("content") or {}
                    name = f"{kind}/{block.get('type', '')}" if isinstance(block, dict) else kind
                    if re.fullmatch(r"[a-z_/]{1,70}", name):
                        events[name] = events.get(name, 0) + 1
                forward(msg)

            kwargs["on_notification"] = count_event
        res = rpc(client, method, params, **kwargs)
        if method == "initialize":
            info = res.get("agentInfo") or {}
            row["agent"] = {k: info.get(k) for k in ("name", "version")}
        elif method in ("session/new", "session/set_config_option"):
            for opt in res.get("configOptions", []):
                if opt.get("id") in ("model", "thinking_level", "thought_level"):
                    state[opt["id"]] = opt.get("currentValue")
            evidence.append({"method": method, "config_id": params.get("configId"), **state})
        elif method == "session/prompt":
            row["stop_reason"] = res.get("stopReason")
            usage = res.get("usage")
            if isinstance(usage, dict):
                row["usage"] = {k: v for k, v in usage.items() if isinstance(v, (int, float))}
        return res

    with tempfile.TemporaryDirectory() as workdir, patch.object(acp_client._ACPClient, "request", observe):
        t0 = time.monotonic()
        try:
            response = acp_client.ask_acp(cmd, Path(workdir), prompt, model=MODEL,
                                          session_options={key: "low"}, timeout_s=90, allow_tools=False)
            row["output"] = response["text"]
        except ValueError as exc:
            row["error"] = str(exc)
        except acp_client.ACPError as exc:
            if acp_client._ACP_FATAL_SESSION_RE.search(str(exc)):
                row["error"] = "mcp_initialization_failed"
            else:
                row["error"] = "timeout" if "таймаут" in str(exc) else "ACP error"
        row["elapsed_s"] = round(time.monotonic() - t0, 3)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--mode", choices=("options", "prompts"), required=True)
    parser.add_argument("--output", type=Path, required=True, help="new JSON output path")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output already exists")
    found = find_antigravity(data_dir=args.data_dir)
    if not found:
        parser.error("Antigravity executable not found")
    exe, suffix = found
    rows = []
    expected = []
    if args.mode == "options":
        jobs = [(key, "Reply with the single word READY.", key)
                for key in ("thought_level", "thinking_level")]
    else:
        fixture = json.loads((HERE.parent / "neon_batch.json").read_text(encoding="utf-8"))
        expected = fixture["expected"]
        jobs = [(v["variant"], v["prompt"], "thinking_level") for v in fixture["variants"]]
        jobs += list(reversed(jobs))
    for arm, prompt, key in jobs:
        row = run([exe, *suffix], prompt, key)
        row["arm"] = arm
        if expected and "output" in row:
            lines = row["output"].strip().splitlines()
            row["exact_lines"] = sum(x == y for x, y in zip(expected, lines))
            row["exact_batch"] = lines == expected
        rows.append(row)
        args.output.write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(arm, row.get("error", "ok"), row["elapsed_s"], flush=True)


if __name__ == "__main__":
    main()

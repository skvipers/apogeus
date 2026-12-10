"""Pair the production tool-loop switch on two models. Each run uses 8 final turns.

python research/harness/context/live_core.py OUTPUT.jsonl
"""
import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from apogeus.app import App
from apogeus.config import Config
from apogeus.llm import acp_client
from apogeus.llm.models import ModelRegistry
from apogeus.llm.providers import Completion, Provider, ProviderError
from apogeus.modsystem import Tool
from apogeus.prompts import TOOLS_PROTOCOL


MODELS = {"astra": "gpt-6.2-astra", "neon": "gemini-4-neon"}
SYSTEM = TOOLS_PROTOCOL + "\n- doc_read — прочитать документ по ключу."
QUESTION = ("Из трёх последовательных результатов doc_read snapshot извлеки значение поля "
            "revision отдельно в каждом раунде. Ответь ровно тремя строками, по одному значению "
            "на строку в хронологическом порядке, включая повторы. Без нумерации и пояснений.")


def truth(case):
    states = ("r0", "r0", "r0") if case == "stable" else ("r0", "r1", "r0")
    return [hashlib.sha256(f"paired/{case}/{s}".encode()).hexdigest()[:12] for s in states]


class FinalTurn(Provider):
    """Intervene on the three requests for tool reads; let the production loop format its own final input."""
    name = "research"

    def __init__(self, provider):
        self.provider = provider
        self.requests = 0
        self.final_prompt = ""

    def complete(self, system, prompt):
        self.requests += 1
        if self.requests <= 3:
            return Completion("@use doc_read snapshot", "scripted")
        assert self.requests == 4
        self.final_prompt = prompt
        return self.provider.complete(system, prompt)


@contextmanager
def capture_acp(row):
    original = acp_client._ACPClient.request
    selected = {}

    def capture(client, method, params, **kwargs):
        if method == "session/prompt":
            level = selected.get("thinking_level", selected.get("thought_level"))
            if selected.get("model") != MODELS["neon"] or level != "low":
                raise ValueError("ACP did not verify the configured model and effort")
            row["confirmed_session"] = dict(selected)
        response = original(client, method, params, **kwargs)
        if method in ("session/new", "session/set_config_option"):
            for option in response.get("configOptions", []):
                if option.get("id") in ("model", "thinking_level", "thought_level"):
                    selected[option["id"]] = option.get("currentValue")
        elif method == "session/prompt":
            row["stop_reason"] = response.get("stopReason")
            row["usage"] = {k: v for k, v in (response.get("usage") or {}).items() if isinstance(v, int)}
        return response

    with patch.object(acp_client._ACPClient, "request", capture):
        yield


def configured(cid, home, work):
    cfg = Config.load(home)
    if cfg.get("roles.dialog") != [cid]:
        raise ValueError("Expected a single fixed dialog connection")
    reg = ModelRegistry.from_config(cfg, gateway=None)
    provider = reg.connections[cid].provider
    assert provider.model == MODELS[cid]
    if cid == "astra":
        assert provider.reasoning_effort == "low"
    else:
        assert provider.session_options.get("thought_level") == "low"
    work.mkdir(parents=True)
    provider.workdir = work
    provider.timeout_s = 60
    return provider


def trial(cid, home, case, arm, root):
    wrapper = FinalTurn(configured(cid, home, root / "empty"))
    app = App(root / "isolated-home", provider=wrapper)
    expected = truth(case)
    readings = []

    def read(key):
        assert key == "snapshot"
        rev = expected[len(readings)]
        readings.append(rev)
        return (f"revision={rev}\n" + "Строка документа. Индекс 0123456789. " * 120)[:2400]

    app.registry.tools["doc_read"] = Tool("doc_read", "Синтетическое чтение", read, "core", read_only=arm == "B")
    row = {"connection": cid, "case": case, "arm": arm, "read_only": arm == "B"}
    started = time.monotonic()
    try:
        with capture_acp(row) if cid == "neon" else nullcontext():
            result = app.assistant._complete_with_tools(SYSTEM, QUESTION)
    except ProviderError as err:
        row.update(status="unavailable", error_type=type(err).__name__)
    else:
        assert wrapper.requests == 4 and readings == expected
        assert result.model == MODELS[cid]
        usage = row.get("usage") or result.usage
        if not usage or not isinstance(usage.get("inputTokens"), int):
            raise RuntimeError("Missing server-side inputTokens")
        lines = result.text.strip().splitlines()
        row.update(status="ok", model=result.model, effort="low", usage=usage, response=result.text,
                   exact_rounds=[len(lines) > i and lines[i] == v for i, v in enumerate(expected)],
                   all_exact=(lines == expected), actual_reads=len(readings))
    row["elapsed_s"] = round(time.monotonic() - started, 3)
    prompt = wrapper.final_prompt.encode("utf-8")
    row.update(prompt_sha256=hashlib.sha256(prompt).hexdigest(),
               system_and_prompt_bytes=len(SYSTEM.encode()) + len(prompt))
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--astra-home", type=Path, default=ROOT / ".preview/astra-neon")
    parser.add_argument("--neon-home", type=Path, default=ROOT / ".preview/neon-direct")
    args = parser.parse_args()
    if "read_only" not in Tool.__dataclass_fields__:
        parser.error("Production tool read_only field is required")
    order = {"stable": "AB", "reverting": "BA"}
    with args.output.open("x", encoding="utf-8") as file, tempfile.TemporaryDirectory() as tmp:
        def emit(obj):
            print(json.dumps(obj, ensure_ascii=False), file=file, flush=True)

        emit({"type": "protocol", "utc": datetime.now(timezone.utc).isoformat(),
              "system": SYSTEM, "question": QUESTION, "order": order,
              "truth": {case: truth(case) for case in order}, "models": MODELS, "effort": "low",
              "variant": "A read_only=False; B read_only=True; global production default",
              "metric": "Final-turn server inputTokens. Pre-scripted tool choices; exact output and round-wise match."})
        for cid, home in (("astra", args.astra_home), ("neon", args.neon_home)):
            for case, arms in order.items():
                for arm in arms:
                    row = trial(cid, home, case, arm, Path(tmp, cid, case, arm))
                    emit(row)
                    print(cid, case, arm, row["status"], row.get("all_exact"), row.get("usage", {}).get("inputTokens"),
                          flush=True)


if __name__ == "__main__":
    main()

"""CodeRouter patch trials. Run independent model calls in separate processes."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from apogeus.config import Config
from apogeus.llm import acp_client, coderunner
from apogeus.llm.models import ModelRegistry


MODELS = {"astra": "gpt-6.2-astra", "luna": "gpt-6-luna", "neon": "gemini-4-neon"}
SKILL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")


def _category(message):
    detail = str(message).lower()
    for category, terms in (
        ("timeout", ("timeout", "timed out", "таймаут", "не уложился", "истекло время")),
        ("quota", ("rate limit", "usage limit", "quota", "429", "capacity", "hit your limit")),
        ("auth", ("unauth", "not logged", "sign in", "authentication", "login required", "401")),
        ("model_configuration", ("session configuration", "model and effort", "model mismatch")),
        ("sandbox", ("sandbox", "winerror 5", "access denied", "permission denied", "access is denied")),
        ("server_init", ("initialize", "mcp server", "failed to start")),
        ("executable_missing", ("не найден", "file not found", "no such file", "winerror 2")),
        ("connection", ("connection", "disconnect", "closed", "eof", "stdout до ответа")),
    ):
        if any(term in detail for term in terms):
            return category
    return "runner_error"


def _counts(raw):
    if not isinstance(raw, dict):
        return None
    return {k: v for k, v in raw.items()
            if isinstance(k, str) and re.fullmatch(r"[a-zA-Z_]{1,48}", k)
            and type(v) is int and v >= 0} or None


class _SkillRead:
    def __init__(self, workspace, skill_id):
        self.path = None
        self.body = ""
        self.value = None
        self.acp_reads = set()
        self.acp_locations = set()
        self.workspace = workspace
        if skill_id and SKILL_ID.fullmatch(skill_id):
            candidate = workspace / ".claude" / "skills" / skill_id / "SKILL.md"
            if candidate.is_file() and candidate.resolve().is_relative_to(workspace):
                self.path = candidate
                self.body = candidate.read_text(encoding="utf-8").strip()

    def codex(self, item):
        if not self.path or item.get("type") != "command_execution" or item.get("exit_code") != 0:
            return
        command = str(item.get("command", "")).replace("\\", "/").casefold()
        name = self.path.relative_to(self.workspace).as_posix().casefold()
        output = str(item.get("aggregated_output", "")).replace("\r\n", "\n")
        if name in command and self.body and self.body in output:
            self.value = True

    def acp(self, notification):
        if not self.path or notification.get("method") != "session/update":
            return
        update = (notification.get("params") or {}).get("update") or {}
        if update.get("sessionUpdate") not in ("tool_call", "tool_call_update"):
            return
        call = update.get("toolCallId")
        if not isinstance(call, str):
            return
        if update.get("kind") == "read":
            self.acp_reads.add(call)
        for location in update.get("locations") or []:
            name = location.get("path") if isinstance(location, dict) else None
            if isinstance(name, str) and (self.workspace / name) == self.path:
                self.acp_locations.add(call)
        if (update.get("status") == "completed" and call in self.acp_reads
                and call in self.acp_locations):
            self.value = True


class _CodexProcess:
    """Local subprocess facade for CodexCodeRunner.run, whose normal -o file stays authoritative."""
    TimeoutExpired = subprocess.TimeoutExpired

    def __init__(self, row, skill):
        self.row = row
        self.skill = skill
        self.error = ""

    def run(self, args, **kwargs):
        row = self.row
        if (args[1] != "exec" or args[args.index("-m") + 1] != row["model"]
                or 'model_reasoning_effort="low"' not in args):
            raise ValueError("model mismatch")
        proc = subprocess.run([*args[:2], "--json", *args[2:]], **kwargs)
        row["confirmed"] = "cli_model_and_effort_flags"
        turns = 0
        text = ""
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "turn.completed":
                turns += 1
                row["usage"] = _counts(event.get("usage")) if turns == 1 else None
            elif kind == "turn.failed":
                self.error = _category((event.get("error") or {}).get("message", ""))
            elif kind == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message":
                    text = str(item.get("text") or "")
                self.skill.codex(item)
        row["completed_turns"] = turns
        if proc.returncode and not self.error:
            self.error = _category(proc.stderr.decode("utf-8", "replace"))
        # Core falls back to stdout when the -o file is empty. Expose only the final message.
        return subprocess.CompletedProcess(args, proc.returncode, text.encode(), self.error.encode())


@contextmanager
def _acp_events(row, skill):
    original = acp_client._ACPClient.request
    selected = {}

    def request(client, method, params, **kwargs):
        if method == "session/prompt":
            level = selected.get("thinking_level", selected.get("thought_level"))
            if selected.get("model") != row["model"] or level != "low":
                raise ValueError("ACP did not verify model and effort")
            row["confirmed"] = "acp_model_and_effort_currentValue"
            consume = kwargs.get("on_notification")

            def observe(notification):
                skill.acp(notification)
                if consume:
                    consume(notification)

            kwargs["on_notification"] = observe
        response = original(client, method, params, **kwargs)
        if method in ("session/new", "session/set_config_option"):
            for option in response.get("configOptions") or []:
                if option.get("id") in ("model", "thinking_level", "thought_level"):
                    selected[option["id"]] = option.get("currentValue")
        elif method == "session/prompt":
            row["usage"] = _counts(response.get("usage"))
            reason = response.get("stopReason")
            row["stop_reason"] = reason if reason in (
                "end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled", "error", "failed"
            ) else "unknown"
        return response

    with patch.object(acp_client._ACPClient, "request", request):
        yield


def run_model(cid: str, workspace: Path, prompt: str, scratch: Path, timeout: int,
              skill_id: str | None = None) -> dict:
    """One native run. model_text, when present, is a transient diff for the caller's grader."""
    started = time.monotonic()
    row = {"status": "error", "category": "", "usage": None, "model": MODELS.get(cid, ""),
           "confirmed": "", "effort": "low", "skill_read": None}
    try:
        workspace = Path(workspace).resolve()
        routing_home = (Path(scratch) / "routing-home").resolve()
        if cid not in MODELS or not workspace.is_dir() or routing_home.is_relative_to(workspace):
            raise ValueError("invalid trial configuration")
        skill = _SkillRead(workspace, skill_id)
        profile = "neon-direct" if cid == "neon" else "astra-neon"
        profile_id = "astra" if cid == "luna" else cid
        source = Config.load(ROOT / ".preview" / profile)
        spec = dict(source.get("providers", {}).get(profile_id) or {})
        if spec.get("model") != MODELS[profile_id]:
            raise ValueError("profile model mismatch")
        spec["model"] = MODELS[cid]
        cfg = Config.load(routing_home)
        cfg.data["providers"] = {cid: spec}
        cfg.data["roles"] = {"code": [cid]}
        router = coderunner.CodeRouter(ModelRegistry.from_config(cfg, gateway=None), cfg)
        if cid == "neon":
            context = _acp_events(row, skill)
            facade = None
        else:
            facade = _CodexProcess(row, skill)
            context = patch.object(coderunner, "subprocess", facade)
        with context:
            result = router.run(workspace, prompt, home=routing_home, via=cid, reasoning_effort="low",
                                allowed_tools=("Read", "Glob", "Grep", "Edit", "Write", "Bash"),
                                budget_usd=1, timeout_s=timeout)
        row["skill_read"] = skill.value
        if facade and facade.error:
            row["category"] = facade.error
        elif result.is_error:
            row["category"] = _category(result.text)
        elif result.model != MODELS[cid] or result.runner_id != cid or not row["confirmed"]:
            row["category"] = "model_configuration"
        else:
            row["status"] = "ok"
            usage = row["usage"] or {}
            required = ("inputTokens", "outputTokens") if cid == "neon" else ("input_tokens", "output_tokens")
            if not all(key in usage for key in required):
                row["category"] = "missing_usage"
            if re.search(r"(?m)^--- [^\n]+\n\+\+\+ [^\n]+\n@@ ", result.text):
                row["model_text"] = result.text
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        row["category"] = _category(exc)
    if row["category"] == "timeout":
        row["status"] = "timeout"
    row["elapsed_s"] = round(time.monotonic() - started, 3)
    return row

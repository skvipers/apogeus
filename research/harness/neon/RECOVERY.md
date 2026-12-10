# Gemini 4 Neon via the Standard Apogeus Dialog Provider

Verified December 4, 2026 on Windows. For this check, the machine already had Antigravity CLI 1.5.14 installed and a single authorized Antigravity profile in T3. The command run from the repository root picks the active release and that profile. If multiple profiles are found, specify the desired one explicitly. A fresh temporary Apogeus home is created for each run.

```powershell
@'
import json
import tempfile
from pathlib import Path
from apogeus.config import Config
from apogeus.llm.models import ModelRegistry

t3 = Path.home() / ".t3"
profiles = (t3 / "userdata/providers/antigravity").glob("*/antigravity-acp")
profile, = (p.parent for p in profiles if p.is_dir())
catalog = t3 / "tools/antigravity-acp/win32-x64"
release = json.loads((catalog / "active.json").read_bytes())["releaseId"]
exe = catalog / "versions" / release / "agy.exe"
args = ["acp", "--gemini-dir", str(profile), "--app-data-dir",
        "antigravity-acp", "--include-default-customizations=false"]
with tempfile.TemporaryDirectory() as tmp:
    config = Path(tmp) / "config" / "apogeus.toml"
    config.parent.mkdir()
    config.write_text(
        '[providers.neon]\nkind="antigravity"\nmodel="gemini-4-neon"\n'
        'thought_level="low"\npath=' + json.dumps(str(exe)) +
        '\nargs=' + json.dumps(args) + '\n[roles]\ndialog=["neon"]\n',
        encoding="utf-8")
    models = ModelRegistry.from_config(Config.load(tmp), gateway=None)
    reply, conn = models.complete("dialog", "", "Reply with the single word READY. Do not use any tool.")
    print(conn.id, reply.model, reply.text, reply.duration_ms)
    assert (conn.id, reply.model, reply.text.strip()) == ("neon", "gemini-4-neon", "READY")
'@ | python -
```

The flag disabling default customizations applies within this process. The official client uses the existing profile for authentication. No evidence was found in this run that additional environment variables need to be passed. This command consumes provider quota and may create internal Antigravity history. The production Apogeus instance configuration was not involved in the run.

The standard chain `Config → ModelRegistry → AntigravityProvider → ask_acp` returned `READY` in 4.906 s. The ACP response confirmed `gemini-4-neon` and the `thought_level` switch from `high` to `low`. The server reported 9,043 tokens for the turn. The provider did not return a numeric dollar cost. [Protocol responses](registry-smoke.json).

With the older managed ACP server 1.5.2, the connection to the local HTTP MCP endpoint was refused. Two runs in an empty working directory produced the same error category. The server sent the error as plain text and finished the turn with `end_turn`, after which Apogeus detected the error in the text. Therefore, having a model list, confirmation of the chosen level, and even `end_turn` are insufficient as a dialog availability check. MCP configuration contents and authorization data were not used for diagnostics. [Diagnostics](legacy-diagnostic.json).

A serial paired experiment used a single CLI 1.5.14, the standard Apogeus child environment, example settings, an empty working directory, and a fresh ACP session per request. In ABBA order, each variant received the same six synthetic tasks twice. Both tool catalog formats produced 12/12 exact lines and 2/2 exact batches. The prose variant took 9.016 s and 9.297 s and used 19,675 tokens in total. Explicit signatures took 9.671 s and 8.828 s and used 19,774 tokens in total. Timings include client startup. Repeated requests on the same tasks do not expand the task set. [Prompts and ground truth](../neon_batch.json) · [Four responses and token counts](serial-batch.json).

A separate exploratory series with an extended T3 environment ran concurrently with other probes. In it, one request completed with an answer and three failed before `session/new` confirmation. The cause of those three failures was not determined. [Exploratory series results](recovery-batch.json).

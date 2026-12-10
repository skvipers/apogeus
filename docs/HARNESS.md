# Model Harness: What Exists, What We Measure, and What We Fix

Summary of ["Harness engineering" (Habr, 2026-11-30)](https://habr.com/ru/companies/speshu_ai/articles/1114144/) and takeaways for Apogeus. The article reviews the Harness-Bench, Pairing Matters, Scaffold Effect, and "Same Model, Different Harness" studies alongside OpenAI's report on one million lines of Codex code.

## 1. Core Thesis

**Agent = model + harness.** The same model inside different harnesses solves between 10% and 54% of tasks (a spread of up to 44 percentage points), while cost per task varies by 20–40×. Saying "a model scores X%" is therefore meaningless without stating the harness, limits, and cost. Weak points often lie in the shell rather than the model: each harness has its own failure "fingerprint" shared across models.

Eight harness subsystems: instructions and policies, context management, memory and state, tools, execution loop, verification and feedback, security and permissions, and orchestration. The model decides *what* to do; the harness ensures actions can be executed, verified, and rolled back.

Five observations from auditing 11 AI assistants (Claude Code, Codex CLI, Gemini CLI, Aider, …):

1. None uses agent frameworks — the loop is written by hand (a baseline agent fits in ~90 lines);
2. Vector search is unnecessary — exact text and file-structure search suffices;
3. Plain text instructions (`SKILL.md`) outperform complex protocols in adoption;
4. Rules migrate out of prompts into program configuration;
5. The harness has become a platform with its own standards (ACP).

## 2. What Apogeus Already Aligns With

| Subsystem / practice | Where in Apogeus |
| --- | --- |
| Hand-written loop without frameworks | `Assistant._complete_with_tools`: up to `TOOL_ROUNDS = 3` rounds × `TOOL_CALLS_PER_ROUND = 4` calls; code runners use our own `CodeRouter` |
| Repository-resident instructions instead of one giant prompt | `AGENTS.md`, `docs/PROJECT_MAP.md`, skills `.claude/skills/*/SKILL.md` and `<home>/skills/<name>/SKILL.md` |
| Policies enforced in code, not prompts | `Permissions` (ASK for external and irreversible actions), module tiers and AST check `modcheck.py`, `protected_edit_violations` in `/improve` |
| Model-independent verification | `Improver._verify` — independent checks regardless of what the agent claims: unit tests, module boundaries, protected changes to `tools/supervisor.py` |
| Harness failure "fingerprints" already fixed | v0.8.132: MCP initialization failure recognized as `ACPError` and routed to `CodeRouter` fallback; v0.8.131: Architect report emitted directly from agent output |
| Cost accounting | `UsageLedger` / `model.jsonl`, `cost_usd` in agent and self-improvement reports |

## 3. What Was Missing and Added in v0.8.136

### 3.1. Trajectories and Failure Types (Checklist Items 1–2)

Previously, history kept only the final reply; what the model did across tool rounds was lost. Now:

- `logs/tool_trace.jsonl` — every `@use` invocation: source (`dialog`, `triage`, …), model role, round, tool name, arguments (≤200 chars), result size, error flag, elapsed seconds, and repeat count. Recorded independently of what the model sees.
- `logs/failures.jsonl` — developer failures with typed classification: agents (`/agent`, `Agents._run_safe`) and self-improvement runs (`/improve`, `Improver._verify`). The failure type is also stored in `agent_runs.json` (`failure`) and on the proposal card.
- Tool `@use failures` — 30-day failure summary grouped by type (e.g., "improvements: 12 total; verification failed — 7, no_result — 3 …"). Recurring types reveal which component needs fixing.

Failure types (`apogeus/runtime/harness.py`):

| Type | Meaning | Most common in |
| --- | --- | --- |
| `verification` | Tests failed | `/improve` — change completed, but fails verification |
| `no_result` | Empty response, nothing committed | both |
| `budget` | Quota, rate limit, or spend cap | both |
| `timeout` | Exceeded time limit | `/agent`, `_run_tests` |
| `context` | Context window overflow | narrow-context runners |
| `runner` | Launch, auth, MCP, or executable not found | harness, not the model |
| `policy` | Permission or module boundary violation | `/improve` |

### 3.2. Loop Detector (Item 4)

Within a single reply, `_run_tools` counts repeated invocations by tool name and arguments. Every call still executes and is written to the trace with the actual returned size. A hint notifies the model about the repeated call and suggests finishing the reply if it already has enough data.

For explicitly marked read-only tools (`note_read` and `failures`), the loop keeps a full copy of the result in the current context. If a subsequent read of the same key produces an identical payload, the model receives a reference to the round and call index of the original output. A third identical match points back to the same full copy. If the payload changes — including an A → B → A round-trip — the model receives fresh text. Replies shorter than 256 characters, errors, and registry-truncated results remain inline and reset the cached pointer for that key. The next dialog turn starts fresh.

### 3.3. Single Retry After Test Failure

During a normal `/improve` run, independent verification can return `unittest` counters and failing test names back to the runner. The runner gets one additional attempt in the same working tree using the remaining time and budget. The follow-up verification covers all changes since the original base commit, including protected-file constraints. Runner crashes, verification timeouts, permission denials, and post-restart recovery terminate this path without an extra attempt. When a subscription runner does not report monetary cost, actual spend remains unknown.

### 3.4. Tool, Skill, and Runner Selection

In owner dialog with more than ten tools registered, `harness.tool_catalog = "compact"` exposes up to six matching tool descriptions plus `tool_search`. `@use tool_search *` returns all available tool names; searching by name or purpose returns full signatures. Setting `"full"` exposes the complete list. The registry executes calls and enforces availability identically in both modes.

Via `@use skill_search <topic>`, the lead model discovers skill IDs and descriptions. The directive `@agent researcher: --skills id1,id2 <task>` selects skill packages for a single run. In a template-created project, full copies of the chosen packages and client instructions live inside the project working directory. [Command examples and template layout](PROJECT_TEMPLATES.md)

For folder lookup, `pm_lookup <project> | <machine>` returns candidate bindings when a name is ambiguous. The owner picks a binding via button; on click, the project, device, and folder are re-verified. Handing off an in-progress task to the next runner includes the current task, open decisions, owner messages, and the previous run's ID and status. Command outputs come from the runner's report, free-form model text is marked as quoted, and missing verification results are surfaced explicitly to the next runner.

An empty `harness.escalation_connection` preserves the normal route. When a connection ID is configured, two consecutive rounds with identical calls and identical full outputs hand the remaining dialog steps to that escalation connection. It receives the original context, attached request images, and already-collected tool outputs. Call multiplicity, arguments, quotas, and image support are respected, and the global round limit remains unchanged. Calls after handoff appear in `logs/model.jsonl` under source `dialog.escalation`.

In a live pilot, models chose among four candidate edits across 12 scenarios with held-out inputs. With generic vs. specific diagnostics, Luna solved 4 and 6 tasks respectively, while Astra and Neon solved all 12 in both branches. First-turn accuracy was 3, 11, and 8 respectively. In that experiment, specific diagnostics included the failing input plus expected and actual values; production `/improve` restricts feedback to test names and counters. [Methodology and Luna/Astra choices](../research/harness/repair/results.md) · [Neon run](../research/harness/repair/neon.md) · [Catalog and routing benchmarks](../research/harness/routing/README.md)

A follow-up pilot across three real code changes yielded 15 accepted patches out of 18 working copies. A check locking the active log file uncovered loss of prior entries in two patches that had passed the baseline test suite. Detailed results include latency and token counts for Luna, Astra, and Neon in both branches. [Patches, data-preservation check, and routing conclusions](../research/harness/patches/results.md)

### Verifiable Edits via `/pm`

`/pm run <thr_id> --patch "docs/guide.md" --contains "First launch" -- Update the guide`
requests confirmation to create or update a file. `/pm continue` accepts the same flags. `--skill "skills/writing/SKILL.md"` points to an instruction file inside the working directory. In the Owner API, the thread run endpoint accepts a `patch` object with `path`, `contains`, and `skill` (only `path` is required).

The runner compares file contents before and after the task on the project machine, including non-Git folders:
- `changed` means the requested non-empty file was created or modified and passed the literal check.
- `already_satisfied` means the unchanged file already contains the required literal.
- This is a text check; verifying program behavior still requires tests.
- If the file vanished, became empty, or lacks the required literal, the outcome is `check_failed`.
- For an ordinary review, a text reply suffices; an empty reply with no file changes or command outputs yields `no_result`.

If neither an edit nor the target condition was met, the same runner can be invoked once more in a separate session. It proves read access to the target file and specified skill via a salted nonce hash, and proves directory write access via a one-time probe file that is subsequently deleted. Missing proof remains inconclusive. Diagnostics are capped at 60 seconds and the remaining run budget, requesting up to $0.20 for runners that support monetary limits. History records the outcome and access evidence. A remote client advertises `patch_contract: true` in exchange requests and returns evidence from the project machine.

In the [next run](../research/harness/empty_handoff/results.md), Luna modified the target file on all six first attempts across three new tasks. The baseline check accepted five patches, and the sixth passed an additional integration test for a historical version. In a separate [paired comparison](../research/harness/empty_handoff/retro-results.md) reproducing three earlier effectively empty first-turn cases, retrying with Luna passed baseline checks in one case, while handing off to Astra passed all three. Monetary charges are unknown. Choosing the model for a follow-up attempt remains with the owner.

## 4. Deferred Items and Rationale

| Candidate | Why not now | When to revisit |
| --- | --- | --- |
| Compressing differing tool outputs | Exact-repeat pointers already work for marked reads; summarizing differing outputs risks losing facts | If traces show context overflow caused by unique reads |
| Mistake-proof tool interfaces (item 6) | Needs trace data showing which calls produce `error` and which arguments models confuse | Alongside the item above |

## 5. How to Measure Honestly (from the Article, for Future Experiments)

1. Pin the model and version, including reasoning effort.
2. Use the exact same task set with identical token, time, and resource limits.
3. Change one harness component at a time.
4. Run multiple trials across different days.
5. Compare success rate, cost, and **failure types**, not just solve rate.
6. Differences smaller than 3 percentage points without a configuration description are noise.

Treat benchmarks with caution: OpenAI stopped reporting SWE-bench Verified (contamination, defective tests in 59% of tasks, saturation) and recommends SWE-bench Pro. Numbers from different studies cannot be summed.

## 6. Five Anthropic Patterns — Where Each Applies in Apogeus

| Pattern | In Apogeus |
| --- | --- |
| Pipeline (step → check → step) | `/improve`: build in worktree → `_verify` (tests, boundaries) → deploy via supervisor |
| Router (dispatch by type) | Command routing in `Assistant.command`, model roles `dialog` / `routine` / `code` / `agents` |
| Parallelization | Multiple `/agent` workers sharing `inbox`/`outbox` |
| Orchestrator-workers | `/agent` with project & skills; `/pm` with threads and handoffs (early implementation) |
| Evaluator-optimizer | `report_failure` → `on_failure` (model-based failure triage); no automatic second pass yet — see §4 |

Rule of thumb: start with the simplest pattern and add complexity only when the simple one falls short. Never add complexity without measurement.

## 7. Astra 6.2 and Gemini 4 Neon Pilot, December 4, 2026

Base core revision: `dc78fb3`. The catalog already knows `gpt-6.2-astra` and `gemini-4-neon`. In dialog, both models receive the same `@use` text protocol, registered tool descriptions, and up to three rounds of tool outputs. Roles, connections, and fallback routes are selected by `ModelRegistry`. Dedicated Codex and ACP runners handle coding tasks. The current split follows transport and runner capabilities, while the dialog prompt and result accumulation logic are shared. [Dialog loop](../apogeus/assistant.py) · [Registry](../apogeus/llm/models.py) · [Code runners](../apogeus/llm/coderunner.py)

### Primary Sources

- OpenAI documents function calling and structured output support for Astra. For our text-based route, tool-name and argument parsing should still be verified against the real Apogeus parser. [Astra Model Card](https://developers.openai.com/api/docs/models/gpt-6.2-astra)
- On the Neon model card for SWE-sweep, Google publishes 39.0% in the provider's harness and 12.8% in mini-SWE; those figures reflect an external benchmark where the entire runner changed. For the direct Gemini API, Google documents `LOW`, `MEDIUM`, `HIGH`, and `XHIGH` thinking levels. Over ACP, supported options and their current values are advertised by each server. [Neon Model Card](https://deepmind.google/models/model-cards/gemini-4-neon/) · [Google Guide](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/guides/gemini-4-neon) · [ACP Session Config Options](https://agentclientprotocol.com/protocol/v1/session-config-options)

### Argument Descriptions

Six Russian-language tasks, six pairs of independent Astra requests via Codex App Server 0.171.0 at `low` effort, with alternating A/B order. Variant A received the standard protocol and six tool descriptions; Variant B added an explicit rule covering positional arguments, whitespace, and multiple calls. Scoring required the exact call set with no extra text.

| Metric | Standard descriptions | With argument rule |
| --- | ---: | ---: |
| Fully correct tasks | 5/6 | 6/6 |
| Median request latency, s | 5.01 | 5.24 |
| Input tokens across six requests (incl. cache) | 81,535 | 82,117 |

The single divergence had an observable impact: Astra passed a log filter wrapped in literal quotes. Against the control log entry, searching with quotes produced zero hits while unquoted produced one. This case is suitable as an argument-parsing regression test. A single flipped outcome and differing cached-token counts are not enough to estimate overall accuracy gains or latency impact. [Protocol and scoring](../research/harness/astra/benchmark.py) · [All responses and counters](../research/harness/astra/pilot.jsonl)

In a second set, the same six decisions were presented in a single batch, varying only how three synthetic tools were described — prose sentences vs. signatures. Astra scored 6/6 in both variants. Two T3 runs selecting Antigravity / `gemini-4-neon` also scored 6/6. One request per variant cannot estimate variance, and six lines in one reply are not independent. T3 returned `model` while leaving `executedModel` empty — an artifact of the selected route. [Full tasks, reference, and T3 responses](../research/harness/neon_batch.json) · [Astra responses and input hashes](../research/harness/astra/matched_batch.json)

### Effective Neon Thinking Level Over ACP

Across two fresh Antigravity ACP 1.5.2 sessions, the server reported model `gemini-4-neon` with initial `thinking_level=high`. With Apogeus's public `thought_level=low` setting, the client skipped the unrecognized key and left `high` active. Passing the server-advertised `thinking_level=low` produced a `session/set_config_option` response confirming `low`. This measures session configuration separately from generation success. [Server responses](../research/harness/neon/options.json) · [Probe checking currentValue](../research/harness/neon/probe.py)

A repeat pair of diagnostic probes reproduced the result: `low` took effect in 0/2 sessions with the legacy key and 2/2 with the advertised key. Separately, four attempts ran the shared batch directly over ACP in ABBA order. All four confirmed the target model and `low`, yet none returned answers (median time to error: 13.789 s). Diagnostic probes received a text message reporting an MCP initialization failure alongside a formal `end_turn`, with no price or token counters. Results from T3 and the directly connected client are tracked separately. [Repeat diagnostics](../research/harness/neon/options-observed.json) · [Four direct runs](../research/harness/neon/prompts.json)

For future implementation, keep the existing instance-home config key and resolve it to the ACP server's advertised option ID after selecting the model. This spans dialog, code runners, agents, and the project effort list. Run reports should distinguish requested, confirmed, and unknown values for both model and effort level, and transport failures plus fallback transitions should be tracked separately from answer quality.

**Post-fix verification.** The instance home still stores `thought_level`. The client requests the model, reads the current option list from the server response, and submits the value under the advertised option ID. If the server returns a list with a different active value, the client fails before sending the task. Older servers that return only a success acknowledgement keep backward compatibility without independent value verification.

On the installed 1.5.2 server, the public `thought_level=low` setting now yielded a confirmed `thinking_level=low`, though generation on that installation still failed during MCP initialization. On the official `agy` 1.5.14 binary with a dedicated authenticated profile, the standard `ModelRegistry → AntigravityProvider` path confirmed `gemini-4-neon`, `thought_level=low`, and returned `READY`. [Retest on 1.5.2](../research/harness/neon/options-fixed.json) · [Verification on 1.5.14](../research/harness/neon/registry-smoke.json)

To reproduce, configure your `agy` path and authenticated profile in the test home's `config/apogeus.toml`. Below is an example for a profile layout using app directory `antigravity-acp` — replace both paths with local ones:

```toml
[providers.neon]
kind = "antigravity"
model = "gemini-4-neon"
thought_level = "low"
path = "/path/to/agy"
args = ["acp", "--gemini-dir", "/path/to/profile", "--app-data-dir", "antigravity-acp", "--include-default-customizations=false"]

[roles]
dialog = ["neon"]
```

For an end-to-end smoke test, run `python -m apogeus --home <test-home> say "Reply with one word READY"`.

The shared task batch was repeated sequentially over this direct route in ABBA order. Prose tool descriptions and signatures both achieved 12/12 exact lines and 2/2 fully correct batches, with median latencies of 9.16 s and 9.25 s respectively. Each variant repeated the same set of six cases. A preliminary run under a different environment with concurrent diagnostics encountered three session-open failures out of four attempts; only the isolated sequential experiment is used for quality evaluation. [Responses and usage across four sessions](../research/harness/neon/serial-batch.json) · [Preliminary run](../research/harness/neon/recovery-batch.json)

### Repeated Reads

In a deterministic test, both variants invoke the tool on every read. The prototype replaces the full copy of a long unchanged output with a pointer to the prior round. Across three reads of one stable document, cumulative input across four turns dropped from 38,555 to 27,839 UTF-8 bytes (−27.79%). Alternating a stable and a changing document dropped from 61,253 to 46,965 bytes (−23.33%). Five controls matched byte-for-byte, all 28 original inputs were reconstructed, and all 24 reads executed in both variants. [Protocol](../research/harness/context/protocol.md) · [Per-round measurements](../research/harness/context/result.json)

In the initial revision, the loop detector compared only tool name and arguments, so for mutable sources its "result will not change" hint was inaccurate. The production implementation in §3.2 compares full outputs.

A live check tested whether Astra can retrieve facts after repeated outputs are replaced by pointers. Across two pairs of synthetic documents, the model had to report the ID and revision of each document across three rounds. Run order was AB and BA across four independent Codex sessions using `gpt-6.2-astra` at `low` effort. Both variants yielded 12/12 exact `id@revision` pairs and two fully correct replies each. On the final request, input tokens dropped from 19,112 to 16,463 in scenario one and from 19,106 to 16,459 in scenario two — 38,218 → 32,922 total (−13.86%) including Codex overhead. Earlier rounds were replayed by the script; one compact attempt hit cache, and monetary cost is unknown. [Protocol, responses, and usage](../research/harness/context/live.jsonl) · [Live check script](../research/harness/context/live.py)

**Production loop acceptance.** The same handler executed three reads across eight runs, differing only in the `read_only` flag. On a stable document, final-request input tokens (including cache) dropped from 16,130 → 14,472 (−10.28%) on Astra and 13,312 → 10,996 (−17.40%) on Neon. On an A → B → A sequence, input text matched byte-for-byte across both variants. All eight live replies reproduced all three revisions accurately; tool choices in early rounds were scripted. [Methodology and reproduction command](../research/harness/context/live_core.md) · [Responses and raw counters](../research/harness/context/live_core.jsonl)

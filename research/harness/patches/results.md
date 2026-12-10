# Real Apogeus Patches on Luna, Astra, and Neon

Across three historical tasks, GPT-6 Luna with a task-specific skill passed one patch, while GPT-6.2 Astra with plain instructions passed three. In this pairing, Luna used 533,963 total tokens and Astra used 450,527 — a difference of 83,436 tokens, or 18.5% of Astra's usage. Monetary cost for subscription calls is unknown. [Protocol (frozen Russian, SHA-256 verified)](protocol.md) · [Protocol (English translation)](protocol.en.md) · [Frozen inputs and baseline checks](run-01/freeze.json)

## Conditions and Results

Three models received full working copies of the repository prior to each change. In one arm, the agent worked from plain instructions; in the other, it additionally received a skill file and an instruction to read it. A task counted as accepted when a patch to the target file passed both hidden behavioral checks and the existing subsystem tests. On failure, one repair turn was granted. Reasoning effort: `low`.

| Model | Instructions | Accepted on Turn 1 | Total Including Retry | Calls | Input, Including Cache | Cached Reads | Output | Model Time, s |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| GPT-6 Luna | Plain | 2/3 | 2/3 | 4 | 859,130 | 739,584 | 7,639 | 209.9 |
| GPT-6 Luna | With skill | 1/3 | 1/3 | 5 | 530,007 | 467,072 | 3,956 | 130.1 |
| GPT-6.2 Astra | Plain | 3/3 | 3/3 | 3 | 446,281 | 378,624 | 4,246 | 175.4 |
| GPT-6.2 Astra | With skill | 3/3 | 3/3 | 3 | 476,831 | 426,496 | 4,222 | 182.9 |
| Gemini 4 Neon | Plain | 3/3 | 3/3 | 3 | 599,964 | 510,153 | 22,307 | 323.7 |
| Gemini 4 Neon | With skill | 3/3 | 3/3 | 3 | 610,338 | 494,448 | 24,730 | 330.1 |

Time in the table sums model calls and tool execution. Grader verification took an additional 3.2 to 6.3 seconds per row. Three model processes ran concurrently. Codex reports input including cache in `input_tokens`; for Neon, `totalTokens − outputTokens` was used. Technical context, tool-call count, and tokenization vary by provider. [Machine-readable per-task totals](run-01/analyze.json)

| Task | Luna Plain / With Skill | Astra Plain / With Skill | Neon Plain / With Skill |
| --- | --- | --- | --- |
| Log rotation | accepted / no patch | accepted / accepted | accepted / accepted |
| Postcard themes | accepted / no patch | accepted / accepted | accepted / accepted |
| Profile directness | no patch / accepted | accepted / accepted | accepted / accepted |

Eighteen independent runs and 21 model turns took place. All 15 delivered patches passed acceptance on the first turn. In the other three cases, Luna finished both turns without an applicable change. Full patches are stored alongside the logs. Each was reapplied to a clean historical archive, and all 15 outcomes reproduced. [Replay verification](run-01/replay.json) · [Luna rotation log](run-01/rotation/luna.jsonl)

On primary checks, the skill gave Luna one paired win and two losses. On profile settings, it enabled Luna's only successful solution for that task. On postcards, plain Luna used 202,378 tokens and 43.4 seconds, while plain Astra used 109,667 tokens and 39.4 seconds. Within this task set, there was no confirmed token savings from choosing Luna with a skill over plain Astra at equal coverage. For new tasks, that remains an open question.

## Post-Series Findings

**Active log file lock.** The primary test locked the oldest archive file. Reading the candidate patches raised the question of whether prior history would survive if Windows locked `audit.jsonl` itself. The grader held that file open, triggered another write, inspected the full history, then released the lock and checked recovery. The historical implementation and both Astra variants preserved all four prior records. Among the five delivered model patches, two lost data during the lock:

| Variant | Lost Before Lock Release | Record Numbers After Unlock and Successful Write #5 |
| --- | --- | --- |
| Luna, plain instructions | 0, 1, 2 | 3, 5 |
| Neon, plain instructions | 0 | 1, 2, 3, 5 |
| Astra in both conditions, Neon with skill, historical implementation | None | 1, 2, 3, 5 |

For Neon, premature loss of the oldest record is visible only in the intermediate snapshot; after the next successful rotation, that record is evicted as expected. This check was added after inspecting Luna's solution and is excluded from the primary score. Two independent runs produced identical results. [Snapshots and patch hashes](audit_rotation.json) · [Audit script](audit_rotation.py)

**Skill delivery to Luna.** Replaying the postcard task, Luna received the same skill file, then in a fresh copy received the same text embedded directly in the prompt. The path variant recorded three failed skill-read commands. The inline-text variant still showed filesystem access errors. In both cases, diagnostics recorded zero recognized write attempts and zero file-change events. These are two additional single turns excluded from the main-series tables. [Diagnostic logs](exploratory-luna-delivery-01/luna-postcard-delivery.jsonl)

A separate third turn received an explicit absolute path to its temporary working copy. Both read commands failed and no write attempts were recorded. Thus, neither inlining the skill text nor supplying a path hint resolved the observed failure on its own. Error categories are derived from tool output; the exact root cause at the process or model-generated command level remains open. [Explicit-path probe result](exploratory-luna-root-01/result.json)

## Routing Takeaway

Within this pilot, plain Astra produced the most reliable results across all three tasks and the additional filesystem lock failure. For Neon on log handling, there is reason to keep the task-specific skill. All models' results remain subject to random variance: each task-and-condition cell had only one working copy.

When a runner finishes a turn without modifying the target file, the coordinator model can verify that the working copy and skill exist and that reading and writing work in the assigned folder. Three Luna retry turns after a no-patch report yielded zero additional solutions. When access is confirmed, the next candidate policy to test is handing the task off to another runner immediately after the first empty result. Live production instance settings were not modified during this study.

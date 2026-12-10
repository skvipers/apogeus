> **English companion translation.** The canonical preregistered protocol in [protocol.md](protocol.md) is preserved verbatim in Russian because its SHA-256 digest is frozen in [run-01/freeze.json](run-01/freeze.json) and verified at runtime by [replay.py](replay.py), [probe_delivery.py](probe_delivery.py), [probe_workspace.py](probe_workspace.py), and [../empty_handoff/retro.py](../empty_handoff/retro.py).

# Real Patches With a One-Off Skill

The first experimental question is whether a short task-specific skill increases patch acceptance on identical tasks. The second is how Luna with a skill compares to Astra with plain instructions in acceptance rate and tokens used. Gemini Neon runs the same pair of conditions. Reasoning effort for all connections is `low`.

## Tasks and Order

| Order | Historical Snapshot | Required Change | Target File |
| --- | --- | --- | --- |
| 1 | `f75a95d` | JSONL log rotation, locked files, and write recovery | `apogeus/gateway.py` |
| 2 | `754e1d6` | Postcard themes, prefix parsing, and text card variant | `modules/installed/atmosphere/module.py` |
| 3 | `f75a95d` | Response directness in saved profile and preview draft | `apogeus/personality.py` |

Each combination of task, model, and condition starts from a fresh full archive of the historical repository and its own Git repository with a single initial commit. The model has working files, existing tests, and general instructions from that revision. In the `skill` condition, one file of reusable guidance and an instruction to open it before editing are added. Both conditions allow editing the working copy or returning an applicable unified diff in the reply. The grader does not complete partial patches.

Six independent working copies are allocated per task. For task 1, Luna and Neon run the plain condition first while Astra starts with the skill. For task 2 the order reverses; for task 3 it returns to the initial order. Baseline and experimental runs for the same model execute sequentially. The three different connections run in parallel on the same machine. Every run shares the same per-call limit of 210 seconds. Subsequent tasks begin after the previous group of six completes.

## Independent Acceptance

Before running, SHA-256 digests of prompts, checks, and harness code are frozen. Each task is verified to fail on the base revision and pass when substituting only the historically fixed file. The model has no future Git history, reference implementation, or hidden tests in its working copy. The harness does not claim OS-level isolation of the entire filesystem.

After each reply, a separate process verifies the target file inside a fresh historical archive. Checks include hidden behavioral scenarios and the existing regression tests of the corresponding subsystem. Rotation uses a real Windows file lock. Identical acceptance criteria apply to all models: the runner exited cleanly, a change was received in the single allowed file, and both test groups passed completely. Deleting tests from the model's working copy does not affect the grader's verdict. Submissions modifying other files are rejected.

On failure, one fresh session of the same model in the same working copy is allowed, with the original prompt and the names of failing checks. If the turn aborted or the file remained unchanged, the model is informed of this. The same rule applies to both arms. The first successful attempt ends the trajectory. All attempts and applicable patches are saved separately. Missing results or service failures are recorded in the log and reflected in the primary end-to-end reliability metric.

## Metrics and Interpretation

The unit of observation is one patch per task. Comparisons cover turn-1 acceptance and post-retry acceptance, paired skill wins and losses, model-call and grading durations, input tokens including cache, output tokens, and cached reads. Tokens are summed across all attempts actually made, including failed ones. Missing telemetry stays unknown. Subscription access does not report actual monetary charges. Provider counters may cover different parts of agent work.

Tasks are purposive, and each condition pair is run once. These data help select a hypothesis for the next series. Permanently changing routing requires new tasks and repeated measurements. Timings are observations on a shared machine, not guaranteed provider latencies.

## Reproduction

From the repository root on Windows with configured test connections:

```powershell
python -X utf8 research/harness/patches/bench.py .preview/patch-preflight --preflight
python -X utf8 research/harness/patches/bench.py .preview/new-patch-run
```

Specify a not-yet-existing output directory for any new model run.

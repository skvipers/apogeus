> **English companion translation.** The canonical preregistered protocol in [protocol.md](protocol.md) is preserved verbatim in Russian because its SHA-256 digest is frozen in [observations.jsonl](observations.jsonl) and [neon.jsonl](neon.jsonl) and verified at runtime by [neon.py](neon.py).

# Feedback When Fixing a Regression

Preregistered hypotheses. (1) Exact output from a failing test increases the fraction of fully fixed tasks compared to a generic failure notice. (2) The gap between models may change with the form of feedback.

Factors are `gpt-6-luna` and `gpt-6.2-astra`, and general vs. specific test output. Both models run through Codex app-server at `low` reasoning effort with a 60-second limit per call. Each of the four cells contains 12 paired tasks. The unit of measurement is one task, not an assertion within it. Feedback is considered helpful in this pilot when there is a positive difference in the number of tasks passing all held-out checks. The interaction effect is the difference in these gains across models.

Each task reduces a versioned Apogeus scenario to choosing one of four local fixes. These are constructed variants derived from existing tests and functions at `dc78fb3`; they are not twelve reconstructed historical patches. Every chosen rule is executed by prewritten local grading code. Models return only JSON with option letters. Each label is assigned pseudorandomly yet reproducibly using SHA-256 of the task ID and option description. The task list and test mappings live in [fixtures](cases.py).

On turn 1, each model receives a single batch of 12 tasks identical across both feedback arms. The result of this turn is copied into both branches. For tasks failing the diagnostic suite, one retry is permitted. In both arms, the retry starts in a fresh session with the same task description, menu, the model's prior choice, and a failure notice. In the specific arm, only the first failing diagnostic example is added, with its input, expected output, and actual output. Held-out inputs never appear in prompts. Arm order is general/specific for Luna and the reverse for Astra. Answers that already passed diagnostic checks are locked in.

An independent deterministic evaluator compares the selected strategy against the real Apogeus function on separate held-out values. Passing requires all outputs for the task to match. An unrecognized selection counts as an error. Both checks have a single common winner per task. The pilot is blind with respect to the answer key, held-out inputs, and the other arm's reply. The task author knew the reference implementation. The score here measures selection from prepared fixes; one ambiguous task equals roughly 8.3 percentage points. Batch execution and the shared first attempt provide paired control, not independent replicates per task.

Reproduce with a new output file from the repository root:

```powershell
python research/harness/repair/pilot.py research/harness/repair/repeat.jsonl
```

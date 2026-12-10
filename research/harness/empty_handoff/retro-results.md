# Astra Handoff After a Historical Empty Luna Turn

On three restored tasks, **Astra passed 3/3 patches while a Luna retry passed 1/3**. These are all three empty first turns by Luna from the earlier pilot, selected after the outcome was already known. In a separate series on three new tasks, there were 0/6 empty turns. These series cannot determine how frequently the handoff route triggers or its expected gain on an arbitrary next task. [New tasks](results.md) · [Retrospective protocol (frozen Russian, SHA-256 verified)](retrospective.md) · [English translation](retrospective.en.md)

| Restored Task | Original Condition | Luna Retry | Astra Handoff |
|---|---|---|---|
| JSONL log rotation | With skill | 3/6 behavioral checks and 6/6 regressions | 6/6 and 6/6 |
| Postcard themes | With skill | 4/5 and 2/2 | 5/5 and 2/2 |
| Response directness in style settings | Plain | 4/4 and 6/6 | 4/4 and 6/6 |

All six second turns delivered real single-file patches. Reading the target source file was confirmed from tool telemetry for all six runs. Reading the full skill file was confirmed in both Astra sessions, whereas no such confirmation appeared in the two corresponding Luna sessions. Both paired divergences in Astra's favor occurred specifically on the skill tasks. This sample cannot separate the effect of the model from how its runner interacted with the instructions. [Grades, telemetry, and access evidence](retro-01/graded.json)

On a postcard containing only a theme marker, Luna rendered the marker as body content. On log rotation, its patch failed the checks for the archive chain, a locked archive file, and the size-limit setting. In an additional test locking the **active** file, both implementations preserved records during the lock and accepted the next write after release, while Astra preserved the complete valid set of archived records after recovery. [Snapshots and primary acceptance](retro-01/graded.json)

| Calls | Input, Including Cache | Cached Portion | Output | Model Time, s |
|---|---:|---:|---:|---:|
| Three shared historical Luna first turns | 175,766 | 153,984 | 1,384 | 57.95 |
| Three new Luna second turns | 648,761 | 537,344 | 6,058 | 171.09 |
| Three new Astra second turns | 401,895 | 349,952 | 4,114 | 195.78 |
| Full Luna → Luna policy | 824,527 | 691,328 | 7,442 | 229.05 |
| Full Luna → Astra policy | 577,661 | 503,936 | 5,498 | 253.73 |

Across the three second turns, Astra used 246,866 fewer input tokens while taking 24.69 s longer in total model time. Both full policies in the table include the same shared first turns. In actual experiment spend, the three historical and six new calls together used 1,226,422 input tokens (1,041,280 cached) and 11,556 output tokens. Monetary charges are unknown. [Machine-readable per-pair totals](retro-01/summary.json)

Source files and skills were restored from historical revisions. Tree hashes and the exact original second-turn prompt containing the no-patch report were verified for both branches. Old processes, their caches, OS state, and temporary files were not preserved. Each model ran in a fresh separate session inside an independent copy at the same absolute path. Acceptance checks separately applied each reviewed patch to a fresh base archive. [Reproduction script](retro.py) · [Frozen inputs](retro-01/freeze.json) · [Patches and logs](retro-01)

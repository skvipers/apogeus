# Luna Retry vs. Astra Handoff After an Empty Turn

Luna delivered a single-file patch on all six first turns. Every session confirmed access to its working directory by reading a unique marker. There were **0 out of 6** empty turns, so the paired-comparison trigger never fired. This run cannot determine which model performs better on a second turn. The six-attempt cap and this stopping rule were fixed before inference. [Protocol (frozen Russian, SHA-256 verified)](protocol.md) · [Protocol (English translation)](protocol.en.md) · [Frozen inputs and red/green](run-01/freeze.json)

| Historical Task | Single-File Patches | Accepted by Initial Grader | Model Time Across Two Runs, s |
|---|---:|---:|---:|
| Reply preview in history and SQLite event | 2/2 | 2/2 | 28.55 and 26.67 |
| Theme exchange via JSON file | 2/2 | 1/2 | 45.31 and 43.59 |
| Morning briefing date and issue number | 2/2 | 2/2 | 29.80 and 108.64 |

The prespecified acceptance result is **5/6**. Two tests in the first theme-exchange attempt rejected the file because they expected a tuple from a stubbed SDK method, whereas the candidate instantiated the standard `FileText` object directly. To investigate the discrepancy, we separately replayed the integration test from the historical release via `ChannelApp`. Both patches exported the JSON file and imported a copy while preserving the active theme. The same test failed on the base version and passed on the historical fixed version. This is an additional check of that specific feature performed after inspecting the patches. [Initial grades and usage](run-01/graded.json) · [Integration audit](run-01/theme-release-audit.json)

The six first turns took **282.56 s of total model time** with two concurrent trajectories, median 36.70 s. Independent grading took another 12.44 s. According to CLI telemetry, input totaled **1,352,012 tokens**, including **1,194,880 cached** (88.4%), and output totaled **9,850**. Second turns accounted for zero calls. Monetary cost is absent from telemetry. [Summary and resource usage](run-01/summary.json)

Each task ran twice on an archive of the revision prior to the historical change. The model received an open prompt and an absolute directory path, without hidden test contents. Before running, the hidden suites passed 1/4, 2/4, and 1/3 test methods on the base sources, then 4/4, 4/4, and 3/3 after replacing only the target file with its historical fixed version. Each candidate was graded after diff review in a fresh archive. Raw turn logs and the patches themselves live in the numbered folders. [Cases](cases.py) · [Runner](study.py) · [Six-turn artifacts](run-01)

After completing this series, both policies were separately evaluated on three restored working states from the earlier pilot where the first turn had genuinely remained empty. [Retrospective paired comparison](retro-results.md)

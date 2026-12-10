# Repeated Reads in the Live Apogeus Harness

December 4, 2026. One paired comparison per scenario and model, eight live final answers. Three reads of a single 2,400-character synthetic document were executed through `Assistant._complete_with_tools`. A scripted provider issued only the tool calls. On the fourth request in a fresh session, the connected model extracted the revision identifier for each round. In variant B the tool is declared `read_only=True`; in variant A it uses the default `False`. Reasoning effort: `low`. Ground truth and run order were recorded before the first request in the [raw results](live_core.jsonl).

| Model | Revision Sequence | Total Input A → B, tokens | Exact Revisions A / B |
| --- | --- | ---: | ---: |
| gpt-6.2-astra | A → A → A | 16,130 → 14,472 (−10.28%) | 3/3 and 3/3 |
| gpt-6.2-astra | A → B → A | 16,137 → 16,137 | 3/3 and 3/3 |
| gemini-4-neon | A → A → A | 13,312 → 10,996 (−17.40%) | 3/3 and 3/3 |
| gemini-4-neon | A → B → A | 13,313 → 13,314 | 3/3 and 3/3 |

For the stable document, the combined length of the `system` and `prompt` strings dropped from 16,036 to 8,678 UTF-8 bytes. For the document reverting to its initial version, both final prompts had the exact same SHA-256. In the final pair, Neon's counters nevertheless differed by one token for an unknown reason.

For Astra, total input is the `inputTokens` field, which includes cached tokens. For Neon, total input is computed as `totalTokens − outputTokens`. Across all four ACP responses, that equals `inputTokens + cachedReadTokens`, with cache write count equal to zero. On unchanged data, Neon reported 6,374 fresh and 6,938 cached tokens in A, versus 2,804 and 8,192 in B. Monetary cost was not measured here.

To reproduce, use the prepared homes `.preview/astra-neon` and `.preview/neon-direct` or pass paths via `--astra-home` and `--neon-home`. The output file must be new.

```powershell
python research/harness/context/live_core.py research/harness/context/repeat.jsonl
```

This scenario tests extracting specific revisions from the final context. The frequency of repeated reads and model tool selection require separate observation. The historical prototype and its byte measurements in this folder correspond to the loop implementation at commit `dc78fb3`.

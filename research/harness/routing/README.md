# Tool Search and Model Selection

Run from the repository root to a new output file:

```powershell
python research/harness/routing/benchmark.py results-new.json
```

The script creates fresh temporary instance homes on each run. [Run results](results.json) contain the expected tools, search output for each query, the actual sequence of model calls, and SHA-256 digests of the source files.

## Compact Catalog

In a standard `App` configuration with `Echo`, 24 tools were registered. For 20 Russian queries, the required signature and a short alternative search query were specified in advance. In automatic selection of up to six signatures, the required tool appeared in 19 cases. On topical queries, `tool_search` returned it in 20 out of 20 cases. The full listing `tool_search *` contained all 24 names. The paraphrases were authored by the experimenter; a model's ability to invent a suitable search query on its own was not measured here.

The full tools section occupied 4,713 characters (7,772 UTF-8 bytes). The median compact section size was 2,788 characters (4,762.5 bytes). Both measurements include the shared protocol text. The rest of the prompt and provider token counts are excluded from this measurement.

The single miss occurred on the original Russian query «Когда в нашей переписке всплывало слово „компас“?» ("When did the word 'compass' come up in our chat?"). Ranking surfaced the `reminders` signature. The query «найти в истории разговора» ("search conversation history") returned `history_find`. The name of that tool also appears in the shared rules of both catalog forms.

## Escalation on Repeated Result

Eight synthetic scenarios ran through the real Apogeus loop and connection registry, with deterministic replies from two providers. Exact final answer and call counts were checked. The names `small` and `senior` denote two pre-scripted reply sequences.

| Route | Exact Answer | `small` Calls | `senior` Calls | Tool Reads |
| --- | ---: | ---: | ---: | ---: |
| `small` only | 4/8 | 23 | 0 | 18 |
| `senior` only | 8/8 | 0 | 19 | 12 |
| Escalate to `senior` on repeat | 5/8 | 20 | 2 | 17 |

Two identical consecutive reads triggered escalation. When either the read result or its argument changed, the dialog stayed on the initial connection. Reordering two identical calls within a batch was enough to prevent escalation from firing. If `senior` requested additional data, the next reply fell back to `small`. A direct wrong answer without tool calls does not trigger the escalation condition.

The number of exact answers is determined by the scripted scenarios. Transfer to live models, cost, and latency must be measured separately.

## Re-acceptance After Fixes

The same script and the same examples were rerun after updating the `history_find` description, adding `skill_search`, and fixing the escalation logic. The registry held 25 tools. Automatic selection surfaced the required signature in 20/20 cases. The median compact section was 2,788 characters versus 4,800 characters for the full section. The tool wording was refined after analyzing the single miss. The original pilot score remains **19/20**, while the rerun confirmed the fix on the same set. [Re-acceptance](final.json)

The updated escalation route achieved 7/8 exact answers with 17 `small` calls, 4 `senior` calls, and 15 reads. Batches with reordered calls triggered escalation. After requesting additional data, `senior` received the read result and produced the final answer. The only remaining failure was a confident wrong answer before the first tool call. Both fixed-model modes reproduced their original results.

# Gemini 4 Neon on the Frozen Repair Suite

Across twelve held-out Apogeus scenarios, Neon chose the correct fix **8/12** times on the first attempt and **12/12** times after retry in each arm. For all four initial misses, general and specific diagnostics led to the same selection. Case IDs 05, 06, 08, and 09 correspond to long-message splitting, store counter recovery, stale-note checking, and failure classification.

| Session | Tasks in Batch | Time, s | Total Input With Cache, tokens |
| --- | ---: | ---: | ---: |
| First attempt | 12 | 22.14 | 10,933 |
| Retry with specific diagnostics | 4 | 16.14 | 9,941 |
| Retry with general diagnostics | 4 | 14.91 | 9,835 |

Three fresh ACP sessions on the target connection confirmed model `gemini-4-neon` and `thought_level=low`. Total input is calculated as `totalTokens − outputTokens`. The `low` level corresponds to each provider's own reasoning setting.

Fixture and grading-rule hashes matched the initial pilot, and the first prompt text matched byte-for-byte. This additional model was evaluated after the initial experiment. Paired counts describe all three models on this suite, while estimating stability requires repeating on new tasks. [Original protocol (frozen Russian, SHA-256 verified)](protocol.md) · [English translation](protocol.en.md) · [Luna and Astra comparison](results.md) · [Three Neon responses and results](neon.jsonl)

The reproduction command uses the test connection `.preview/neon-direct`. Another configured test home can be passed via `--home`. Each run requires a new output file.

```powershell
python research/harness/repair/neon.py research/harness/repair/neon-repeat.jsonl
```

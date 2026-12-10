# Repeated Reads in the Dialog Loop

Protocol written before the run. Hypothesis H1: matching exact tool name, arguments, and result text can reduce the cumulative input size in the dialog loop while preserving the number of executions and all distinct information.

**Comparison pair.** A uses the existing `Assistant._complete_with_tools` and `_run_tools`. B executes the exact same tools and changes only how repeated results are represented. Text matching the latest read for the same key is replaced by a reference to the preserved full read with its round and call index. The reference is applied only to an explicitly marked read tool when it is shorter than the body; short, truncated, and error responses are preserved in full. The core's repetition hint is kept in both variants.

**Fixed scenarios.** All pairs have three tool rounds and four provider inputs. A scripted provider requests the exact same actions regardless of input. Long results are 2,400 characters. The system message includes the current `TOOLS_PROTOCOL`. The home directory is empty; files and data are synthetic.

| Trajectory | Reads across three rounds |
| --- | --- |
| stable | One key, one long text three times |
| unique | Three different keys, even though their contents are identical |
| changed | One key, three consecutive versions A → B → A |
| mixed | Two keys in each round. The first is always identical. The second changes in round two and repeats in round three |
| short | One key, short response "OK" three times |
| truncated | One key, three source texts of equal length differing beyond the registry's result-truncation threshold |
| error | One key, three identical long error diagnostics |

**Metrics and criteria.** The primary metric is the sum of UTF-8 bytes of the `system` and `prompt` strings across all four inputs. Secondary metrics are per-turn sizes, actual tool execution counts, trace entries, and replacements. H1 passes on this suite if the sum is strictly smaller in `stable` and `mixed`, identical in all control cases, both sides executed the same calls with identical outputs, and every message in A can be reconstructed verbatim from B by expanding references. Checks are automated. A single deterministic run suffices for the byte count; rerunning checks reproducibility.

This benchmark measures transported text prior to provider-specific protocol serialization. It does not measure tokens, price, latency, or model answer quality. Scenario proportions are chosen by the researcher; their average is not a forecast for user traffic.

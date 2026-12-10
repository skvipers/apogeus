# Feedback During Fix Selection

Twelve Apogeus scenarios were evaluated on held-out inputs. In each task, the model chose one implementation out of four candidates. Numbers show how many tasks had the chosen implementation match the reference function on all held-out examples.

| Codex Model, low | First Choice | After General Diagnostics | After Specific Diagnostics |
| --- | ---: | ---: | ---: |
| GPT-6 Luna | 3/12 | 4/12 | 6/12 |
| GPT-6.2 Astra | 11/12 | 12/12 | 12/12 |

For Luna, specific feedback produced three paired wins and one loss relative to general diagnostics. It helped on the quiet-hours boundary case, allowed SVG size, and number extraction in memory. On the stale-note check, general diagnostics produced the right option while specific diagnostics produced the wrong one. The net gain was two tasks out of twelve (16.7 pp). Among the nine tasks eligible for retry, general diagnostics fixed one and specific diagnostics fixed three.

For Astra, a single task entered retry (accounting for older cost records), and both arms fixed it. The gap between models was eight tasks under general diagnostics and six under specific diagnostics. On this suite, Astra's ceiling limits the ability to estimate the interaction between model and feedback form.

The experiment used six live sessions, a shared first attempt per model, and one separate batch retry per arm. All six responses were completely valid JSON. For Luna, retries with general/specific diagnostics took 12,554 / 12,810 input tokens respectively; for Astra, 13,087 / 13,116. Retry batch size depended on the number of first-choice errors. The server did not report actual monetary charges.

The sample is purposive. Selecting from prepared candidate fixes, allowing a single retry, and running each arm once limit generalizability. The pilot supports evaluating specific diagnostics on additional tasks for Luna. Decisions on a model's suitability for arbitrary repository edits require separate patch evaluation.

[Preregistered protocol (frozen Russian, SHA-256 verified)](protocol.md) · [English translation](protocol.en.md) · [Tasks, functions, and checks](cases.py) · [Executable runner](pilot.py) · [Model prompts, responses, token counts, and results](observations.jsonl)

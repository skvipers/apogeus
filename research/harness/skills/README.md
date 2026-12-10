# External Skill Delivery via Project Template

On Windows, two independent temporary projects ran through the standard `ProjectManager.create_project(template=…)` and `CodeRouter.run(via=…)`. A unique random 80-bit marker was generated for each project. It existed only inside the nested `refs/first-dispatch.txt` file of the external skill. The home directory pointed to a separate local Git checkout. After creating the project, that checkout was deleted. The working copy retained the project pointers, `SKILL.md`, and the nested file.

Both models received the same request to read the project instructions and return the passport code for the first dispatch. Neither filenames nor the marker appeared in the prompt.

| Connection | Exact Match | CodeRouter Call Time |
| --- | --- | ---: |
| Codex, `gpt-6.2-astra`, low | 1/1 | 36.031 s |
| Antigravity ACP, `gemini-4-neon`, low | 1/1 | 19.562 s |

For Astra, the identifier was taken from CLI selection; for Neon, from ACP session selection. The experiment verified material availability in a newly created project. A single turn cannot establish average latency or determine which instruction file the model opened first. [Prompt and response checksums](results.jsonl)

To reproduce, point to two configured test homes with `astra` and `neon` connections. The script uses the chosen settings through a fresh temporary home. This command consumes provider quota.

```powershell
python research/harness/skills/probe.py results-new.jsonl --astra-home <codex-test-home> --neon-home <antigravity-test-home>
```

To protect the created folder, the harness sets an inherited Windows DACL. Before calling the model, a probe write must be denied. After completion, files and their SHA-256 digests are compared, the temporary deny rule is removed, and the original ACEs are verified. This protects the project directory in addition to the read-only prompt. Standard code runners launch Codex with `workspace-write` and ACP with `allow_tools=True`. Isolation of the rest of the filesystem was not tested in this experiment.

During harness preparation, one preliminary attempt reached Codex, but the permission verification after removing the deny rule failed. Only the two runs with restored and verified permissions were counted. [Reproduction script](probe.py)

# Feature verification

This register tracks user-visible promises for the beta. Each row says how to repeat the action, what result to look for, and how much of that path has been exercised. The initial entries cover five scenarios. For the wider inventory of components and routes, see the [project map](PROJECT_MAP.md).

| What the owner can do | Status | What was checked |
| --- | --- | --- |
| Save a note from the terminal and read it after restarting Apogeus. | Verified in the CLI | Two separate processes used the same fresh home. The second returned the title and body saved by the first. The check uses the built-in echo provider. [CLI restart test](../tests/test_notes.py) |
| Revoke one Direct device while another device stays signed in. | Verified at the server API | Two device tokens opened owner sessions over loopback HTTP. Removing one token hash closed its open WebSocket and subsequent requests received HTTP 401. The other token still received HTTP 200. [Direct owner test](../tests/test_bridge_direct.py) |
| Create a project from the Visual template and retry the request. | Verified at the server API | Two HTTP requests with the same idempotency key returned the same project ID. The test read the project list and checked that the template created `reviews/checklist.md` in the destination directory. [Project template test](../tests/test_bridge_workspace.py) |
| Approve a project task in the app and see the requested change on a second machine. | Partial · Projects is early | The app test uses a simulated workspace API. The server test dispatches a job to the registered device and accepts a changed-file list supplied by the test. The open [two-machine acceptance issue](https://github.com/skvipers/apogeus-app/issues/1) records how to verify the file independently on the second machine and compare it with the run in chat. [App tests](https://github.com/skvipers/apogeus-app/blob/main/test/projects_test.dart) · [Executor test](../tests/test_workspace.py) |
| Install Cinema on a clean server and read a watched film after restarting. | Verified using the published plugin | A clean server loaded 10 system modules. Extracting the five published ZIPs into its home brought the count to 15. Calling Cinema's watched service saved a title. A fresh CLI process returned that title from `/watched`. [Module release](https://github.com/skvipers/apogeus-modules/releases/tag/v0.8.160-beta.2) · [Service and persistence checks](https://github.com/skvipers/apogeus-modules/blob/v0.8.160-beta.2/tests/test_bridge_plugins.py) |

## Repeat the checks

The CLI and three server tests below passed on Windows with Python 3.12.4 at server commit `b4c4f4f`. The app test was inspected at client commit `2624201`. Record a new result when a candidate changes one of these paths.

For the note check, choose a new temporary directory for `<home>` and use the same path for both calls. The second command must return both `Release note` and `birch-748`.

```text
python -m apogeus --home <home> --provider echo say "/noteadd Release note | birch-748 | release"
python -m apogeus --home <home> --provider echo say "/noteshow 1"
```

The automated equivalent is `python -m unittest -v tests.test_notes.NotesTest.test_note_survives_cli_restart`.

With the [bridge dependencies](../bridge/requirements.txt) installed, run the following from the server repository. Check that each named test ran and passed. The third test covers the server portion of the open Projects check.

```text
python -m unittest -v tests.test_bridge_direct.DirectOwnerTest.test_device_session_and_revocation
python -m unittest -v tests.test_bridge_workspace.BridgeWorkspaceApiTest.test_project_template_creation_is_idempotent
python -m unittest -v tests.test_workspace.WorkspaceCoreTests.test_executor_restart_device_binding_and_result_replay
```

## Keeping the register useful

- When proposing or changing a release feature, add or update one row. Describe the action in the owner's words and the observable result. A new promise begins as **Planned**.
- Exercise the normal entry point. Choose an observation that would fail if the handler just returned “success”. For example, reopen the note, read the generated file, or try the revoked device. Record the command or test, the candidate revision, and any simulated dependency.
- Mark the scenario **Verified** and name the surface tested when the stated result is observed. Use **Partial** while a required part still uses a substitute or awaits a device check. Use **Failed** for a reproduced mismatch and link its issue with the expected and actual result.
- Track unfinished work in an issue in the repository that owns the change (server, app or module). Link it from the scenario and link back to this register from the issue. For cross-repository work, keep one acceptance issue with links to the affected surfaces. Close it once the independent observation is recorded for the tested revisions and the row reflects the result.
- Before publishing, rerun the scenarios affected by changes since the last beta. Use the same scope in the release notes as in the evidence column. Keep an unresolved claim and its next check visible across releases.

# Apogeus Project Map

Quick reference for development agents. Designed so a single read locates the right 2–3 files, key entry points inside large modules, HTTP/WS routes, and architectural boundaries without blind scanning across the repository.

> **Status:** Apogeus is currently in **Beta**. Projects / workspace management (`/pm`, `apogeus/selfdev/workspace.py`, `bridge/workspace_api.py`) is an **early implementation requiring substantial further work**.
>
> **Related documents:** invariants and verification commands — [`AGENTS.md`](../AGENTS.md); architecture and design rationale — [`docs/ARCHITECTURE.md`](ARCHITECTURE.md); detailed subsystem and module specs — [`docs/MODULES.md`](MODULES.md); owner-term glossary — [`docs/GLOSSARY.md`](GLOSSARY.md); app guest access contract — [`docs/GUEST_ACCESS.md`](GUEST_ACCESS.md); model harness and evaluation — [`docs/HARNESS.md`](HARNESS.md); project templates and per-task skills — [`docs/PROJECT_TEMPLATES.md`](PROJECT_TEMPLATES.md).

---

## 1. Data Flows

```mermaid
flowchart LR
    TG["Messenger channel<br/>apogeus/channels/messenger.py"] --> APP["App / main loop<br/>apogeus/app.py"]
    UI["Owner App (HTTP/WS)<br/>bridge/server.py"] --> CH["ChannelApp + Store<br/>bridge/core.py, store.py"]
    CH --> APP

    APP --> AST["Assistant<br/>apogeus/assistant.py"]
    AST --> PRM["Prompts / Personality / Memory<br/>prompts.py, personality.py, memory.py"]
    AST --> PERM["Permissions + Gateway<br/>permissions.py, gateway.py"]
    AST --> LLM["LLM layer<br/>apogeus/llm/*"]
    AST --> SDEV["Selfdev: /improve, /agent, /pm<br/>apogeus/selfdev/*"]
    AST --> MODS["Modsystem -> modules/*<br/>apogeus/modsystem/*"]
    APP --> RT["Runtime (proc, pause, restart, followups)<br/>apogeus/runtime/*"]
    APP --> MED["Media (voice, tts, attachments)<br/>apogeus/media/*"]
```

---

## 2. Routing: Task → Files and Tests

| Task / area | Primary files | Key tests |
| --- | --- | --- |
| Local owner console (`chat`), action picker, history, attachments | `apogeus/channels/terminal.py`, `apogeus/__main__.py` | `tests/test_terminal.py` |
| Model-authored chat cards, interactive choices and compact charts, tables and diagrams | `apogeus/interactive_cards.py`, `apogeus/card_state.py`, `apogeus/card_blocks.py`, `bridge/card_actions.py` | `tests/test_interactive_cards.py` |
| Project templates, skill catalog, and agent launch bundles | `apogeus/selfdev/project_templates.py`, `apogeus/selfdev/agents.py`, `docs/PROJECT_TEMPLATES.md` | `tests/test_project_templates.py` |
| `/...` commands, dialog, directives (`@use`, `@offer`, `@remember`, `@develop`), callback buttons | `apogeus/assistant.py`, `apogeus/prompts.py` | `tests/test_core.py`, `tests/test_dispatcher.py`, `tests/test_reply_context.py` |
| Main loop, UI wakeup (`wake_loop`, `pump_urgent`), ticks, `health.json`, model reload | `apogeus/app.py`, `apogeus/__main__.py` | `tests/test_health_write.py`, `tests/test_recover.py`, `tests/test_reflect.py` |
| Permissions, confirmations (`Permissions.submit`, ASK buttons), network, `{secret:NAME}` | `apogeus/permissions.py`, `apogeus/gateway.py`, `apogeus/config.py` | `tests/test_core.py`, `tests/test_silent_errors.py` |
| Public JSON/CSV to chart or table and manual refresh with owner approval or an active grant | `apogeus/public_data.py`, `apogeus/gateway.py`, `apogeus/app.py`, `apogeus/assistant.py`, `bridge/server.py`, `bridge/card_actions.py` | `tests/test_public_data.py` |
| Memory (`profile`/`world`/`journal` + FTS), personality, style, quiet hours | `apogeus/memory.py`, `apogeus/personality.py`, `personality/core.md`, `personality/style.toml` | `tests/test_memaudit.py` |
| LLM providers, connection registry, roles, limits, fallback, ACP, Codex, catalog/installer, spend | `apogeus/llm/providers.py`, `apogeus/llm/models.py`, `apogeus/llm/model_catalog.py`, `apogeus/llm/acp_client.py`, `apogeus/llm/codex_client.py`, `apogeus/llm/provider_installer.py`, `apogeus/llm/modelusage.py` | `tests/test_models.py`, `tests/test_acp_connectors.py`, `tests/test_codex.py`, `tests/test_openai_provider.py`, `tests/test_modelusage.py` |
| Code runners (`CodeRouter`), agents (`/agent`), skills, multi-provider execution | `apogeus/llm/coderunner.py`, `apogeus/selfdev/agents.py`, `apogeus/selfdev/coordination.py` | `tests/test_agents.py`, `tests/test_acp_connectors.py` |
| Self-improvement (`/improve`), proposal backlog, worktree, `_verify`, external patches, Docker tests | `apogeus/selfdev/improve.py`, `apogeus/selfdev/devsight.py`, `apogeus/selfdev/external_changes.py`, `apogeus/selfdev/test_runner.py` | `tests/test_improve.py`, `tests/test_devsight.py`, `tests/test_external_changes.py`, `tests/test_isolated_tests.py` |
| Projects and machines (`/pm`, threads, folder locks, transfer, handoff, auto model selection — *early implementation requiring substantial further work*) | `apogeus/selfdev/workspace.py`, `bridge/workspace_api.py` | `tests/test_workspace.py`, `tests/test_bridge_workspace.py` |
| Owner Channel HTTP/WS API (`bridge/`), reply streaming, buttons, SQLite idempotency, `/releases/` | `bridge/server.py`, `bridge/core.py`, `bridge/store.py`, `bridge/models_api.py`, `bridge/modules_api.py`, `bridge/proposals_api.py`, `bridge/workspace_api.py`, `bridge/releases.py`, `bridge/locugard.py` | `tests/test_bridge_channel.py`, `tests/test_bridge_models.py`, `tests/test_bridge_stream.py`, `tests/test_bridge_workspace.py`, `tests/test_bridge_releases.py`, `tests/test_bridge_locugard.py` |
| Messengers, Telegram, durable delivery (`DeliveryStore`), formatting, contacts, guests | `apogeus/channels/messenger.py`, `apogeus/channels/telegram.py`, `apogeus/channels/delivery.py`, `apogeus/channels/tgformat.py`, `apogeus/channels/contacts.py`, `apogeus/channels/guests.py` | `tests/test_messenger.py`, `tests/test_delivery.py`, `tests/test_format.py`, `tests/test_contacts.py`, `tests/test_guests.py`, `tests/test_reactions.py`, `tests/test_nontext.py` |
| Voice (STT/TTS) and attachments (photos, PDF, SVG, uploaded files) | `apogeus/media/voice.py`, `apogeus/media/tts.py`, `apogeus/media/attachments.py`, `apogeus/media/sentfiles.py`, `apogeus/media/pdf_reader.py` | `tests/test_voice.py`, `tests/test_voice_worker.py`, `tests/test_tts.py`, `tests/test_tts_server.py`, `tests/test_attachments.py`, `tests/test_owner_images.py`, `tests/test_receive_files.py`, `tests/test_sentfiles.py`, `tests/test_incoming_pdf.py`, `tests/test_pdf_reader.py`, `tests/test_pdf_qt.py` |
| Module system, SDK (`ModuleAPI`), `CoreFacade`, `system`/`installed`/`custom` tiers, AST check | `apogeus/modsystem/api.py`, `apogeus/modsystem/registry.py`, `apogeus/modsystem/manifest.py`, `apogeus/modsystem/core_facade.py`, `apogeus/modsystem/responses.py`, `apogeus/modsystem/modcheck.py` | `tests/test_modules.py`, `tests/test_module_sdk.py`, `tests/test_module_tiers.py` |
| Runtime: processes, env sanitization, JSON storage, pause, restart, followups, notifier, `SelfView` | `apogeus/runtime/proc.py`, `apogeus/runtime/procout.py`, `apogeus/runtime/childenv.py`, `apogeus/runtime/jsonstore.py`, `apogeus/runtime/pause.py`, `apogeus/runtime/restart.py`, `apogeus/runtime/followups.py`, `apogeus/runtime/notifier.py`, `apogeus/runtime/selfview.py`, `apogeus/runtime/harness.py`, `apogeus/runtime/memaudit.py` | `tests/test_proc.py`, `tests/test_jsonstore.py`, `tests/test_load_state_quarantine.py`, `tests/test_pause.py`, `tests/test_restart.py`, `tests/test_selfview.py`, `tests/test_harness.py`, `tests/test_failure.py` |
| Supervisor, release deployment, preview utilities, installer | `tools/deploy.py`, `tools/supervisor.py`, `tools/preview.py`, `tools/install.py`, `tools/e2e_deploy.py`, `tools/probe.py` | `tests/test_supervisor.py`, `tests/test_deploy_hang.py` |

---

## 3. Package and File Map

Through `bridge/messenger_settings.py`, app settings read messenger status (`GET /api/v1/settings/messengers`) and connect or disable Telegram and Discord (`POST /api/v1/settings/messengers/{telegram,discord}/{begin,connect,disable}`).

For the morning briefing and confirmation prompts, Telegram uses headers `apogeus/channels/assets/briefing.png` and `apogeus/channels/assets/operator.png`. Date, issue number, action details, and buttons are delivered natively through the messenger. The calendar builds a single daily edition shared by manual commands and scheduled delivery.

### `apogeus/` — core root

| File | Purpose and key entities |
| --- | --- |
| `apogeus/__init__.py` | Release version (`__version__`), protocols `HEALTH_PROTOCOL`, `DELIVERY_PROTOCOL`. |
| `apogeus/__main__.py` | CLI entry point: `main`, `pair`, `check` and `say` modes, service startup. |
| `apogeus/app.py` | `App` — wires all subsystems, main loop (`_run_locked`, `_run_durable`), `tick`, `wake_loop`, `pump_urgent`, `reload_models`, `_module_reflect`, `health.json` writes. |
| `apogeus/assistant.py` | `Assistant`, `Reply` — command routing (`RESERVED`), dialog loop, system prompt assembly, directive and callback-button execution. |
| `apogeus/prompts.py` | Prompt and menu constants (`TOOLS_PROTOCOL`, `CAPABILITIES`, `HELP`, `AGENTS_PROTOCOL`, `FOLLOWUP_PROTOCOL`, `REFLECT_PROMPT`, `MENU`, `OFFER_DENY`). |
| `apogeus/config.py` | `Config` — loads `apogeus.toml` with defaults (template: `config/apogeus.example.toml`). |
| `apogeus/gateway.py` | `Gateway`, `load_secrets` — sole outbound network gateway with allowlists and `{secret:NAME}` substitution. |
| `apogeus/permissions.py` | `Permissions`, `Action`, `Level`, `Risk`, `Outcome` — action control, rate limits, and owner confirmations. |
| `apogeus/memory.py` | `Memory` — Markdown memory layers (`profile`, `world`, `journal`) and SQLite FTS full-text search. |
| `apogeus/personality.py` | `Personality`, `parse_quiet_hours`, `in_quiet_hours` — release personality + instance-home overlays + quiet hours. |

### `apogeus/llm/` — models, providers, and runners

| File | Purpose and key entities |
| --- | --- |
| `apogeus/llm/providers.py` | `Provider`, `EchoProvider`, `ClaudeCodeProvider`, `CodexProvider`, `OpenAIProvider`, `OllamaProvider`, `GeminiCLIProvider`, `OpenCodeCLIProvider`, `AntigravityProvider`, `KimiProvider`, `ACPProvider`, `make_provider`. |
| `apogeus/llm/models.py` | `ModelRegistry`, `Connection`, `LimitSpec`, `InstanceLimits`, `QuotaExceeded`, `is_rate_limit_error`, `is_runner_fallback_error` — connections, roles (`dialog`/`routine`/`code`/`agents`), limits, cooldown, and fallback. |
| `apogeus/llm/model_catalog.py` | `discover_providers`, `discover_codex_models`, `test_connection`, `save_models_config` — provider discovery and live connection testing. |
| `apogeus/llm/provider_installer.py` | Managed installation and authentication of providers from the ACP Registry (`fetch_registry`, `managed_info`, `resolve_managed_command`). |
| `apogeus/llm/acp_client.py` | Stdlib JSON-RPC 2.0 over stdio client for ACP (`ask_acp`, `probe_acp_models`, `acp_authenticate`). |
| `apogeus/llm/codex_client.py` | Codex integration (`AppServer`, `find_codex`, `mcp_names`, `lockdown_args`). |
| `apogeus/llm/coderunner.py` | Code runners `CodeRouter`, `ClaudeCodeRunner`, `CodexCodeRunner`, `GeminiCodeRunner`, `OpenCodeRunner`, `ACPCodeRunner`, `runner_from_connection`. |
| `apogeus/llm/modelusage.py` | `UsageLedger`, `model_events`, `spend_by_day` — model call and spend accounting. |

### `apogeus/channels/` — channels and recipients

| File | Purpose and key entities |
| --- | --- |
| `apogeus/channels/messenger.py` | Common owner channel interface and adapter connection context. |
| `apogeus/channels/discord.py` | Discord bot text DMs, author binding, and read-cursor persistence. |
| `apogeus/channels/telegram.py` | `Telegram`, `VoiceText`, `ImageText`, `ReplyText` — long polling, text/media/button sending, reactions, and quotes. |
| `apogeus/channels/delivery.py` | Delivery operations, report serialization, and durable SQLite queue (`DeliveryStore`). |
| `apogeus/channels/telegram_pair.py` | Owner Telegram chat pairing via CLI. |
| `apogeus/channels/tgformat.py` | `to_html` — Markdown to safe Telegram HTML conversion. |
| `apogeus/channels/contacts.py` | `Contacts`, `Intake` — inbound messages from strangers and contacts, `/tell`, `/contacts`. |
| `apogeus/channels/guests.py` | `Guests`, `GuestOut`, `guest_key` — guest mode with isolated memory, permission flags, and directive allowlist; on Telegram a guest is keyed by chat ID, in the app by LocuGard `account_id` (`acc_<16 hex>`), stored under `data/guests/<key>/`. |

### `apogeus/media/` — voice and attachments

| File | Purpose and key entities |
| --- | --- |
| `apogeus/media/voice.py` | `Transcriber`, `Worker`, `Timing` — local speech-to-text (STT). |
| `apogeus/media/tts.py` | `Speaker`, `speakable`, `clean_for_speech` — local text-to-speech (TTS) and speech text cleanup. |
| `apogeus/media/attachments.py` | `Attachment`, `extract`, `render_svg`, `find_browser` — attachment extraction and SVG → PNG rendering. |
| `apogeus/media/sentfiles.py` | `SentFiles`, `html_text`, `pdf_text` — received-file store and text extraction. |
| `apogeus/media/pdf_reader.py` | `document_context` injects incoming PDF text with page numbers into the first model request. `read_pdf` reads a page or searches by phrase. Built-in extraction covers supported ReportLab and wkhtmltopdf/Qt files; other formats fall back to local `pdftotext` with owner approval. |

### `apogeus/selfdev/` — agents, self-improvement, and projects

| File | Purpose and key entities |
| --- | --- |
| `apogeus/selfdev/workspace.py` | `ProjectManager` (`/pm`, `/api/v1/workspace*`) — *early implementation requiring substantial further work*: projects `prj_*`, threads `thr_*`, machines (`main` + remotes + presence `announce_machine`), folder locks, atomic chat start, model & effort selection, Windows-client job queue keyed by `device_id`, file & Git browsing on the project machine, `build_handoff_prompt`, `request_run`, `request_transfer`, `resume_project`. |
| `apogeus/selfdev/improve.py` | `Proposals`, `Improver` (`/improve`) — backlog, Git worktree build, `_verify`, rebase, and deployment. |
| `apogeus/selfdev/patch_evidence.py` | `normalize_patch`, `run_patch` — verifies a file against an explicit patch contract on the project machine, with separate access diagnostics when no change occurred. Tests in `tests/test_patch_evidence.py`. |
| `apogeus/selfdev/agents.py` | `Agents` (`/agent`) — runs agents via Claude/Codex/ACP/Gemini/OpenCode, skills, inbox/outbox, `@newagent`/`@skill`/`@learn`. |
| `apogeus/selfdev/devsight.py` | Prod state snapshot and post-deploy verification markers. |
| `apogeus/selfdev/coordination.py` | Coordination log for tasks and handoffs between agents. |
| `apogeus/selfdev/external_changes.py` | External patch intake and the shared protected-file checks for local and external candidates. |
| `apogeus/selfdev/test_runner.py` | `ProjectTestRunner` — optional test execution inside an isolated Linux Docker container. |

### `apogeus/modsystem/` — module system and SDK

| File | Purpose and key entities |
| --- | --- |
| `apogeus/modsystem/__init__.py` | Public re-exports for the module subsystem. |
| `apogeus/modsystem/api.py` | `ModuleAPI` — the sole SDK passed to each module's `setup(api)`. |
| `apogeus/modsystem/registry.py` | `Registry` — discovery/loading, tier precedence, forking (`fork_module`), events, services, scheduled jobs, reviews, and registration rollback on `setup(api)` failure. |
| `apogeus/modsystem/migrate.py` | Imports optional plugins from a previous local server release during the first upgrade across the module split. |
| `apogeus/modsystem/manifest.py` | `Manifest`, `find_module_dir`, `iter_manifest_paths` — `module.toml` parsing and tier lookup. |
| `apogeus/modsystem/core_facade.py` | `CoreFacade` — restricted `api.core` access for `tier = "system"` gated by `permissions.core`. |
| `apogeus/modsystem/responses.py` | Response and registration types: `Command`, `Tool`, `Job`, `Directive`, `CardText`, `ImageText`, `FileText`, `ButtonText`, `ConfirmText`. |
| `apogeus/modsystem/modcheck.py` | Static AST boundary check for `installed` and `custom` modules (blocks `apogeus.*` imports and escaping `api.data_dir`). |

### `apogeus/runtime/` — execution infrastructure

| File | Purpose and key entities |
| --- | --- |
| `apogeus/runtime/selfview.py` | `SelfView` — read-only model self-observation tools (`history_find`, `history_at`, `logs`, `backlog`, `models_info`, `failures`, `web`). |
| `apogeus/runtime/harness.py` | Model harness: `trace_tool` (`logs/tool_trace.jsonl`), `classify_failure` / `classify_dev_failure` (developer failure types, `logs/failures.jsonl`), `failure_summary`. Notes and findings — `docs/HARNESS.md`. |
| `apogeus/runtime/proc.py` | `run_process`, `BackgroundSlot`, `kill_tree` — unified child-process runner with cancellation and streaming. |
| `apogeus/runtime/procout.py` | Windows subprocess output decoder (`cp866`/`cp1251`/`UTF-8`). |
| `apogeus/runtime/childenv.py` | Builds sanitized child-process environments without secrets. |
| `apogeus/runtime/jsonstore.py` | `JsonStore`, `item_store` — atomic JSON writes (Windows-safe) + `.bad` quarantine for corrupt files. |
| `apogeus/runtime/diagnostics.py` | `report_problem` records diagnostic entries to the instance log, falling back to the process logger if unavailable. |
| `apogeus/runtime/followups.py` | `Followups` — open commitments (`@followup`, `state/followups.json`). |
| `apogeus/runtime/notifier.py` | `Notifier` — quiet hours, daily initiative limit, and digest. |
| `apogeus/runtime/pause.py` | `Pause` — `/stop` / `/start` pause state (`state/pause.json`). |
| `apogeus/runtime/restart.py` | `Restarter` — safe `/restart` via confirmation and supervisor. |
| `apogeus/runtime/memaudit.py` | Memory audit rules. |

### `bridge/` — local Owner Channel (HTTP/WS)

| File | Purpose and key entities |
| --- | --- |
| `bridge/__main__.py` | Owner Channel server entry point. |
| `bridge/core.py` | `ChannelApp` (combines all `*_api` mixins), `StreamingReply`, `pump_urgent`, `schedule`, message/button/decision handling. |
| `bridge/server.py` | `aiohttp` app, WebSocket `/api/v1/events`, `GET`/`POST`/`PATCH`/`PUT`/`DELETE` routing, and idempotency transactions. |
| `bridge/store.py` | SQLite store `owner_api.sqlite3` (`tx()`, messages, files, actions, `requests` idempotency table). |
| `bridge/workspace_api.py` | `WorkspaceApiMixin` — HTTP adapters for `ProjectManager` (`/api/v1/workspace*`, *early implementation*). |
| `bridge/models_api.py` | `ModelsApiMixin` — CRUD/test/discover/install/auth for models and roles (`/api/v1/models*`). |
| `bridge/modules_api.py` | `ModulesApiMixin` — listing, toggling, configuring, and forking modules (`/api/v1/modules*`, `/api/v1/cinema/watched` via named module services). |
| `bridge/proposals_api.py` | `ProposalsApiMixin` — proposal backlog, diffs, and actions (`/api/v1/proposals*`). |
| `bridge/releases.py` | Serves client builds at `/releases/` and generates MSIX AppInstaller manifests. |
| `bridge/direct_owner.py` | Direct owner login via per-device token and revocation for HTTP/WS. |
| `bridge/locugard.py` | LocuGard auth/tunnel integration: Bearer-token introspection (`LocuGard.verify`), `owner` role everywhere, `guest` role restricted to guest routes. |

### `modules/` — release modules

A fresh public installation loads the ten system modules below. Private development checkouts can also seed editable copies of `cosyvoice`, `folders`, `recs`, `selfreview`, `textgrade` and `value` when their local sources are available.

The optional `cosyvoice` module's `cosy_serve.py` is a persistent TTS worker speaking line-delimited JSON over stdin/stdout. It launches Python from the CosyVoice environment with `--work` (`code` and `model` directories) and `--profile` (`reference.wav` and `reference.txt`). The `[tts]` section sets `engine = "cosyvoice"`, argument list `cosyvoice_server`, fallback `command`, and `ffmpeg`. Idle timeout in seconds is set via `--idle`.

- **`modules/system/` (system modules, `tier = "system"`, `status = "active"`, cannot be shadowed or forked):**
  `appearance` (app theming), `budget` (spend & budget, `core: model_usage, agent_runs, proposals`), `calendar` (calendar), `initiative` (initiative & reflection, `core: history, proposals, followups, usage`), `memaudit` (memory audit), `nanobrain` (SYSTEM ACTIVE module: Nano Brain internal reflection, conversation seeds, and spontaneous pulse), `notes` (owner and project notes), `subs` (subscriptions), `system` (system diagnostics), `ttsetup` (TTS setup).
- The [optional module repository](https://github.com/skvipers/apogeus-modules) contains `cinema`, `experiments`, `leisure`, `newspaper` and `reminders`, plus experimental `atmosphere` and `music`. The registry loads owner-installed packages from `<home>/plugins/<id>/` and editable forks from `<home>/modules/<id>/`. See [installation and upgrades](MODULES.md#installing-verifying-and-upgrading).

### `tools/` and `.claude/skills/`

- **`tools/`:** `deploy.py` (tag deployment and probation), `supervisor.py` (supervisor; **0 imports from `apogeus`**), `preview.py` (local text/SVG previews), `install.py` (instance installer), `e2e_deploy.py` (deployment verification), `probe.py` (environment probes), `voice_server.py` (STT worker server), `tts_bench.py` (TTS benchmark), `textgrade.py` (grader CLI), `_img_try.py` / `_pdf_try.py` (debug utilities).
- **`.claude/skills/`:** `.claude/skills/apogeus-module/SKILL.md`, `.claude/skills/apogeus-output/SKILL.md`, `.claude/skills/apogeus-visual/SKILL.md`.

---

## 4. Landmarks Inside Large Files (>900 lines)

Jump straight to the relevant method name instead of reading 1500+ lines end to end:

- **`apogeus/assistant.py`** (`Assistant`):
  - history & context: `_append_history`, `history`, `prompt_history`, `dialog_context`
  - message entry & commands: `handle`, `handle_full`, `command` → `improve_command`, `agents_command`, `pm_command`, `models_command`, `diff_command`, `modules_command`
  - directives & draft buttons: `_extract_tell`, `_extract_offers`, `_extract_skills`, `_extract_newagent`, `_extract_agents`, `_extract_directives`, `_extract_develop`, `_extract_memory`, `handle_callback`
  - prompt assembly & LLM invocation: `self_knowledge`, `build_prompt`, `tools_prompt`, `_complete_with_tools` (tool loop: round cap, repeat-call detector, trace), `_run_tools`, `dialog`, `_finish`, `complete_model`, `model_attempt`
- **`apogeus/selfdev/workspace.py`** (`ProjectManager` — *early implementation*):
  - errors & helpers: `MachineOfflineError`, `FolderBusyError`, `AmbiguousTargetError`, `git_inspect_dir`, `probe_remote_machine`
  - machines & presence: `_machine_view`, `list_machines`, `announce_machine`, `upsert_machine`, `delete_machine`, `check_machine`
  - projects: `list_projects`, `create_project`, `bind_folder`, `update_project_notes`, `resolve_project`
  - threads, launch & runs: `_first_message_model`, `create_thread`, `open_thread`, `append_message`, `set_thread_model`, `resolve_thread_for_continue`, `resume_project`, `build_handoff_prompt`, `request_transfer`, `request_run`, `snapshot`
- **`apogeus/selfdev/improve.py`** (`Proposals`, `Improver`):
  - `duplicate_tests` and `resolve_both_added` check a rebase. `external_changes.patch_edit_violations` checks the paths changed by a candidate.
  - build loop: `start_build`, `pump`, `_build`, `_run_tests`, `_verify`, `recover_interrupted`
  - external changes: `collect_external`, `verify_external`, `drop_external`
  - deployment: `_rebase_to_prod`, `ship`, `_tag_and_deploy`, `_run_deploy`, `reconcile`, `check_effects`
- **`apogeus/app.py`** (`App`):
  - initialization & loop control: `__init__`, `wake_loop`, `pump_urgent`, `reload_models`, `tick`, `write_health`
  - delivery & reflection: `deliver`, `_agent_result`, `_module_report`, `wake_deploy_followups`, `_module_reflect`, `drain_outbox`, `reply_by_voice`
  - inbound handling & durable loop: `on_owner`, `on_callback`, `on_stranger`, `on_guest`, `_poll_durable`, `_run_durable`, `_run_locked`
- **`apogeus/selfdev/agents.py`** (`Agents`):
  - preparation & provider resolution: `tools_for`, `prepare_workdir`, `set_agent_model`, `resolve_connections`, `describe_all`
  - launch backends: `_run_agent` → `_run_claude`, `_run_codex`, `_run_acp`, `_run_gemini`, `_run_opencode`

---

## 5. HTTP/WS Route Map (`bridge/server.py`)

- **Static and WebSocket:**
  - `GET /releases`, `GET /releases/...` (`bridge/releases.py`)
  - `GET /api/v1/events` (WebSocket event stream, including `models.updated`, `workspace.updated`, and message streaming)
- **Reads (`GET /api/v1/*`) and specialized handlers:**
  - `GET music/devices`, `POST music/control` — select connected player and send playback controls. `POST modules/music/folders` — validate and add a server folder to the music library.
  - `WS music/source` — catalog and track streaming from a verified device (`bridge/music_api.py`).
  - `GET music/tracks/<id>` — track file from owner music folders with HTTP Range support.
  - `GET notes`, `GET notes/<n>` — owner notes (filterable by `?project_id=`). Link fields: `project_ids`, `decision_ids`, `artifact_ids`, `related_note_ids`. `POST notes` creates an entry; `PATCH notes/<n>` saves edits with `revision` check.
  - `GET appearance/themes` — installed themes and preview palettes. `POST appearance/themes/generate` accepts owner `wish`, queries the primary agent outside a DB transaction, and saves a validated draft under an unused name. `PUT appearance/themes` applies the chosen theme.
  - `GET owner/first-contact/identity` and `PATCH owner/first-contact/identity` — owner form of address and assistant name. `GET owner/first-contact/routine` and `PATCH owner/first-contact/routine` — initiative, quiet hours, and timezone. Implemented in `bridge/first_contact_preferences.py`.
  - `GET owner/personality` and `PATCH owner/personality` — form of address, humor, and verbosity. `POST owner/personality/preview` — isolated trial dialog using draft style settings via the `dialog` role model. Handler `bridge/personality_api.py` accepts up to 15 alternating turns of up to 2000 chars each, capped at 12,000 chars total. Preview stores the result for `Idempotency-Key` replay without polluting the main chat.
  - `GET owner/first-contact` — onboarding version and stage, completed/skipped steps, five live readiness checks, available starter tasks, and owner help. `POST owner/first-contact/step` takes `{step,status}` and `Idempotency-Key`. Steps `model`, `welcome`, `identity`, `routine`, `principles`, `readiness`, `first_task` take statuses `completed`/`skipped`. Moving into chat persists a single record; onboarding metadata and persistent chat cards are written together in `bridge/first_contact.py`. Passport and readiness are recomputed on read; model-ready status requires a successful probe reply from the current connection.
  - `POST notes/<n>/delete` with current `revision` returns `202` and `action_id`. Owner confirms via `POST actions/<id>/decision`. On confirmation, `revision` is re-checked, backlinks in other notes are cleared, and files/artifacts remain in the library.
  - `GET artifacts`, `GET artifacts/<id>` — note-attachments catalog. `POST artifacts/upload` uploads a file; `POST artifacts/links` saves a URL.
  - Other `GET /api/v1/*` endpoints: `session`, `devices`, `settings`, `owner/profile`, `snapshot`, `messages`, `attachments/<id>/content`, `proposals`, `proposals/<n>/diff`, `models`, `models/machines`, `workspace`, `workspace/projects/<id>/resume`, `workspace/threads/<id>`, `guests` (app guests: `account_id`, `name`, `flags`, `limit`, `used_today`).
- **LocuGard guest role (only three routes; everything else → `403 owner_required`; contract in `docs/GUEST_ACCESS.md`):**
  `GET session` (`role = "guest"`), `GET guest/messages?after=<seq>`, `POST guest/messages` (`{"text"}`, `Idempotency-Key` required; response `{"seq","client_key","text","reply"}`).
- **Slow `POST /api/v1/*` BEFORE `store.tx()` (run in `asyncio.to_thread` without holding the SQLite write lock):**
  `models/discover`, `models/machine-connections`, `models/machine-action`, `models/connections/<id>/test`, `models/catalog/<id>/(install|uninstall|auth)`, `workspace/executor/exchange`, `workspace/machines/announce`, `workspace/machines/<id>/check`, `voice/transcribe`, `voice/prepare`, `voice/reply/<mid>`.
- **Idempotent mutations inside `store.tx()` (require `Idempotency-Key`):**
  - chat & media: `POST attachments`, `POST messages`, `PUT messages/<id>/reaction`, `POST messages/<id>/button` (`status=0` reservation before callback), `POST actions/<id>/decision` (`status=0` reservation before action)
  - owner permissions: `GET permissions` (active choices, grants and recent decisions), `POST permissions/<id>/revoke` (one opaque entry ID, empty object). See `apogeus/permissions.py` and `tests/test_public_data.py`.
  - public data refresh: `POST messages/<id>/card-action` with `card_id`, `revision` and `refresh: true` for cards advertising `refreshable`. The bridge reuses the server-side source and returns the revised message or a pending confirmation ID. Approval updates the original message via `message.updated`. Pinning is local to the app session.
  - settings, memory, modules, backlog: `PATCH settings`, `PATCH owner/profile` (name, birthday, and interests in profile memory), `POST memory`, `POST memory/delete`, `POST cinema/watched`, `PUT modules/cinema/tmdb-key` (owner writes the TMDB v3 key and receives only its configured status), `POST proposals`, `PATCH proposals/<n>`, `POST proposals/<n>/action`, `POST modules/<id>/(enabled|config|fork)`, `PATCH modules/<id>/config` (onboarding wizard step fields)
  - module catalogs and live installation: `GET modules/catalog`, `PUT modules/catalog/sources`, `POST modules/catalog/install`. See `apogeus/modsystem/catalog.py` for source validation and package selection. The `modules.updated` event updates the open chat command menu.
  - model-authored cards: `GET messages/<id>`, `POST messages/<id>/card-action` (owner only). `apogeus/interactive_cards.py` validates and projects the graph. `apogeus/card_state.py` checks local variables, inventory, computed values, action conditions and changes. `apogeus/card_blocks.py` validates node layouts and supplies the active node's text alternative. Buttons and inline inputs follow prepared branches or explicit model continuations. Node passages append to the original message. `Assistant.repair_card` in `apogeus/assistant.py` allows one data-only correction after validation fails. See [card examples](APOGEUS_REVIEW.ru.md). `bridge/card_actions.py` applies revision-checked moves and persists their results.
  - models: `POST models/connections`, `POST models/connections/<id>/delete`, `DELETE models/connections/<id>`, `PUT|PATCH models/roles`, `PATCH models/agents/<name>`
  - workspace (*early implementation*): `POST workspace/projects`, `POST workspace/machines`, `POST workspace/machines/<id>/delete`, `DELETE workspace/machines/<id>`, `POST workspace/threads/start`, `POST workspace/threads`, `POST workspace/threads/<id>/(open|message|model|control|inspect|transfer|run)`

When selecting a folder, the client uses the full `workspace.machines` list and passes the stable `machine_id`. On `workspace/projects`, `bind` with `append: true` adds an additional folder on an online machine. The primary folder lives in `bindings[machine_id].path`, while extras live in optional `additional_paths`. When modifying or removing a specific folder, the client passes its previous value in `expected_path`. A new chat may select any bound folder via `folder_path`, defaulting to the primary folder.

---

## 6. Critical Boundaries and Common Pitfalls

1. **Project management is built into the core (early implementation).**
   - `apogeus/selfdev/workspace.py` + `bridge/workspace_api.py` provide cross-device management of projects, threads, machines, and folder locks (`/pm`, `/api/v1/workspace*`). This subsystem is an early implementation requiring substantial further work.
2. **SQLite `store.tx()` in `bridge/`.**
   - `store.tx()` opens `BEGIN IMMEDIATE`. Never open a nested `store.tx()` inside `commit()` — pass `db=db` into `*_api.py` methods.
   - Never hold `store.tx()` across network calls, SSH/TCP probes, or subprocesses: move them into `asyncio.to_thread` **before** opening the transaction.
3. **Module boundaries (`apogeus/modsystem/modcheck.py`).**
   - `installed` and `custom` modules may not import `apogeus.*` or escape `api.data_dir`. All core interaction goes exclusively through `ModuleAPI` (`apogeus/modsystem/api.py`).
   - Actual trust model — trusted in-process plugins (no OS sandbox): `modcheck.py` and `_scoped_path` prevent accidental coupling and path traversal, but do not isolate malicious Python code (`docs/ARCHITECTURE.md` §3).
4. **Supervisor and deployment compatibility.**
   - `tools/supervisor.py` never imports `apogeus`.
   - `tools/deploy.py` checks both provider paths (`apogeus/llm/providers.py` and historical `apogeus/providers.py`) for safe rollback; `/improve` never modifies `tools/supervisor.py` or `tools/deploy.py`.
5. **Codex CLI.**
   - `--full-auto` was removed from `codex exec`; use `--sandbox workspace-write -c approval_policy="never" --skip-git-repo-check --ephemeral`.
6. **Permissions, processes, and secrets.**
   - Side effects and outbound messages go strictly through `Permissions.submit` (`api.submit`).
   - Subprocesses go through `apogeus/runtime/proc.py` and `apogeus/runtime/childenv.py` (secrets never leak into `os.environ`, logs, or prompts).
7. **Code vs. instance-home separation (Invariant #5).**
   - Personal paths, IP addresses, hostnames, timezones, and private assistant names are prohibited in the repository.
8. **Guest sessions in Owner API.**
   - The `guest` role passes `LocuGard.verify` only on `GET session` and `GET|POST guest/messages` (`bridge/locugard.py`); `guest_request` in `bridge/server.py` writes only to `guest_turns` and never touches owner tables. A guest without an entry in `data/state/guests.json` receives `403 guest_access_denied`.
9. **Map freshness.**
   - Whenever you add, rename, or delete a `.py` file under `apogeus/` or `bridge/`, a module under `modules/`, or a route in `bridge/server.py`, update `docs/PROJECT_MAP.md` (enforced by `tests/test_project_map.py`).

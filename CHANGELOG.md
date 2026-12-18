# Apogeus Changelog

## 0.8.162-beta.4 — 2026-12-18

- Model-authored cards support local variables, inventory, conditional moves, outcomes and story updates in the same message. Existing cards using retired game rules keep their last view as an archive.
- Refresh public JSON or CSV charts and tables in place. The owner can approve one request or remember a GET endpoint and query parameter names. Values may change. Revoke saved permissions in Settings.
- Pin cards in app build 99 to see live summaries and built-in icons while the original message is off screen.
- Projects remains an early implementation.

## 0.8.161-beta.3 — 2026-12-11

- The assistant can send interactive cards with charts, tables, text inputs and games. Prepared choices update the original message without a model call. Cards retain their state when the chat reopens.
- Optional modules now live in their own repository. The owner can install, update and toggle catalog modules while the server is running. Supervised upgrades import the optional modules bundled with the previous beta and retain their data.
- The Cinema module accepts a replacement poster API key in its settings. Experimental module review reminders are off by default.

## 0.8.160-beta.2 — 2026-12-10

- Apply the same protected-file checks to external patches and local improvements, including external candidates queued before the update.
- Collect agent attachments and copy previous outputs from regular files inside the agent workspace. Skip linked files and directories.

## 0.8.160 - 2026-12-08

- Promote Nano Brain to an active system module and preserve its existing instance data.
- Expose system notes separately in chat and localize music, newspaper, and weather responses.
- Update owner channel, module loading, and permission checks for the Beta release.

## 0.8.159 — 2026-12-07

- The assistant can update individual note fields, pass tags as a list, and report revision conflicts.
- Incoming PDFs pass their text with page numbers into the first model request. In Telegram, replies are bound to the specific attachment copy.
- Fixed project folder selection, self-improvement launch, and handling of unfinished tasks. Errors reading history and delivering project results are recorded in the log.
- The Architect module was removed from the distribution and the weekly schedule. Older reports and spend records are preserved.

## 0.8.158 — 2026-12-05

- In Telegram, you can forward a post for evaluation or reply "save for later" to create a note with the author and available link. The assistant sees reply text, media captions, and highlighted quotes. Text replies are bound to the owner's message.
- The assistant reads saved PDFs page by page and finds phrases with source citations. PDFs can be sent in Telegram or attached in the new `chat` console via `:attach`.
- Projects can be created from templates with local instructions and skills. In `/pm run` and `/pm continue`, the `--patch` parameter specifies a file to verify. When no edit is made, read/write diagnostics are available to the executor.
- Added search across the tool and skill catalog, references to exact repeat read results, and bounded retry attempts for fixes in `/improve`. Reasoning effort selection via ACP is supported for Neon.

## 0.8.157 — 2026-12-04

- The app and Telegram share a single warm speech recognizer. In voice conversations, the app receives CosyVoice audio as it is generated.

## 0.8.156 — 2026-12-04

- Added voice conversation in the owner app. Turns are saved in chat, and completed response sentences can be spoken sequentially using the instance's shared voice.

## 0.8.155 — 2026-12-04

- Voice replies can use a warm CosyVoice worker with a saved profile. After an idle period, the worker releases memory. On the next voice request, loading runs in parallel with response preparation.
- Fixed reading Russian phrases in the CosyVoice test run on Windows.

## 0.8.154 — 2026-12-04

- Briefing and confirmation request headers fit inside the Telegram card. The morning briefing title appears once.
- The gateway preserves request results when the log is locked and keeps three archives. Default rotation threshold is 5 MiB.
- A saved theme can be shared as a JSON file and its parameters restored on import.
- At the owner's request, the assistant saves a link to artifacts after confirmation; it can be opened via a button in the reply.
- In client 0.1.0+78, First Contact lets you configure reply directness and compare options. Save and skip buttons remain accessible on narrow screens with enlarged fonts.

## 0.8.153 — 2026-12-04

- Telegram formats the morning briefing and confirmation requests according to the design code. The briefing combines self-improvements, project decisions, and daily events.
- App 0.1.0+77 displays the quoted message on an explicit reply. The settings menu column has been widened.

## 0.8.152 — 2026-12-03
- Connecting Telegram and Discord from app settings, plus assistant reactions to owner messages.
- Updatable self-improvement reports in Telegram and one-time text actions in Discord.
- When proposing improvements, the assistant sees module boundaries, and failure reports retain test names.

## 0.8.151

- First Contact in the main chat saves progress and verifies model readiness. The `/intro` command returns to First Contact, and the technical passport and initial onboarding record are available in the guide.
- You can configure the form of address, try out the character in a separate dialog with the primary model, and choose the initiative mode, quiet hours, and time zone.
- Client 0.1.0+73 shows the assistant avatar, reply author, and notification source for system and module notices.

## 0.8.150

- The music module prepares stories to display after each track finishes. With client 0.1.0+72, a Spotify excursion skips missing tracks, and the chat records stories for played tracks along with skip markers.

## 0.8.149

- First Contact in the main chat helps verify the model, fill out the owner profile, and connect music folders. Optional steps can be skipped.
- Three built-in themes are available, along with generating a theme from an owner's prompt with preview before applying.
- Active modules can declare their configuration fields for First Contact.

## 0.8.148

- The owner channel supports direct sign-in via an individual device token. LocuGard sign-in is preserved for configured instances.
- A new instance home can be started before selecting a model. In the app, a wizard verifies the connection and assigns the model to the main chat.
- Telegram was extracted into a messenger module while keeping existing delivery queues.
- Note deletion is available with confirmation and revision checking.

## 0.8.147

- Music excursions combine a track queue with prepared commentary. The module checks the local catalog and supports search via connected Spotify in the app.

## 0.8.146

- Greeting cards support neutral, birthday, and New Year styles.
- For on-demand snow, you can set a timer, stop at the end of a track, or leave snow on until turned off manually.

## 0.8.145

- The "Atmosphere" module adds snow on request, by calendar, or contextually with owner permission. Greeting cards with confetti are saved in chat.

## 0.8.144

- The music module gained a player card, connecting folders from owner devices, and playback control from chat.
- "Experiments" was promoted to Active. Time and budget limits are configurable in module settings.
- On initial installation, seven modules receive editable custom copies.

## 0.8.143

- "Notes" became a system module. Added links to projects and decisions, plus a separate permission for AI writes. The experimental note-usefulness check module was removed.
- The morning weather briefing schedule was moved into the calendar.

## 0.8.142

- Project chats support choosing a machine and connection while preserving history. The folder on each machine can be changed or unbound; binding updates apply to project chats on that machine.
- The Windows executor uses the server provider catalog, connection testing, and code runners. Discovery, installation, and sign-in run on the selected machine.

## 0.8.137

- Owner API supports viewing and editing notes, note cards in chat, and an artifacts catalog. Notes can store links to attachments, external resources, and other notes.

## 0.8.136

- Model harness per the harness engineering checklist (`docs/HARNESS.md`): every `@use` call is logged to `logs/tool_trace.jsonl` (source, role, round, size, error, repeats); repeating the same call within one reply is flagged to the model — "do not repeat, change approach"; `/agent` and `/improve` failures are classified by type (`verification`, `no_result`, `budget`, `timeout`, `context`, `runner`, `policy`) in `logs/failures.jsonl`; new `@use failures` tool provides a 30-day summary by type.

## 0.8.135

- Guest sign-in to the app: Owner API accepts a LocuGard session with role `guest` on three routes (`GET session`, `GET|POST guest/messages`); guest chat history is stored separately from owner messages; retries with the same `Idempotency-Key` do not invoke the model again. The owner grants and revokes access with `/guest app-add acc_<id> Name` / `/guest remove`, and lists app guests via `GET /api/v1/guests`. Client contract: `docs/GUEST_ACCESS.md`.
- Added the code map `docs/PROJECT_MAP.md` (`tests/test_project_map.py` checks its freshness) and the "Quick Navigation" section in `AGENTS.md`.

## 0.8.134

- Owner API exposes setting field descriptions from the `[config_descriptions]` section of a module manifest to the client. Added hints for all nine Nano Brain settings.

## 0.8.133

- Nano Brain can quietly replenish its topic queue without new owner messages. `/nanobrain topics 1–7` sets the interval in days; `/nanobrain topics off` disables background requests. Disabled by default.

## 0.8.132

- The ACP client (`apogeus/llm/acp_client.py`) now detects fatal MCP server initialization errors returned inside the agent's response text (`The MCP server '...' failed to initialize...`) as `ACPError` — allowing `CodeRouter` to automatically switch to the next working model in the pool (for example, from `gemini_neon` to `gpt_6-2_astra`).
- The "Architect" module recognizes MCP initialization failures and reports a clear cause instead of "agent left no report".

## 0.8.131

- Action confirmation codes (`Permissions`) were shortened to 6 digits (`100000–999999`) instead of 20 digits, while preserving protection against stale buttons firing after a restart.
- The "Architect" module was migrated to the shared `code` role model pool (`CodeRouter` via `ModuleAPI.run_code_agent`, with automatic fallback) instead of hardcoding Claude Code; it accepts reports directly from the agent reply if no file was created, and shows the owner a clear failure reason (e.g., expired auth) instead of a generic error.

## 0.8.130

- The first message in a project chat is saved together with the chat and sets its title. The code model is selected from the available connections for the run.

## 0.8.129

- Workspace distinguishes bound computers by device identifier and preserves bindings when a machine is renamed.

## 0.8.128

- Fixed identification of the current and connected machines in the project management module (`apogeus/selfdev/workspace.py`, `bridge/workspace_api.py`, `bridge/server.py`):
  - separated `is_server` (the `main` machine running the Apogeus server) from `is_current` (the specific open client's machine by `device_id` / `hostname`) — the server is no longer marked as "Current" on laptops and phones;
  - added `POST /api/v1/workspace/machines/announce` and automatic registration + heartbeat for desktop clients (`PRESENCE_TTL_S = 90 s`): a client opened on a laptop or second PC appears automatically in the machine list as "Online" and transitions to "Offline" after closing.

## 0.8.127

- Improved machine management in the Projects module (`apogeus/selfdev/workspace.py`, `/pm machine`, `bridge/workspace_api.py`):
  - remote machine status is determined automatically by an actual reachability probe (`probe_remote_machine`: TCP/URL or ping with `latency_ms` and `status_detail`) rather than entered manually;
  - the current machine (`main`) explicitly reports `is_current = true` and its real `hostname`;
  - added machine deletion (`delete_machine`, `/pm machine del <id> [--force]`, `DELETE /api/v1/workspace/machines/<id>`, and `POST .../delete`) with protection against deleting the current machine or machines busy with active runs.

## 0.8.126

- Implemented proposal #116 — project management module (`apogeus/selfdev/workspace.py`, `/pm` command, model tools `@use pm_projects` / `pm_resume` / `pm_thread`, Owner API `bridge/workspace_api.py` `/api/v1/workspace*`):
  - stable project IDs (`prj_*`) and thread IDs (`thr_*`), folder bindings across machines (`main` by default for new chats, active chats keep their binding);
  - explicit machine availability check (if offline, reports status immediately without queueing; re-check via `/pm machine check`);
  - exclusive write lock on working folders (`FolderBusyError` naming the holding thread);
  - switching models between runs with portable handoff (chat history, task state, modified files, command results, goal, open decisions, and next step with links to chats);
  - mandatory confirmation (`Level.ASK` + fingerprint) for every run and cross-machine thread transfer (checking branch and uncommitted edits);
  - "Where did we leave off?" flow (`pm_resume`) separating the most recent and unfinished threads, plus clarification on ambiguous commands from the general chat.

## 0.8.125

- Fixed Codex CLI invocation in `apogeus/llm/coderunner.py` (`CodexCodeRunner`) and `apogeus/selfdev/agents.py` (`Agents._run_codex`): replaced deprecated `--full-auto` with `-c approval_policy="never" --skip-git-repo-check --ephemeral` and added `reasoning_effort` passthrough for agents.
- Added automatic fallback in `CodeRouter` and `Agents._run_agent` to the next runner in the role on provider startup failures (MCP initialization error, `Unauthorized`, `Authentication required`, missing binary), and launched `Antigravity` in runners and agents with a clean environment (`keep_env_prefixes=()`).
- In `apogeus/selfdev/improve.py`, early code-agent failures with no commits skip the full test suite and immediately report the agent failure cause.

## 0.8.124

- Added inline message button support in `bridge/` (`core.py`, `server.py`, `store.py`) for `@offer`, `cmd:`, `sk:`, `ag:`, `pdf:`, and `prop:`: buttons are stored in `messages.buttons` (except `perm:*`, which go through `actions`), handled via `POST /api/v1/messages/<id>/button` (`ChannelApp.button_callback`), cleared with `clicked_button` recorded for one-shot buttons, and command replies appear immediately in the chat feed.

## 0.8.123

- Added read-only tool `@use models` (`models` / `models catalog`) in `apogeus/runtime/selfview.py`: the assistant can inspect connected models, their capabilities/limits, role chains, agent bindings, and the available provider catalog on the machine.
- Added batch assignment command `/agent assign <agent>=<connection[:model]|auto> ...` in `apogeus/assistant.py` (available as a single `@offer` button beneath an assistant recommendation).
- In `modules/installed/nanobrain/module.py`, removed sending raw `api.signal("news", ...)` events to the `initiative` queue (Nano Brain topics no longer land in the "Accumulated:" digest template) and added an organic spontaneous scheduler (`evaluate_spontaneous` + `spontaneous_pulse`) with random time jitter, quiet-hours respect, pause during active dialog, and strict `api.reflect(..., fallback="", include_seeds=True)`.

## 0.8.122

- Reorganized the `apogeus/` core into domain subpackages instead of 47 flat files: kept the root thin (`__main__.py`, `app.py`, `assistant.py`, `prompts.py`, `config.py`, `gateway.py`, `permissions.py`, `memory.py`, `personality.py`) and distributed remaining modules into `apogeus/llm/`, `apogeus/channels/`, `apogeus/media/`, `apogeus/selfdev/`, `apogeus/modsystem/` (including `modcheck.py`), and `apogeus/runtime/`.
- Removed deprecated re-export shims `apogeus/modules.py`, `apogeus/nanobrain.py`, and `apogeus/textgrade.py`; updated all imports across `apogeus/`, `bridge/`, `modules/`, `tools/`, `tests/`, and documentation directly to the new structure.

## 0.8.121

- Eliminated the up to 5–10 second delay on all UI actions (`bridge/` — switching roles, adding/removing models, toggling modules, settings, sending messages from the app): added instant main-loop wakeup (`wake_loop` + `pump_urgent`) in `apogeus/app.py`, made `tg.poll()` run without blocking `ChannelApp.pump_calls()`, and cached the provider catalog in `bridge/models_api.py` during fast mutations.
- Removed the deprecated experimental `modules/installed/codex/` (`/codex`) module since Codex is now a full provider in the model registry; moved the `codex app-server` transport directly back into `apogeus/codex_client.py`.

## 0.8.120

- Increased cold-start timeout for `initialize` / `session/new` in `apogeus/acp_client.py` to 25 s (so `agy_acp_server.exe` reliably returns `authMethods` and `needs_auth`) and returned `session_id`; `AntigravityProvider` runs with a clean environment (`keep_env_prefixes=()`).
- Added empty-reply diagnostics in `KimiProvider` from the session log `~/.kimi-code/sessions/*/<session_id>/logs/kimi-code.log` (surfaces real errors such as `quota_exhausted` / `HTTP 429` and properly triggers `cooldown` + fallback).
- `test_connection` returns the `needs_auth` flag and updates the managed provider's `install.json` so the UI immediately offers a "Sign in" button.

## 0.8.119

- Added a built-in ACP provider install and auth manager (`apogeus/provider_installer.py`, similar to T3 Code): with one button in the UI (`POST /api/v1/models/catalog/<kind>/install`, `/uninstall`, `/auth`) or `/models install|auth <antigravity|kimi|gemini|opencode>`, Apogeus downloads the official release from the ACP Registry (`cdn.agentclientprotocol.com`) with SHA-256 verification or an isolated npm package into `<home>/data/providers/<kind>/`, immediately probes live models, and supports ACP sign-in (`authenticate`) without manual `PATH` edits or restarts.
- Extended `apogeus/acp_client.py` (`acp_authenticate`, `authMethods`, `needs_auth`), `apogeus/config.py` (`provider.installer` allowlist in `Gateway`), automatic lookup of managed binaries in `providers.py` / `coderunner.py` / `agents.py` / `model_catalog.py`, and tests.

## 0.8.118

- Added a universal Agent Client Protocol client (ACP, JSON-RPC 2.0 over stdio) in `apogeus/acp_client.py` with live model and option discovery (`initialize` → `session/new`), model/parameter switching, `agent_message_chunk` streaming, and permission separation between dialog and agent modes.
- Added connectors `antigravity` (`AntigravityProvider`, `agy acp`, `thought_level`), `kimi` (`KimiProvider`: `kimi acp` via `~/.kimi-code` session and direct Moonshot/Kimi API via `Gateway` with `KIMI_API_KEY`/`MOONSHOT_API_KEY`), and universal `acp` (`ACPProvider`), as well as `ACPCodeRunner` and `Agents._run_acp`.
- Added live loading of all available Codex models from `~/.codex/models_cache.json` (with `display_name`, `context_window`, and `reasoning_effort`) in `apogeus/model_catalog.py` and `reasoning_effort` passthrough in `CodexProvider`/`CodexCodeRunner`; `POST /api/v1/models/discover` additionally probes ACP agent models. Added tests in `tests/test_acp_connectors.py`.

## 0.8.117

- Added a T3-like hot-reloadable provider/agent connection and selection system: CLI/Ollama/key catalog and auto-discovery (`apogeus/model_catalog.py`), live connection testing, hot reload via `App.reload_models()`, and persisting `[providers.*]` / `[roles]` to `config/apogeus.toml`.
- Added support for new CLI agents `gemini` (`GeminiCLIProvider`, `GeminiCodeRunner`) and `opencode` (`OpenCodeCLIProvider`, `OpenCodeRunner`) in `apogeus/providers.py` and `apogeus/coderunner.py`.
- Connected `apogeus/agents.py` to `ModelRegistry` and the `agents` role (supporting agent execution via `claude_code`, `codex`, `gemini`, `opencode` with auto-fallback on rate limits) plus per-agent `provider` / `model` overrides (`/agent set <name> provider <id|auto>`).
- Extended `/models` (`discover`, `add`, `remove`, `role`, `test`) and added full Owner API in `bridge/models_api.py` (`GET /api/v1/models`, `POST /api/v1/models/discover`, `POST/DELETE /api/v1/models/connections`, `POST .../test`, `PUT/PATCH /api/v1/models/roles`, `PATCH /api/v1/models/agents/<name>`, `models.updated` event) with tests in `tests/test_models.py` and `tests/test_bridge_models.py`.

## 0.8.116

- Moved `bridge/test_*.py` tests into `tests/test_bridge_*.py` so they automatically run in the full `unittest` suite and during deployment.
- Moved single-module engines out of `apogeus/` into their respective modules (`modules/installed/nanobrain/bridge.py`, `modules/installed/codex/client.py`, `modules/installed/textgrade/rules.py`) while keeping thin re-export shims in `apogeus/`; cleaned 12 `installed` modules of direct imports of core internals so they pass the `modcheck.py` AST check without violations.
- Split release modules by tier: `modules/system/<id>/` (7 system modules) and `modules/installed/<id>/` (19 installable modules); `Registry.discover_manifests()` verifies folder-to-`tier` matching; promoted `reminders` to `status = "active"`.
- Split large files by responsibility: `apogeus/modules.py` → `apogeus/modsystem/` package (`manifest`, `responses`, `core_facade`, `api`, `registry`) with a compatibility facade; extracted prompt protocols and menu from `apogeus/assistant.py` into `apogeus/prompts.py`; extracted module and proposal APIs from `bridge/core.py` into `bridge/modules_api.py` and `bridge/proposals_api.py`. Updated `AGENTS.md` and `docs/MODULES.md`.

## 0.8.115

- Added installable module `modules/newspaper/` ("Newspaper", `tier = "installed"`, `status = "active"`): compiles news and digests into a newspaper layout with configurable title, black-and-white photo filter, and interactive app card, plus tests in `tests/test_newspaper.py`.

## 0.8.114

- In `bridge/server.py`, `GET /api/v1/session` now returns the menu command list (`commands`).
- In `modules/leisure/module.py`, `/weather` attaches a structured `weather_forecast` card (`rich_cards`) for native clients.

## 0.8.113

- Exposed system quiet hours `quiet_hours` (from `Personality` / `/style quiet_hours`, as well as `GET/PATCH /api/v1/settings` in `bridge/`) through `ModuleAPI` (`api.quiet_hours`, `api.effective_quiet_hours()`, `api.is_quiet()`): `initiative`, `subs`, and `calendar` inherit them by default unless a local override (`HH:MM-HH:MM`, `off`, or `system` reset) is configured on the module.
- Added a `reminder` field to directives in `apogeus/modules.py` and `apogeus/assistant.py` — a short reminder appended at the tail of the system prompt (after `VOICE_REMINDER`).
- Strengthened the `@thought` prompt in `modules/nanobrain/module.py` (concrete criteria and example) and added an end-of-prompt `reminder` so the model consistently captures meaningful thoughts without explicit prompting.

## 0.8.112

- Moved `modules/selfreview/` and `modules/value/` from `system` to `installed` (`allow_fork = true`, status remains `experimental`).
- Promoted `modules/subs/` ("Subscriptions") to `status = "active"` with a general description; added an extensible event-kind registry (`subs.register_kind`), `quiet_hours`, configurable `max_lines` / `dedupe_window`, and subscription sync via `config:subs` and `/subs config` / `/subs set`.
- Promoted `modules/system/` ("System") to `status = "active"` with a general description; extracted `low_gb`, `ignore_drives`, and `notify_low_disk` settings (`config:system`, `/disk config`, `/disk set`).
- Promoted `modules/ttsetup/` ("Voice Setup") to `status = "active"` with a general description; added `config:ttsetup`, `/ttsetup settings`, and `/ttsetup set`.

## 0.8.111

- Renamed the former expense-tracking module `calendar` to `modules/budget/` ("Budget", `/budget`, `status = "active"`, `tier = "system"`, editable settings `config:budget`, `/budget config`, `/budget set`).
- Created the system calendar service `modules/calendar/` ("Calendar", `status = "active"`, `tier = "system"`): independent named calendars (`personal`, `system`, and per-module calendars without entry overlap), services `calendar.list_calendars` / `calendar.ensure` / `calendar.add` / `calendar.events` / `calendar.delete` / `calendar.clear`, recurrence, model tool `calendar_list`, reminders via `api.signal(...)`, and `config:calendar` settings.
- Improved and promoted `modules/memaudit/` to `active`: added configurable thresholds and layers (`config:memaudit`, `/memaudit config`, `/memaudit set`, `/memaudit stats`, `/memaudit reset-ignored`) and an optional weekly background audit signaling initiative.
- Returned `modules/nanobrain/` to `status = "experimental"` and moved it to `tier = "installed"` (`allow_fork = true`), adding `config:nanobrain` settings and the `nanobrain_status` model tool for direct diagnostics of thoughts, topic queue, and event log.
- Made the first parameter of `ModuleAPI.call` and `Registry.call_service` positional-only (`/`) in `apogeus/modules.py` so service keyword arguments (such as `name=...`) do not collide with the call signature.

## 0.8.110

- Promoted `modules/initiative/` to `active` with an updated general description; published editable settings (`config:initiative` for UI in `GET /api/v1/settings`, plus `/initiative config`, `/initiative set <key> <value>`, and `/initiative mute <hours|off>`).
- In `bridge/core.py`, modules can serve default/effective settings via a `config:<id>` provider before the first manual save to `config.json`.
- Moved `modules/architect/` from `system` to `installed` (`allow_fork = true`).

## 0.8.109

- Introduced three module tiers (`system`, `installed`, `custom`), layered discovery (`release` → `<home>/plugins/` → `<home>/modules/`), shadowing protection for `system`, and `installed → custom` conversion via `/modules fork <id>` and `POST /api/v1/modules/<id>/fork`; added hard blocking in `Improver._verify` against editing `tools/supervisor.py`, `tools/deploy.py`, and `system`/`installed` modules.
- Expanded public `ModuleAPI` (`api.store`, `api.item_store`, `api.mask_secrets`, `api.log`, `api.child_env`, `api.run_process`), added read-only `api.core` facade for `system` modules governed by `permissions.core`, `[contracts]` with services (`api.expose`/`api.call`), topic event bus (`@api.on(topic)` / `api.has_subscribers(topic)`), and AST boundary validator `apogeus/modcheck.py`.
- Migrated `modules/initiative/` to `api.core` and the unified `api.signal(...)` protocol (`initiative.signal` topic); removed the hardcoded `INITIATIVE_NAME` coupling from `apogeus/app.py`, connecting sources (`system`, `nanobrain`, `leisure`) through services and signals.
- Updated Windows release serving in `bridge/` (direct MSIX link) and added proposals API tests.

## 0.8.108

- Turned `modules/nanobrain/` into a full built-in reflection engine (`modules/nanobrain/engine.py`): grouping new thoughts by shared tags, generating `conversation_seeds` via `api.ask` (`routine` role, every 6 h or manually via `/nanobrain think`), and an analytical summary via `/nanobrain stats`.
- Added support for the `|` character inside `@thought` text in `apogeus/nanobrain.py`.

## 0.8.107

- Extracted the Nano Brain bridge into the installable module `modules/nanobrain/` (`module.toml`, `/nanobrain`, `@thought` directive, `on_owner`/`on_reaction` hooks, `api.provide("nanobrain")`) so it can be enabled and disabled per instance.
- Unselected topics (`conversation_seeds.jsonl`) in `apogeus/nanobrain.py` are no longer consumed as `offered` during checks and instead return to the queue until their TTL expires.

## 0.8.106

- In `bridge/server.py`, reactions from the native client are forwarded to `Assistant.record_reaction`.
- Added vehicle configuration (`/ride vehicles ...`, `vehicles` field in `ride_snapshot`) for ride windows in `modules/leisure` and `modules/briefing`.

## 0.8.105

- Renamed the `posters` module to `cinema` and added tracking of watched movies/series (`watched.json`); added `POST /api/v1/cinema/watched` in `bridge/`.

## 0.8.104

- Added voice input transcription in `bridge/` (`/api/v1/voice/transcribe`, `voice_enabled` flag in client settings).

## 0.8.103

- Added structured cards (`Reply.cards` / `rich_cards`, including posters) and the module directives list in `bridge/` for native clients.

## 0.8.102

- Integrated the optional `bridge/` owner channel (LocuGard owner channel, memory and module management API, `/releases/` build serving).
- Unified module and core primitives: `JsonStore`/`item_store` (`apogeus/jsonstore.py`), `ConfirmText`/`api.confirm`, cross-module `ride_snapshot` contract, directive registry `api.directive`, unified process launcher and background task slot (`apogeus/proc.py`), `api.daily`/`api.weekly` scheduler with `Registry.clock`, and shared spend tracking `UsageLedger` (`apogeus/modelusage.py`).
- Added connected model registry `[providers.<id>]`, role slots `[roles]` (`dialog`, `routine`, `code`, `agents`), two-tier limits (connection + instance `[limits]`), `cooldown` + auto-fallback, `/models` command, and `CodeRunner` (`ClaudeCodeRunner`, `CodexCodeRunner`) + `CodeRouter` with `/improve N --via <id>`.

## 0.8.101

- Apogeus is launched via `python -m apogeus`.
- The assistant's name in dialog and when introduced to contacts is set via `contacts.assistant_name`.
- The distribution includes base guidelines for formatting replies, visual cards, and module development.

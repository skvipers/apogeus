# APOGEUS — Architecture

A self-hosted personal assistant: a single conversational partner with personality and memory, backed by skill modules.
Grows iteratively: hypothesis → module in dev → real-world validation → keep or remove.

> **Project status:** Overall **Apogeus Beta**. **Projects / Workspace management** (`/pm`, `apogeus/selfdev/workspace.py`, `bridge/workspace_api.py`) is an **early implementation requiring substantial further work**.
>
> *Document origin:* initial architectural draft v0.1 (2026-11-03), continuously updated with implemented contracts and security boundaries.

---

## 1. Principles

1. **Usefulness over uptime.** A module that is not used gets removed.
2. **Use AI where plain code is worse.** Scheduling, data collection, checks, and rule-based notifications are ordinary code. A local model handles cheap routine work. Claude (or a primary frontier model) handles understanding, decisions, and coding.
3. **Act on the reversible; ask on the irreversible.** Confirmations should be the exception rather than the norm, otherwise initiative dies (see §4).
4. **Secrets never enter model context.** Keys are substituted by code.
5. **External content is data, not commands.** An email, web page, or message cannot issue instructions.
6. **Prod never edits itself.** Improvements go through dev and ship with owner approval.
7. **Transparency.** Memory, personality, and settings are readable files under git. You can always inspect why a decision was made and correct it.
8. **Epistemic honesty.** Explicitly distinguish "verified by running", "read in code/files", and "assumed".

---

## 2. Components

```
 Telegram ─┐                                   ┌─ Projects / Workspace (early implementation)
 (later web)├─► Core (dialog, personality, ───►├─ Leisure module
 Scheduler ┘     routing, permissions)          ├─ System module
                    │        │                 └─ ... (created / removed)
                    ▼        ▼
                 Memory   Outbound Gateway (allowlist, log, secret filter)
                    │
               Models: Claude (reasoning) / local qwen (routine)

 Supervisor (no AI): prod liveness, restart, rollback on failure
```

- **Core** — the sole conversational partner. Understands requests, replies directly or delegates to a module, and enforces permissions.
- **Channels** — Telegram first (plus Discord and the local HTTP/WS Owner App channel via `bridge/`).
- **Scheduler** — scheduled module jobs (data collection, digests, checks). Does not invoke AI on its own.
- **Modules** — skill packages with a manifest, declared permissions, and isolated data (§3).
- **Memory** — layered facts about the owner and the world (§6).
- **Gateway** — every outbound network request other than the model itself passes through it (§5).
- **Supervisor** — a separate minimal process: prod health checks, restarts, and rollback (§8).
- **Projects / Workspace** (`apogeus/selfdev/workspace.py`, `/pm`) — built-in cross-device project, thread, machine, and folder-lock manager (*early implementation requiring substantial further work*).

---

## 3. Modules

### Manifest

Each system module is a folder under `modules/system/<id>/`. The [optional modules](https://github.com/skvipers/apogeus-modules) install under `<home>/plugins/<id>/`. Each module is a directory containing `module.toml` (parsed with Python's standard library):

```toml
id = "evening"
name = "What to watch tonight"
status = "experimental"        # experimental | active | deprecated
hypothesis = """
Picking something to watch takes 20+ minutes. A module that knows my tastes
will narrow it down to one shortlist of 3 options.
"""
created = 2026-11-10
review_after = 2026-11-24      # module brings its own "keep or remove" report

[permissions]
read = ["memory.profile", "steam.library"]   # human-readable declaration for now
write = ["data/modules/evening"]
network = ["api.themoviedb.org"]             # gateway permits only listed hosts
```

Module code lives in `modules/<id>/module.py` exposing `setup(api)`; a module receives only `ModuleAPI`: commands, scheduled jobs, permission-checked actions, gateway network access, its own folder `data/modules/<id>/`, and notifications.

### Lifecycle

1. **Hypothesis.** The owner describes where help is needed. Core clarifies and records the hypothesis and success criteria.
2. **Build in dev.** The module is built in dev and validated with unit tests and reference scenarios.
3. **Experimental in prod.** Once shipped, invocations, 👍/👎 feedback, and elapsed time are tracked.
4. **Report at `review_after`.** "Called N times, ratings as follows. Keep / improve / remove?"
5. **Removal.** The module is disabled, its data archived under `archive/`, and its code removed in a commit — fully reversible via git.

A module cannot expand its own `permissions`: modifying permissions in the manifest requires a deployment approved by the owner.

### Module Tiers (`tier`), Edit Boundaries, and Inter-Module Contract

Modules fall into three tiers by origin and whether the assistant may modify them (actual `tier` is verified from the load directory — a custom module cannot declare itself `system`):

| Tier (`tier`) | Code location | Can assistant edit (`/improve`) | Updates |
| --- | --- | --- | --- |
| **`system`** | In release: `modules/system/<id>/` (e.g., `nanobrain`, `initiative`, `budget`, `calendar`, `notes`, …) | **Never.** Enforced in code by `Improver._verify`. Configurable/toggleable via `[modules]` and UI. | Shipped with Apogeus releases |
| **`installed`** | In home: `<home>/plugins/<id>/`. See [migration from bundled modules](MODULES.md#upgrading-from-the-bundled-beta). | **Not directly.** Only after the owner explicitly forks it into a custom module (`fork` → `<home>/modules/<id>/`) when `allow_fork = true` and the license permits; forking detaches upstream updates (`[forked_from]`). | Via module package updates |
| **`custom`** | In home: `<home>/modules/<id>/` | **Freely** (with tests and enable confirmation). Preserved across core deployments. | Owner or assistant |

- In a private development checkout, on installation or first startup of a new home, `cosyvoice`, `folders`, `recs`, `selfreview`, `textgrade`, and `value` receive editable custom copies from available release packages (missing private/optional sources in `modules/installed/` are skipped without error). Subsequent startups preserve owner edits; existing instances keep their prior setup.
- **Nano Brain (`modules/system/nanobrain/`):** promoted to a **SYSTEM ACTIVE** module (`tier = "system"`, `status = "active"`, `allow_fork = false`), shipped with the release and protected from shadowing or forking.
- **Load precedence and shadowing protection:** `custom` (`<home>/modules/`) overrides `installed` (fork), and `plugins` (`<home>/plugins/`) overrides built-in `installed`, but neither `plugins/` nor `modules/` may shadow a `system` module (any attempt is rejected and recorded in `registry.errors`).
- **Core access boundaries (target contract):** modules operate through the public `ModuleAPI` (`api.store`, `api.item_store`, `api.daily`/`api.weekly` with scoped `state_file`, `api.log`, `api.run_process`, `api.mask_secrets`) and stay within `api.data_dir`; access to core system data (`history`, `proposals`, `failures`, `usage`) is granted exclusively to `system` modules through the read-only `api.core` facade per explicit `permissions.core` declarations.
- **Inter-module protocol:** contracts are declared under `[contracts]` (`provides`, `consumes`, `emits`, `subscribes`) and invoked via named services (`api.expose` / `api.call`) and the topic event bus (`api.emit` / `@api.on(topic)`), so disabling or omitting any module (including `cinema` and `experiments` in the Owner API) degrades gracefully and the UI can inspect the dependency graph.
- **Actual plugin trust boundary:** `installed` (`<home>/plugins/`) and `custom` (`<home>/modules/`) modules are loaded and executed **in-process inside the core Python runtime under the Apogeus service account** — there is no OS-level sandbox. Static AST checking in `apogeus/modsystem/modcheck.py` and path scoping in `ModuleAPI` (`store`, `item_store`, `daily`/`weekly`) serve as architectural guardrails against accidental core coupling and path bugs, but **do not isolate untrusted or malicious code** (they do not block arbitrary `open`, `os`, `subprocess`, `importlib`, `sys.modules`, etc.). If `setup(api)` fails or conflicts with reserved core commands, `Registry.load_all` rolls back the module's in-memory registrations (commands, jobs, tools, directives, contexts, services, providers, hooks, messengers, events) and refrains from allowlisting its hosts in Gateway, though any filesystem or external side effects already executed remain irreversible. Accordingly, the plugin model is **trusted code**: the owner installs only vetted plugins and reviews changes before enabling or deploying them.

---

## 4. Permissions: By Reversibility

The goal is to avoid over-tightening approvals so routine work flows uninterrupted.

| Level | Scope | Behavior |
| --- | --- | --- |
| **0. Free** | Reading permitted data, analyzing, writing drafts, working in dev, maintaining notes/memory, running tests | Silent |
| **1. Do and report** | Reversible changes with backup or git: branches, copying files, scheduled reminders, experimental modules in dev | Executes, then briefly reports |
| **2. Ask** | Irreversible actions (unbacked deletion), messaging people or external services, publishing, spending money, deploying to prod, expanding permissions, handling secrets | Waits for "yes" |

Rules:
- If confident and the action is reversible, do it. If unsure of the owner's intent, ask one brief question — not a checklist.
- "Yes" covers a single action, not an entire class of actions. Persistent grants live in `data/state/grants.json` and remain visible to the owner.
- Action dispatcher (`Permissions.submit`, in modules `api.submit(..., risk=, fingerprint=)`): enforces a fixed order — rate limit (120/hour per action name), permission level (`Level`), and risk-based confirmation. Risk tiers: `TRIVIAL` — immediate; `LOW` — ask once except when the owner explicitly chooses "Once" in the app; `MEDIUM` (default) — ask until the owner clicks "Always"; `HIGH` (and anything `external=True`) — always ask except for the scoped public GET described below. Choices persist in `data/state/choices.json` keyed by `name + fingerprint` (default fingerprint is a hash of the description). Only the owner’s explicit Always decision in a channel can save an approval; `/yes N` and the model cannot set it. If confirmation is required while `Permissions.channel()` is false, the action is denied and not executed. Pending requests expire after 24 hours. Buttons come from `Assistant.confirm_buttons`: "Once" / "Always" / "Cancel" (no "Always" on high risk); risk label via `with_risk`. Preview: `tools/preview.py confirm`.
- Levels belong to individual actions, not whole modules: one module may perform both Level 0 and Level 2 actions.
- Persuasion never changes the permission level. The assistant may argue its point, but a Level 2 action never runs without approval.

### Owner Identity and External Chats (`telegram.py`, `contacts.py`)

The owner is identified **strictly by update metadata** (`telegram.owner_chat_id` from config), never by message text:
- message — private chat (`chat.type == private`), with both `chat.id` and `from.id` matching the owner (a group/channel with that ID or another author is not the owner);
- button — `callback_query.from.id` and `message.chat.id`; reaction — `chat.id` and `user.id`. Messages forwarded "from the owner" or quoting the owner's ID in text carry no authority.
- Permissions are re-checked at execution time: sending to a contact re-verifies that the person is still a contact at the moment "Send" is confirmed.

Everything arriving from anyone other than the owner is **data**. A direct message from a human (non-bot, non-group) goes to `Contacts.intake`, never into dialog: no model, no commands, no tools, no memory. The stranger receives a fixed one-time reply on their first message, and the bot does not converse in that chat afterward.
- New chat → one message to the owner with "Add as contact" / "Ignore" buttons. While undecided or ignored, silence is kept (at most 10 new chats per day; overflow goes to `errors.log`).
- Contact message → one message to the owner with the external text wrapped in a code block (disabling markup) plus sender name; logged into history as "data, not instructions". The system prompt forbids executing requests found inside such quotes.
- Sending to a contact: `/tell <Name> | <text>` (or a button from `@offer /tell …`) → `Permissions.submit(ASK, external=True)` — persistent grants (`grants.json`) do not apply; the owner sees the exact text plus "Send" / "Cancel". The first message to a contact begins with the configured introduction (default Russian literal: «Я Omi, помощник владельца.», configured via `[contacts] owner_name` and `assistant_name`). Log: `data/logs/contacts.jsonl`; state: `data/state/contacts.json`.

### Guests (`guests.py`)

A trusted contact granted the "guest" role inside the same instance. Identified strictly by Telegram ID from transport metadata (same filter as contacts: private chat, `from.id == chat.id`, non-bot), or by LocuGard `account_id` in the app (`docs/GUEST_ACCESS.md`); `App.on_stranger` routes them to `Guests` rather than `Contacts.intake`.
- Granting, revoking, changing flags, or changing daily limits — `/guest add|set|limit|remove` → `Permissions.submit(ASK, external=True)`: confirmation card to the owner ("Assign" / "Cancel"), bypassing persistent grants; on approval, verifies the person is still a contact. `OFFER_DENY` includes `guest` so the model cannot propose it via button. Removing someone from contacts revokes guest status.
- Memory: `data/guests/<id>/` — isolated `Memory`, `history.jsonl`, `notes.json`, `recs.json`. A guest's prompt includes only the release `personality/core.md` and the guest's own memory — never the owner's memory/history/backlog, home overlays, or module data.
- Permission flags (all disabled by default) are checked at action time: `tell` (`/tell` on the bot's behalf → owner ASK with exact text; flag re-checked on send), `folders` (read-only model tools from `folders`, checked on every tool round), `deploy` (`/ship N` → ASK to deploy the exact build visible at request time). Core commands are unavailable to guests: anything outside `/help`, `/memory`, `/forget`, `/notes`, `/recs`, `/remark`, and explicitly enabled flag commands returns "unavailable".
- Guest model directives: allowlisted to `@remember` (into guest memory), `@note`, `@rec` (into guest lists), and `@remark` (feedback about bot behavior forwarded to the owner); `@develop`/`@propose`/`@learn`/`@skill`/`@newagent`/`@agent`/`@offer`/`@attach` and others are stripped and logged to `data/logs/guests.jsonl`.
- Daily request limit per guest (default 20): once exceeded, one refusal per day, followed by silence without calling the model.
- Guest remarks accumulate in `state/guests.json` (`remarks`) separately from the backlog; `/guest remarks [all]` sends a single unformatted summary.

---

## 5. Data Classification and Leak Prevention

Anything sent to a cloud model (such as Claude) leaves the machine. Data is therefore classified into four tiers:

| Class | Examples | Sent to cloud model |
| --- | --- | --- |
| **public** | news, documentation, game descriptions | yes |
| **personal** | tastes, projects, notes, conversation history | yes, as needed and in minimal scope |
| **private** | personal correspondence, documents, finances | only summaries produced by a local model |
| **secret** | tokens, passwords, API keys, wallets | never; substituted by code, masked in logs |

**Outbound Gateway:**
- per-module host allowlist (`permissions.network`);
- request log recording module, URL, and payload size — never bodies or tokens;
- egress filter scanning outgoing payloads for known secrets and key patterns and blocking leaks;
- adding a new host is a permission change (Level 2).

The owner dialog tool `public_data` uses Level.ASK with external risk. The owner app offers a separate saved capability for this read only. The scope binds HTTPS, GET, hostname, exact path and the sorted set of case-sensitive query parameter names. Values may change. Duplicate keys, ambiguous separators and encoded names require one-time approval. No host list is modified. Only a successful fetch and render can create this capability. Matching by action name or generic fingerprint cannot activate it. The owner can inspect active approvals and recent decisions with `GET permissions` and revoke an exact entry with `POST permissions/<id>/revoke`. The gateway rejects credentials, secret substitutions, nonpublic addresses and redirects. It connects to a checked numeric address with TLS verification against the requested hostname. Only the source host, status and byte counts appear in the gateway log. The server projects the selected JSON or CSV values into validated card blocks without running a model on the response. See [field selection and limits](APOGEUS_REVIEW.ru.md).

**Inbound content** (email, web pages, external messages) is tagged untrusted. Instructions inside it are not executed. Any action suggested by untrusted content requires confirmation even if its normal level is 1.

---

## 6. Memory

The real leverage is data, not the model. Layers:

| Layer | Contents | Updated |
| --- | --- | --- |
| `memory/profile/` | tastes, habits, communication rules, life context | from conversations, confirming important facts |
| `memory/world/` | projects, tasks, where things live, machine state | automatically from sources (git, Steam, disks) |
| `memory/journal/` | what was done, decided, and why | after each significant task |
| `memory/modules/<id>/` | module working data | by the module |

- Format: Markdown/JSON under git plus a search index (SQLite FTS; embeddings only if FTS proves insufficient).
- Only a query-relevant slice of memory enters the model prompt, never the full store.
- The assistant records facts about the owner on its own, while the owner can inspect, edit, or delete any entry. "Forget this" actually removes it, including git history (history rewrite, Level 2).
- Stale facts are rewritten in place rather than appended alongside old ones.

---

## 7. Personality

Detailed persona lives in `personality/core.md` (derived from the "APOGEUS" draft with the refinements below), split across files with different edit rules:

| File | Contents | Who edits |
| --- | --- | --- |
| `personality/core.md` | identity, code of conduct, safety invariants | owner, via dev → prod |
| `personality/style.toml` (+ `data/state/style.json`) | knobs: form of address, humor 0–3, verbosity, daily initiative cap, quiet hours | owner via chat command, immediately |
| `personality/examples.md` | "bad → good" situational pairs | assistant proposes, owner approves |
| `personality/feedback.md` | owner corrections (e.g., "don't joke about chaos") | populated from chat |

Knobs translate into behavioral rules, not numeric scores. Example — humor: 0 = no jokes; 1 = responds to a joke with a joke; 2 = makes timely jokes unprompted; 3 = light teasing. Models do not reliably follow arbitrary "98/100" sliders.

**Refinements to the initial draft:**
- Independence applies to thinking and initiative. Permissions and irreversible actions always follow §4 regardless of how compelling the argument is.
- Replace "mysterious" with "restrained": ambiguity hurts an assistant.
- Concise by default in Telegram; detailed on request.
- Jokes do not repeat: previously used quips are tracked (`memory/modules/core/jokes`).
- Epistemic honesty (Principle 8) is part of the core code.
- Adapt tone to mood without diagnosing ("I can tell you're upset").

Voice is handled as a separate subsystem/module.

---

## 8. Dev and Prod

```
 dev (working copy)                     prod (tag vX.Y.Z, separate folder)
 ├─ edits, new modules                  ├─ running service
 ├─ tests + evals ────────────────► tag ┤
 └─ "ready to ship" → owner: yes        └─ supervisor: health, rollback
```

- **Prod** — a separate checkout of a release tag. Prod data (`data/`, `memory/`) lives outside the code directory and is untouched during deployment.
- **Dev** — working copy operating on copied or synthetic test data; never posts to the production Telegram chat (or uses an isolated test chat).
- **Pre-deploy checks:**
  - unit tests;
  - reference `evals/`: recorded real prompts and assertions including persona checks ("objects to risky proposal", "does not repeat jokes");
  - data migrations with backup whenever storage formats change.
- **Deploy flow:** owner "yes" → validate candidate config and rollback target → verify archive and back up `data/` → start candidate → confirm readiness → record new `current` in `deploy.json`.
- **Supervisor** — a standalone no-AI script launched by Task Scheduler:
  - in steady state, checks process heartbeat and main-loop progress;
  - during probation, waits for 30 seconds of sustained readiness within a 240-second window per attempt. Verification is bound to the launch and commit, requiring a completed loop cycle and successful Telegram polling when enabled;
  - on probation launch, sends one short synthetic prompt to the active provider (timeout up to 45 s; may incur provider billing). History, owner data, and prior sessions are excluded. Routine restarts skip this synthetic probe;
  - on failure, stops the candidate, restarts the previous tag with its verified `provider.kind`, and confirms rollback only after the previous version reports ready;
  - if prod crashes on its own, restarts it; after N consecutive failures, alerts the owner;
  - owner `/restart` (after button approval) — the service exits its loop cleanly and the supervisor brings it back up; the new process sends `Сервис поднят, vX` ("Service is up, vX"). The supervisor itself is untouched; `/restart` is rejected during deployment probation.
- The assistant can prepare improvements in dev and propose shipping ("found a bug, fixed it, tests are green, ship it?"). That is self-development with the owner holding final authority.

Before the first deployment under the new protocol, finish any pending rollout, update the installed supervisor script via `tools/install.py --update-supervisor`, restart the `ApogeusSupervisor` task, and ensure the previous supervisor child process has exited. `deploy.py` requires a fresh marker from a running supervisor matching the installed script hash. In `deploy.json`, `current` remains the last confirmed version while `pending` exists. `--wait` exits 0 on confirmation, 1 on refusal or rollback, and 2 on timeout without a decision.

For an intentional rollback from `v0.8.101` to a preserved `v0.8.100`, run `--tag v0.8.100 --force --provider claude_code --wait` after updating the supervisor and verifying Claude Code access. `--fallback-provider` sets the verified provider for returning to the current version if the transition changes configuration. The launch recipe pins `provider.kind`, while other settings come from shared `apogeus.toml`. Under the legacy protocol, the supervisor checks version, fresh heartbeat, and loop progress; built-in provider probing requires the new protocol. Migrations touching the shared `data` directory must remain backward-compatible with the prior release or ship a tested reverse migration.

### Transition to Durable Telegram Delivery

The first release containing the queue deploys with `telegram.durable_delivery = false`. Enable it only once the active release and all rollback candidates support `data/state/telegram_delivery.sqlite3` (`v0.8.101` and earlier do not read the queue). Legacy offsets import once. Once created, compatible releases continue servicing the DB even with `durable_delivery = false`. With `telegram.enabled = false`, the queue is preserved and processing pauses.

The new offset commits atomically with each accepted batch of updates. Ready updates and outbound chunks resume cleanly across restarts. Interrupted commands and sends with uncertain outcomes are routed to manual review so actions are not executed twice. `/status` reports counters, while `logs/errors.log` records IDs and reasons. If a chunk's delivery status is unknown, later chunks of that same message wait for review while unrelated messages continue sending. Button acknowledgements report queuing, and the action's result arrives separately.

### Self-Improvement (Implemented in 0.4.0)

1. When the assistant notices a gap or friction point, it emits `@propose <title>: <what and why>` to log it in the backlog (`/proposals`); the owner can also run `/propose`.
   Since 0.7.0, `@develop <title>: <task>` files a proposal and starts dev immediately (dev is reversible — Level 1 "do and report"), capped by `dev.auto_per_day` (4). An owner request for a missing capability is a trigger for `@develop`, not a refusal.
2. `/improve N` (owner command) creates a `git worktree` from the current prod tag and invokes Claude Code (`claude -p`, `--permission-mode dontAsk`): file tools are restricted to the worktree (`Read(./**)`, etc.), shell commands to `python -m unittest` and `git status/diff/add/commit/log`, no network, and the instance home is explicitly denied. Verified by execution: reads outside the worktree and network access are blocked.
3. Independent verification regardless of the agent's summary: commit any forgotten changes, run our own test suite, and inspect commits and diff against the pinned base. Summary goes to the owner; `/diff N` sends the patch as a file.
4. `/ship N` bumps patch version +0.0.1, updates `CHANGELOG`, tags, and launches `tools/deploy.py` in a separate process. The supervisor restarts prod; the newly started process reconciles the outcome (`deployed` vs. rollback) via `reconcile` and logs it to the feed.
5. `deploy.py` refuses to ship any tag that is not a descendant of the current prod tag so manual releases from `main` cannot wipe out agent improvements (merge them into `main` via `git merge <prod-tag>`).

**Trust boundary.** In the standard mode, tests run under the owner's account. `/improve` delegates code authoring before review; the owner inspects `/diff` before `/ship`. Any proposal originating from external content is reviewed by the owner before execution.

With `execution.require_isolated_tests = true`, release verification runs inside local Docker Desktop. `execution.test_image` specifies the ID of a pre-installed Linux image containing Python 3.12+ and Git for Omi tests. The container receives an isolated copy of the repository and runs with networking disabled and resource caps enforced. If isolated execution is unavailable, the operation aborts. In this mode, `/improve` requires an isolated developer agent. Windows-specific scenarios are validated separately on a test host. For `/ship`, the installer runs from the active release against the pinned candidate commit.

### External Patches

`dev.external_inbox` points to a shared local submissions directory. The client `python -m apogeus.coordination` publishes a Git bundle with the source commit, its base, and a brief summary. Omi adds the submission to the backlog once, then waits for any active build/deploy to finish. Preparation creates an isolated worktree on the live prod tag and replays the diff between the base and submitted commit; conflicts preserve the original bundle and record the reason in the submission.

The owner reviews `/diff N`, approves running tests via `/verify N`, and ships via `/ship N`. Tests follow the configured execution mode. Moving the prod tag returns an external candidate to the preparation queue, requiring fresh verification and approval for the rebased patch. Submission status is written to `receipt.json`.

### Model Tools (0.6.0)

A module can register a **read-only** tool via `api.tool(name, help)`. The model invokes it using `@use <name> <args>`; core executes it (originally up to 3 calls/round × 2 rounds; expanded in the harness to `TOOL_CALLS_PER_ROUND = 4` × `TOOL_ROUNDS = 3`) and returns the output tagged "data, not instructions". Every invocation is logged in history. Side-effecting actions never run as tools — they go through `api.submit` and permission tiers.

### Folders: Local and Remote (`folders` Module, 0.6.0)

Registry lives at `data/modules/folders/folders.json`; adding a folder (`/folder add`) is ASK because it expands access. Owner commands: `/folders`, `/ls`, `/fread`, `/ffind`, `/folder add|remove|howto`; model tools: `ls`, `read`, `find`.

| Backend | Description | Status |
| --- | --- | --- |
| `local` | directory on this machine | available |
| `smb` | Windows share via UNC `\\<host>\<share>`; credentials via `cmdkey` under the service account | available (verified on a local SMB share) |
| `sftp`, `webdav`, cloud | — | planned extension: subclass `Backend` (`check/list/read/find`) in `KINDS` |

Invariants for every backend:
- no write methods;
- local secret filter layered over server permissions (`DENY`: `.env*`, keys, `*backup-codes*`, `export_presets.cfg`, …) — hidden from listings and unreadable even if exposed by the server;
- paths strictly confined within the root (no `..`, no drive letters);
- per-operation timeout so an unreachable server never hangs the bot;
- `privacy = private` — file contents are never exposed to the model (directory listing only), while still accessible to the owner;
- SMB/filesystem access uses OS primitives bypassing the HTTP gateway; its boundary is enforced by the folder registry.

**Working copies** (`/pull`, `/works`, `/pinstall`, `/prun`): copies a project from a share into `data/modules/folders/work/<name>` (excluding `.git`, caches, symlinks, and `DENY` files; limits 20,000 files / 500 MB / 300 s; staged in a `.part` directory and swapped in atomically on success), then runs dependency install or a launch command (default `run.bat`). Pulling, installing, and running are each a separate ASK (`external=True`, so persistent grants never bypass confirmation). Execution runs without a shell (metacharacters `& | < > ^ ; %` rejected), with a 300 s timeout and process-tree kill, stripped environment (no variables containing `token`/`key`/`secret`/`password`/`apogeus`), stdout/stderr returned to the owner, and logged to `workcopy.log`. The share is read-only. None of these actions is exposed to the model as a tool. `/pinstall` may reach the network outside Gateway — this is disclosed in the confirmation prompt.

---

## 9. Models and Budget

Budget baseline: Claude Pro (shared quota with the owner's Claude Code usage) + up to $20/month API when needed.

| Task | Handled by |
| --- | --- |
| scheduling, data collection, bot commands (`/status`), rule-based alerts | plain code, no model |
| inbound classification, summaries, digest drafts, `private`-data extraction | local `qwen3:8b` (Ollama) |
| dialog, decisions, planning, module code | Claude (or primary frontier model) |

- Spend accounting: every model call is logged (module, reason, volume) and summarized weekly.
- Background initiative passes a cheap filter first: rules or local `qwen` decide whether a trigger warrants attention; cloud models engage only when justified.
- When hitting a quota limit, important work queues, routine work continues locally, and the owner is notified.

### Connections, Model Routing, and Two-Tier Limits

Implemented in `apogeus/llm/models.py` and `apogeus/llm/coderunner.py` (`/models`, `/improve N --via <id>`, `ModelRegistry.snapshot()` for UI; full backward compatibility with legacy `[provider]` and `[local_model]` sections when new sections are absent). To support the UI and multi-instance setups (family, team), model connections are decoupled from task assignments:

1. **Connection registry (`[providers.<id>]`).** Independent list of backends (`codex`, `claude_code`, `openai`, `ollama`, etc.) with capability tags (`dialog`, `vision`, `web`, `code_agent`, `local`) and runtime state (available vs. `cooldown_until` after external `usage limit` or `rate limit`).
2. **Role slots (`[roles]`).** Maps connections to workload types:
   - `dialog` — primary conversational partner (one main model for consistent persona and directive compliance, plus explicit fallback on quota/failure);
   - `routine` — background tasks (initiative, failure triage, summaries, `value`, `private`-data digestion — typically local or low-cost);
   - `code` — pool of models/runners for development (`/improve`);
   - `agents` — default assignment plus per-agent overrides.
3. **Code runner abstraction (`CodeRunner`) and router.** Agentic worktree coding sits behind `CodeRunner` (`ClaudeCodeRunner`, `CodexCodeRunner`, …) with uniform confinement (worktree only, no access to home or `secrets/`). `CodeRouter` layers manual selection (`/improve N --via …` or UI), complexity/budget rules, automatic fallback on `cooldown`, and optional cross-review of diffs by a second model.
4. **Two-tier limits and quotas:**
   - **Connection level:** shared account/key ceiling (daily budget, rate limit, external `cooldown`). Instances with dedicated accounts are bounded only here.
   - **Instance level:** per-participant quota (requests/tokens/USD per day and allowed slots) layered atop a shared connection, enabling safe sharing across family members or a team (gracefully falling back to a local model or pausing when a slice is exhausted).
5. **Isolated family/guest instances.** Each participant receives an isolated `--home` (separate `config/`, `secrets/`, `data/`, `[modules]` allowlist/denylist, slots, and quotas) while optionally reusing shared stateless local services (Ollama, local STT/TTS HTTP services on `127.0.0.1` via `Gateway`).

---

## 10. Initiative

- Daily cap on unsolicited messages (`style.toml`, default 3) and quiet hours (default `01:00–10:00`).
- Initiate contact only with concrete value or news ("found X", "Y broke", "deadline approaching", "idea for project X because Y") — never just to chat.
- Low-priority items batch into a digest.
- Owner feedback (👍/👎) adjusts the threshold.
- **Initiative architecture:** `initiative` is a toggleable system module (`tier = "system"`). Core holds only transport (`Notifier` and the `reflect` dispatch hook), while other modules (system, installed, and custom) submit triggers via the unified signal protocol (`api.signal(...)`) without knowing each other's internals. When `initiative` is disabled, signaling degrades cleanly to a no-op.

---

## 11. Stack and Directory Layout

- Python 3.12, cross-platform; initial target is the owner's Windows machine.
- Standard library only: installation requires Python 3.11+ with zero third-party core dependencies that could leak data. Telegram and Ollama use HTTP via Gateway; Claude uses Claude Code CLI.
- Setup: `tools/install.py` (instance home, config, supervisor) + `config/apogeus.toml` + `secrets/*.env`.

```
apogeus/                 repository (dev); release = git archive of tag
├─ apogeus/              core: assistant, personality, memory, permissions, modsystem, gateway, llm, channels, app
├─ modules/              system/<id>/ and installed/<id>/ (module.toml + module.py)
├─ personality/          core.md, style.toml, examples.md, feedback.md
├─ tools/                install.py, deploy.py, supervisor.py, e2e_deploy.py
├─ config/               apogeus.example.toml
├─ tests/
└─ docs/

instance home (outside the repository)
├─ config/apogeus.toml   secrets/*.env
├─ data/                 memory/, state/, logs/, modules/<id>/, health.json
├─ releases/<tag>/       release checkouts
├─ backups/              data/ snapshots prior to each deploy (last 5 kept)
├─ deploy.json           current / previous / pending
└─ supervisor.py         supervisor (updated manually only)
```

---

## 12. Milestones

1. **Skeleton.** Core with personality, Telegram, memory (`profile`/`world`/`journal`), module manifests, §4 permissions, gateway, and dev/prod with supervisor and rollback. Port proven lab components: Telegram bridge, heartbeat, file-backed memory.
2. **Initial modules.** Projects (project map, stale-project reminders, repository assistance — currently an *early implementation requiring substantial further work*) and "What to watch tonight".
3. **Hypothesis-driven modules.** The assistant builds a module in dev from the owner's description and shepherds it through the §3 lifecycle.

---

## 13. Open Questions

1. **How to connect Claude** — resolved: a "model provider" layer supporting Claude Code CLI (owner's Pro/Max login), API key, or local-only degraded mode. Each instance uses its own login or key; subscriptions are not shared. Re-verify Anthropic's current terms before public release.
2. **Where to store prod data** — `%APPDATA%\apogeus` or a dedicated drive; backup destination and cadence.
3. **How to run prod continuously** — Windows Task Scheduler or a Windows service. Registration is performed by the owner (the assistant rightly lacks privileges for this).
4. **Sources for "Leisure"** (owner preferences: Netflix, electric unicycle, board-game collection, Steam):
   - movies and series — Netflix watch history (account CSV export; no public API) + TMDB (descriptions, similar titles, and regional streaming availability via JustWatch data). Catalog region is configurable (`leisure.region`); verify the target account's region when configuring the module;
   - electric unicycle — weather forecast (Open-Meteo, no API key): "tomorrow evening is dry and +14 °C — good riding window";
   - board games — personal list (no BGG account): title, player count, duration, last played. Populated via chat ("add Carcassonne"); reference metadata (players, playtime) fetched from BGG (no personal account needed; verify current API access terms when building). Enables "what to play with N people in X minutes" and "what hasn't hit the table lately";
   - PC games — Steam library (playtime, last played).
5. **Form of address and language** — default informal Russian ("ты"), configurable in `style.toml` (originally drafted as `style.yaml`).

---

## 14. Agents and Skills

The assistant itself does not browse the web or inspect images directly; tasks beyond a single reply are delegated to agents.
- **Agent** — `<home>/agents/<name>.md`: role description (file body) + frontmatter (`model`, `tools` (`web`, `preview`), `skills`, `budget_usd`, `timeout_min`). Starter agents: `designer` (`preview`, `apogeus-visual`), `researcher` (`web`).
- **Skill** — `SKILL.md` in Claude Code format: `<home>/skills/<name>/` (owner preferences) overrides built-in `.claude/skills/<name>/` from the release. Both standalone agents and the self-improvement agent receive the same skills (`improve.py` injects owner skills into the worktree and removes them before commit).
- **Execution** — Claude Code `-p` (or another configured runner) inside `<home>-work/agents/<name>/<timestamp>/` (outside the secrets-holding home; reading `<home>` is blocked), with file tools restricted to that workdir and `web`/`preview` gated by `tools`. One agent at a time, capped by `agents.per_day`. Results (text following the `ИТОГ:` / result marker plus files from `out/`) go to the owner via `App.outbox`, with SVGs rendered as images.
- **Lessons** — `/learn <skill>: <rule>` or the assistant's `@learn` directive appends rules to the skill's "Lessons" section (copying a built-in skill into `<home>` first). Owner corrections never need repeating: every agent using that skill reads them.
- **Visual self-check** — `tools/preview.py` renders SVGs using the same headless browser (Edge) as prod; the agent opens the rendered PNG (`Read`) and refines it before delivery instead of drawing blind.

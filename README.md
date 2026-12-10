

https://github.com/user-attachments/assets/d8853ea8-de33-4fbb-a516-b80b12df37b2

# Apogeus

*Read this in other languages: [Русский](README.ru.md)*

**A self-hosted personal assistant built around one conversational core, persistent memory, explicit permission guardrails, and lifecycle-managed modules.** The core runs on the Python 3.11+ standard library with zero third-party runtime dependencies, and ships with a default assistant name of `Omi` (configurable via `contacts.assistant_name` in `<home>/config/apogeus.toml`).

> **Status: Beta.** Apogeus is currently in **Beta** and under active development. **Projects** (`/pm`, `/api/v1/workspace*`) is an **early implementation** that still requires substantial work.

[Download the Windows or Android app](https://github.com/skvipers/apogeus-app/releases) · [Download optional modules](https://github.com/skvipers/apogeus-modules/releases)

## Key Features

- **Python 3.11+ stdlib core & clean instance separation**: the core has no third-party dependencies (`dependencies = []`). Configuration, memory, personality overlays, secrets (`<home>/secrets/*.env`), and custom modules live in the instance home directory, separate from the release code.
- **Explicit permissions & secret-safe network gateway**: side-effecting and external actions go through `Permissions.submit` with risk levels and owner confirmation (`One time` / `Always` / `Cancel`; high-risk and external actions always require confirmation). Outbound module requests go through an allowlisted `Gateway` with `{secret:NAME}` substitution so secrets never enter prompts, logs, or child process environments.
- **Multi-channel access**:
  - **Terminal console (`chat`)** with `Midnight Instrument` (dark) and `Domestic Computing` (light) palettes, multi-line input, history, background reports, and file attachments.
  - **Optional local Owner Channel (`bridge/`)**: HTTP/WS API with SQLite idempotency, direct per-device owner token authentication or LocuGard sign-in, isolated guest chat endpoints, and companion app release serving (`/releases/`).
  - **Messengers**: Telegram and Discord channels with durable delivery queuing, reactions, and reply context.
- **Multi-provider LLM & agent routing**: connect `claude_code`, `codex`, `openai`, `ollama`, `gemini`, `opencode`, `antigravity`, `kimi`, `acp`, or `echo` across roles (`dialog`, `routine`, `code`, `agents`) with usage tracking, limits, cooldowns, automatic fallback, and managed ACP Registry installation/auth (`/models`).
- **Memory, personality & first contact**: layered Markdown memory (`profile`, `world`, `journal`) with SQLite FTS search, customizable tone and quiet hours, and an in-chat First Contact onboarding flow (`/intro`) with character preview and live readiness checks.
- **Modules** include protected system modules such as Nano Brain, optional modules, and instance-specific forks. The beta includes five optional modules for download. See [module installation and updates](docs/MODULES.md#installing-verifying-and-upgrading).
- **Voice & document attachments**: local STT and TTS (including a warm CosyVoice worker and Silero), in-app voice conversations, image/file handling, SVG-to-PNG rendering, and page-indexed PDF reading and phrase search.
- **Delegated agents, skills & self-improvement**: run agents (`/agent`) with reusable skill packages (`/skills`), manage backlog-driven self-improvement (`/improve`) in isolated git worktrees, and deploy releases via `tools/deploy.py` and the standalone watchdog (`tools/supervisor.py`) with rollback.
- **Projects (`/pm` — early implementation)**: cross-machine project folders, threads (`thr_*`), project templates (`/pm templates`, `/pm new --template ...`), exclusive folder write locks, portable handoff between models/machines, file/Git inspection, and `--patch` verification. *This subsystem is an early implementation and still requires substantial work.*

## Quick Start

### 1. Local Terminal Console (`chat`)

To talk to Apogeus locally from source, you need **Python 3.11+** and access to a configured model provider. For example, with an installed and authenticated Codex CLI:

```powershell
python -m apogeus --home .preview/first --provider codex chat
```

`chat` starts a local Apogeus instance in the specified home directory. Use a separate home directory when testing alongside a running service. To try the console without a model account, use the built-in `echo` provider:

```powershell
python -m apogeus --home .preview/terminal --provider echo chat
```

Or run a single-turn check with `echo`:

```powershell
python -m apogeus --home .preview/omi --provider echo say Hello
```

Send regular messages or invoke core commands. For example, `:commands project` searches commands related to projects, `/pm` opens project management, `/agents` lists agents, and `/models` shows model connections. Available operations depend on your instance configuration.

| Action | How to run |
| --- | --- |
| Resume a conversation | Open the same instance home. `:history` displays the last 20 entries of the shared core history. |
| Send a multi-line task | Type `:paste`, enter or paste your text, and finish with `:send` on its own line. Cancel with `:cancel`. |
| Pick an action or answer a permission request | Type `:pick N` using the number shown below the reply. |
| Receive background work results | Reports appear between prompts. Type `:refresh` to check manually. Paths to received files are printed in the terminal. |
| Read a PDF | Type `:attach "path/to/document.pdf"`, then ask a question. You can ask to find a phrase and cite the page number. |
| View help or exit | `:help` lists terminal commands; `/help` lists core commands. Exit with `:quit`, an empty line, or `Ctrl+C`. |

The `Midnight Instrument` palette targets dark terminals. For a light terminal, pass `chat --theme domestic`. When output is redirected or `NO_COLOR` is set, the console falls back to plain text.

`/pm templates` lists starter project layouts. For example, `/pm new "Weather Forecast" --template module` creates a folder with a sample module, instructions, and full copies of its skills. `/skills` opens the skill catalog, and `/agent researcher --skills apogeus-visual Check the brief` attaches a skill for a single task. See [docs/PROJECT_TEMPLATES.md](docs/PROJECT_TEMPLATES.md) for custom templates and skill sources.

### 2. Direct Connection from the Owner App

1. Install the Owner Channel dependencies into the service Python interpreter:
   ```powershell
   python -m pip install -r bridge/requirements.txt
   ```
2. Initialize the instance home with a local Owner API and device token:
   ```powershell
   python tools/install.py --home <dir> --local-channel
   ```
   The installer prints the path to the generated token file. A newly created home uses `echo` until you choose a model.
3. Run from source with:
   ```powershell
   python -m apogeus --home <dir> run
   ```
   For a supervised installation, follow the release deployment commands printed by the installer.
4. On the same computer, open the companion app, select **Direct connection**, and use the sign-in settings gear to confirm the server address `http://127.0.0.1:8766`, and paste the token from `secrets/owner-<id>.token`. After signing in, the main chat opens and the first card lets you pick a model connection and verify that it responds.

By default, the server listens only on the local machine. To connect from another computer or phone, configure `host` along with `certificate` and `private_key` for HTTPS in `config/owner-channel.json` and restart the service. On the client device, enter the server's HTTPS URL matching the trusted certificate. Create a separate token for each additional device with:

```powershell
python tools/install.py --home <dir> --add-owner-device
```

To revoke a device, delete its `config/owner-devices/<id>.sha256` file.

### 3. Sign-In via LocuGard

If your instance uses LocuGard, keep its channel configuration and select **LocuGard** in the app. For a new installation in this mode, create the instance home without `--local-channel`. In `config/owner-channel.json`, configure `host`, `port`, the service HTTPS origin in `identity_origin`, and paths for `ca`, `service_key`, `certificate`, and `private_key`. After starting the service, open the settings gear on the sign-in screen, save the Apogeus channel and LocuGard HTTPS addresses, then pair the device in your browser. Both sign-in methods open the main chat.

### 4. Binding the App to the Projects Machine

In **Projects**, the `main` machine represents the computer running the Apogeus core. If the graphical app runs on that same computer, set `server_device_id` under `[workspace]` in `config/apogeus.toml` before the app registers in the machine list for the first time. Get the identifier from `device_id` in an authenticated `GET /api/v1/session` response for that device (with direct connection, it is also `<id>` from its `owner-<id>.token` filename). After restarting the service, registering that device binds it to the free `main` record. Other devices receive separate machine records even if hostnames match.

On upgrades, saved device bindings take precedence over the config setting. Renaming a computer preserves its projects and models. Legacy machine records without a `device_id` keep their existing bindings. If the app is already registered as a separate remote machine, its identifier continues to refer to that machine. Verify the binding in `GET /api/v1/workspace` via `server_machine_id` and `current_machine_id`.

### 5. First Contact in Chat

On first sign-in, choose **Get acquainted** or **Start without setup**. If the primary model is not ready yet, an in-chat card helps connect and test it. Run `/intro` at any time to reopen First Contact.

You can set the assistant's display name (`contacts.assistant_name` in `config/apogeus.toml`, defaulting to `Omi`) and how it addresses you. In **Try character**, adjust humor and verbosity and send a few test prompts to the model. **Routine** configures initiative and quiet hours. Every optional step can be skipped or resumed later.

Before the first task, the readiness card reports live checks for the core, model, memory, profile, and routine. Suggested starter tasks include a project, daily plan, note, or music; folders and devices are connected when you choose the relevant task, or you can immediately send a regular message.

Onboarding cards remain in chat history. The Operator Guide in app settings contains the manual, technical passport, rules, and initial onboarding record (re-running `/intro` preserves the original record).

## Updating

If devices reach the server through a DNS name or reverse proxy, set `release_origin` in `<home>/config/owner-channel.json` to the public HTTPS address of the Apogeus channel (for example `https://assistant.example:8766`) and restart the service. The release feed uses this address for Windows and Android download links.

- **Companion app**: open **Settings → App → Updates → Check for updates** to view the installed version, available build number, and release notes. Click **Update** and confirm installation via the Windows or Android system installer (an update button also appears in the main chat when a new build is available). Keep the same device profile and install the package over the previous version.
- **Apogeus core**: for a supervised instance home, run:
  ```powershell
  python tools/deploy.py --home <home> --tag <release-tag> --wait
  ```
  Deployment verifies the release, backs up `data/`, and switches the active code under `releases/` after readiness checks pass. Configuration, history, memory, notes, and attachments stay intact in the instance home.

## Documentation

- [Feature verification](docs/FEATURES.md) tracks user-visible results, repeatable checks and open gaps for the next beta.

- [docs/PROJECT_MAP.md](docs/PROJECT_MAP.md) — code map, data flows, task-to-file routing, large-file landmarks, and `bridge/` HTTP/WS routes.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — system architecture, core principles, module tiers, permissions, memory, gateway, and watchdog.
- [docs/MODULES.md](docs/MODULES.md) — subsystem and module specifications.
- [docs/PROJECT_TEMPLATES.md](docs/PROJECT_TEMPLATES.md) — project templates, skill catalog, and per-task skill selection.
- [docs/GUEST_ACCESS.md](docs/GUEST_ACCESS.md) — guest sign-in contract for LocuGard and the companion app.
- [docs/HARNESS.md](docs/HARNESS.md) — model harness, tool tracing, loop detection, failure classification, and evaluations.
- [docs/GLOSSARY.md](docs/GLOSSARY.md) — glossary of project terms.
- [AGENTS.md](AGENTS.md) — repository guide, invariants, and verification commands for AI coding agents.
- [CHANGELOG.md](CHANGELOG.md) — full release history.

*Notes:* This codebase originates from Aethon at commit `de9cb62`. Isolated family accounts are planned for the future.

## License

Apogeus is distributed under the **Apogeus Source-Available & Small Business License (v1.0)** (a Source-Available / Fair-Source model similar to *PolyForm Small Business*):

- **Free** for personal, educational, research, and non-commercial use, open-source projects and non-profit organizations, and small businesses/startups with fewer than 20 employees **and** less than $1,000,000 USD in annual gross revenue.
- **Larger companies** are expected to support the project through recurring sponsorship, donations, or a commercial license agreement.
- Offering this software as a competing hosted SaaS or managed service to third parties is not permitted without prior written permission.

See [LICENSE](LICENSE) for full terms.

The downloadable `cinema`, `experiments`, `leisure`, `newspaper`, and `reminders` modules are distributed under the [MIT License](LICENSES/MIT.txt). Each module ZIP includes the license.

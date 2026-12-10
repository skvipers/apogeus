# Glossary: Owner Phrasing → Codebase Identifiers

Consult this glossary when a task is phrased in the owner's original Russian terms rather than code identifiers. Words are matched by prefix (for example, `погод` matches *погода*, *погоды*, *погодой* — weather). Whenever you encounter a new owner term that had to be mapped to code, add a row here.

Validated on 2026-11-06 across 23 backlog tasks: locating the primary file from task text without the glossary performed roughly at the "largest files first" baseline, whereas using the glossary performed noticeably better (`claude-lab`, `experiments/glossary-search`).

| Owner term (Russian) | English meaning | In code |
| --- | --- | --- |
| сторож | supervisor / watchdog | `tools/supervisor.py` |
| пульс | heartbeat / health | health, heartbeat (`health.json`) |
| дом | instance home | home (`--home`, `<home>`) |
| досуг, покатушки, настолки | leisure, rides, board games | `modules/leisure` |
| погода | weather | weather (`modules/leisure`) |
| музыка, плейлист | music, playlist | `modules/music`, playlists |
| заметки | notes | `modules/notes`, note |
| рекомендации | recommendations | `modules/recs`, rec |
| постер, фильм, кино | poster, movie, cinema | `modules/cinema`, tmdb |
| папки, файлы | folders, files | `modules/folders` |
| карточка, картинка | card, image | card, svg, png, `apogeus/media/attachments.py` |
| рендер | render | render, `attachments.py` |
| кнопки | buttons | buttons, callback |
| выкатка, релиз | deploy, release | deploy, ship, tag (`tools/deploy.py`) |
| откат | rollback | rollback |
| бэклог, предложение, разработка | backlog, proposal, development | proposals, propose, `apogeus/selfdev/improve.py`, worktree |
| самоанализ, поправки | self-review, feedback | `modules/selfreview`, feedback |
| личность, стиль, промпт | personality, style, prompt | `apogeus/personality.py`, style, build_prompt |
| память, помнить, забыть | memory, remember, forget | `apogeus/memory.py`, remember, forget |
| разрешения, подтверждение | permissions, confirmation | `apogeus/permissions.py`, ASK, `/yes` |
| сеть, секреты | network, secrets | `apogeus/gateway.py`, secrets |
| реакции | reactions | reaction |
| дайджест, утро, сводка | digest, morning, briefing | calendar and Leisure weather windows, `/briefing` |
| напоминания | reminders | `modules/reminders` |
| инициатива | initiative | `modules/initiative` |
| эксперимент, песочница | experiment, sandbox | `modules/experiments`, sandbox |
| агент | agent | `apogeus/selfdev/agents.py` |
| скилл, навык, урок | skill, lesson | skills, learn |
| вложение, фото | attachment, photo | attachments, sendPhoto |
| сообщение, телеграм | message, Telegram | message, `apogeus/channels/telegram.py` |
| меню, команда | menu, command | menu, commands, setMyCommands |
| проект | project (early implementation) | `apogeus/selfdev/workspace.py` |
| модуль | module | `apogeus/modsystem/`, manifest (`module.toml`) |
| ошибки, журнал, история | errors, log, history | errors, failures, log, history |
| модель | model | providers, ollama, claude |
| разметка, текст | markup, text | `apogeus/channels/tgformat.py`, markup, html |
| длинное (сообщение) | long (message) | split |

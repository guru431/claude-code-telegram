<p align="center">
  <img src="docs/icon.svg" alt="Claude Code Telegram" width="88" height="88">
</p>

<h1 align="center">Claude Code Telegram</h1>

<p align="center">
  <strong>Use Claude Code and Codex in Telegram.</strong><br>
  Pick a repository, request a change and watch the tests run from your phone. The agents run on your computer.
</p>

<p align="center">
  <a href="README.md"><strong>English</strong></a> · <a href="README.ru.md">Русский</a><br>
  <a href="#features">Features</a> · <a href="#screenshots">Screenshots</a> ·
  <a href="#getting-started">Getting started</a> · <a href="#commands">Commands</a> ·
  <a href="#documentation">Documentation</a>
</p>

<p align="center">
  <img alt="Self-hosted" src="https://img.shields.io/badge/self--hosted-your_machine-7057d9">
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-3776ab">
  <img alt="Telegram Bot API" src="https://img.shields.io/badge/Telegram-Bot_API-229ed9">
  <img alt="MIT license" src="https://img.shields.io/badge/license-MIT-24855b">
</p>

[![A Telegram conversation showing a project switch, a Codex session and a pagination fix with SQL and test results](docs/screenshots/coding.png)](docs/screenshots/coding.png)

Run the bot on the machine that holds your working copies. Ask it to investigate a failing test, attach a screenshot of a layout problem or pick up a code review you started at your desk. The agent reads and edits files in the selected directory. You can inspect the result in that same checkout when you return.

**Claude Code** is the default. **Codex** is optional. The bot remembers your choice for each project and keeps the two conversation histories separate.

> The screenshots show Telegram Web A with fictional projects and conversations. The bot generated the command replies and buttons locally. [How we captured the screens](docs/screenshots/README.md)

## Features

### Projects and conversations

- Open `/repo` to browse folders under your configured root. Tap a project to switch to it and resume an available session.
- Use `/sessions` to find an earlier conversation by project, age and prompt previews. Selecting a Codex session switches back to Codex. Administrators can also resume local Claude Code sessions started in the CLI or VS Code.
- Give each project its own Telegram topic in a private chat or a forum group. Map folders in the [project registry](config/projects.example.yaml), enable [project topics](docs/configuration.md#project-thread-mode) and inspect changes with `/sync_threads preview`.

### Working from a phone

- Watch tool calls and file edits, stop an active request or send a follow-up that waits its turn. Use `/verbose 2` to see filenames and commands.
- Set `ENABLE_STREAM_DRAFTS=true` for partial answers in private chats and forum topics. The bot falls back to progress updates if Telegram rejects a draft.
- Answer a Codex question with an inline button or reply in your own words. Long answers can be downloaded as Markdown.
- Attach screenshots, documents or supported archives with a caption. With [Telegram MCP](config/mcp.example.json) configured and `ENABLE_MCP=true`, agents can send project images back to the chat using `send_image_to_user`.
- Dictate a task with a voice message. Run `poetry install --only main --extras voice`, configure [Mistral Voxtral or OpenAI Whisper](docs/setup.md#voice-message-transcription) and set `VOICE_REVIEW_TRANSCRIPTION=true` to edit the transcript before the agent sees it.

### Usage and automation

- Check `/cost` for today's spending, remaining budget, 7-day and 30-day trends and the most expensive requests. Codex reports tokens. [Configure rates](docs/configuration.md#codex) to include an estimated Codex cost in the dollar totals.
- Receive summaries of GitHub pushes, pull requests and issues through the [optional webhook server](docs/setup.md#webhook-api-server). Webhook runs use read-only tools.
- Schedule recurring prompts with `/schedule` after enabling the [scheduler](docs/setup.md#job-scheduler). Webhooks and scheduled runs use a separate automation budget and leave your conversations untouched.
- The bot tracks notification delivery in SQLite and resumes after a restart. If it stops between Telegram accepting a message and the bot saving its progress, the last part may arrive twice.

## Screenshots

Click any image for the full-size PNG. The [gallery](docs/screenshots/README.md) includes the commands for each screen.

| Choose a repository | Resume a conversation |
| --- | --- |
| [![Repository list with the current folder marked and buttons for switching projects](docs/screenshots/projects.png)](docs/screenshots/projects.png) | [![Session list with recent prompts, an active session and a Codex session](docs/screenshots/sessions.png)](docs/screenshots/sessions.png) |
| **Answer a Codex question** | **Check spending and tokens** |
| [![Codex offers CSV and JSON buttons for a reading list export](docs/screenshots/question.png)](docs/screenshots/question.png) | [![Daily budget, spending trends and Codex token usage](docs/screenshots/usage.png)](docs/screenshots/usage.png) |

<p align="center">
  <a href="docs/screenshots/progress-mobile.png"><img src="docs/screenshots/progress-mobile.png" alt="File edits, test command and Stop button on a phone" width="260"></a>
  &nbsp;
  <a href="docs/screenshots/voice-mobile.png"><img src="docs/screenshots/voice-mobile.png" alt="Review a voice transcript on a phone with Send, Edit and Cancel buttons" width="260"></a>
</p>
<p align="center"><em>Follow a test run and review a voice message before sending it to the agent.</em></p>

## Getting started

You need Python 3.11+, Git, [Poetry](https://python-poetry.org/) and a Telegram bot created through [@BotFather](https://t.me/BotFather). Keep the host running while you use the bot. The default polling mode needs no inbound web server.

### 1. Install from source

```bash
git clone https://github.com/guru431/claude-code-telegram.git
cd claude-code-telegram
poetry install --only main
```

This checkout includes Codex support. The older `v1.5.0` release tag covers Claude Code only.

### 2. Connect an agent

Use the operating system account that will run the bot.

| Agent | Setup |
| --- | --- |
| Claude Code | Install Claude Code and run `claude auth login`, or set `ANTHROPIC_API_KEY` in the bot's local `.env`. |
| Codex | Install Codex CLI and run `codex login`. Set `DEFAULT_AGENT=codex` to start with Codex. On Windows, install Git Bash for command execution. |

The [Codex integration](docs/configuration.md#codex) uses the experimental `codex app-server` interface and was tested with CLI `0.163.0`. Its shell commands run with network access disabled. To use Codex for webhooks and scheduled jobs, set `AUTOMATION_AGENT=codex`. Those runs have read-only tools.

### 3. Create a local `.env`

Start with these four lines in the repository root. Fill in the token, bot username without `@`, absolute path to an existing projects folder and your numeric Telegram user ID.

```dotenv
TELEGRAM_BOT_TOKEN=
TELEGRAM_BOT_USERNAME=
APPROVED_DIRECTORY=
ALLOWED_USERS=
```

Choose the smallest directory that covers the projects you want to use. Anyone you allow can ask an agent to change files and run commands. Keep `.env` private. Add optional settings from the [configuration guide](docs/configuration.md) as needed.

If you use [`.env.example`](.env.example) as a template, omit the empty `UPLOAD_EXTRA_EXTENSIONS=` line. The settings loader currently rejects a blank value for this option.

### 4. Start the bot

```bash
poetry run claude-telegram-bot
```

Send `/start` in a private chat, then `/repo` to pick a folder. If the approved directory is already your project, go straight to your first question.

> Where does this project handle pagination? Show me the relevant files and how to run the tests. Leave the code unchanged.

Use `/status` to check the directory, agent and session. With both agents configured, try `/agent codex` and `/agent claude` in the same project.

## Commands

The default **agentic mode** accepts plain-language requests. These commands control the conversation.

| Command | What it does |
| --- | --- |
| `/start` · `/status` | Show the working directory and check the current session. |
| `/repo` · `/repo bookshop` | Browse folders or switch directly to a named project. |
| `/agent` · `/agent claude` · `/agent codex` | Check or change the project's agent. |
| `/sessions` · `/new` | Resume a conversation or start fresh on the next request. |
| `/verbose 0` · `/verbose 1` · `/verbose 2` | Show only the result, normal progress or detailed tool activity. |
| `/cost` | Check spending and Codex token usage. |
| `/sync_threads preview` · `/sync_threads` | Preview or apply topic changes when [project topics](docs/configuration.md#project-thread-mode) are enabled. |
| `/schedule` · `/events` · `/restart` | Manage scheduled jobs, inspect failed webhook events or restart the bot as an administrator. |

Set `AGENTIC_MODE=false` for **classic mode**. Its menu includes `/ls`, `/cd`, `/pwd`, `/projects`, `/git`, `/actions` and `/export`. Use `/help` for the full list in that mode.

## Access and data

- `ALLOWED_USERS` controls access by Telegram user ID. Set `ADMIN_USERS` explicitly when sharing the bot. If omitted, every allowed user is an administrator.
- `APPROVED_DIRECTORY` sets the project root. With multiple projects, `TOOL_PATH_BOUNDARY=working` limits file tools, checked command paths and outgoing images to the run's working directory.
- Both modes apply rate limits and tool checks. Classic mode also checks input patterns. Review the [security model](SECURITY.md) before granting access, especially on native Windows where Claude Code's OS sandbox is unavailable.
- The bot stores sessions, messages, usage and audit records in local SQLite. Telegram handles chat traffic, and the selected agent and any configured transcription provider process the content you send.

## Architecture

```mermaid
flowchart TB
    TG["Telegram"] <--> BOT["Python bot"]
    EVENTS["Webhooks and cron"] --> BUS["Event bus"]
    BOT <--> ROUTER["Agent router"]
    BUS <--> ROUTER
    ROUTER --> CLAUDE["Claude Agent SDK"]
    ROUTER --> CODEX["Codex app-server"]
    CLAUDE --> FILES["Project files"]
    CODEX --> FILES
    BUS --> OUT["Telegram notifications"]
    BOT <--> DB[("SQLite")]
    OUT <--> DB
```

[Message handlers](src/bot/orchestrator.py) route requests from `python-telegram-bot` to the [agent router](src/agents/router.py). [FastAPI webhooks](src/api/) and [APScheduler jobs](src/scheduler/) share an [event bus](src/events/). The [notification service](src/notifications/) tracks each delivery in [SQLite](src/storage/).

### Development

Run `make dev` to install development dependencies and activate the repository's pre-commit checks. Use `make test` for the fast suite and `make lint` for style and type checks. On Windows with a prepared virtual environment, run `.venv\Scripts\python -m pytest -q`.

## Documentation

| Guide | Contents |
| --- | --- |
| [Русское описание](README.ru.md) | Full overview and setup in Russian |
| [Screenshot gallery](docs/screenshots/README.md) | Commands, demo data and capture details |
| [Installation](docs/setup.md) | Authentication, voice, webhooks, schedules and troubleshooting |
| [Configuration](docs/configuration.md) | Environment variables, Codex, limits and project topics |
| [Tools](docs/tools.md) · [Security](SECURITY.md) | Tool permissions, access and directory boundaries |
| [Systemd](SYSTEMD_SETUP.md) | Run the bot as a Linux user service |
| [Development](docs/development.md) · [Contributing](CONTRIBUTING.md) | Project structure, tests and contributions |
| [Changelog](CHANGELOG.md) | Release history |

## Credits

Originally forked from [RichardAtCT/claude-code-telegram](https://github.com/RichardAtCT/claude-code-telegram). This fork adds Codex, project topics, local Claude session discovery, voice transcription and event-driven automation. [MIT license](pyproject.toml).

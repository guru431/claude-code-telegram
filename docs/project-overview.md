# Claude Code Telegram Bot -- Project Overview

## Project Description

The bot connects Telegram to Claude Code and, optionally, Codex. Users can chat with an agent in **agentic mode** (the default) or use terminal-style commands and inline keyboards in classic mode. See the [command list](../README.md#commands) for the user interface and the [command checklist](development.md#adding-a-new-bot-command) before changing it.

## Core Objectives

1. **Remote Development Access**: Enable developers to use Claude Code from any device with Telegram
2. **Security-First Design**: Implement robust security boundaries to prevent unauthorized access
3. **Conversational Interface**: Natural language interaction as the primary mode (agentic mode)
4. **Session Persistence**: Maintain Claude Code context across conversations and project switches
5. **Event-Driven Automation**: Support webhooks, scheduled jobs, and proactive notifications

## Target Users

- Developers who need coding assistance while mobile
- Teams wanting shared Claude Code access
- Users who prefer chat-based interfaces for development tasks
- Developers managing multiple projects remotely

## Key Features

### Agentic Mode (Default)
- Natural language requests and per-project agent selection with `/agent`
- Session controls, cost reporting, verbosity and administrative commands
- Automatic session persistence per user/project directory
- File and image upload support

### Classic Mode
- Terminal-like commands (cd, ls, pwd)
- Project quick-switching with visual selection
- Inline keyboards for common actions
- Git status integration
- Session export in Markdown, HTML and JSON. In JSON, `message_count` counts entries in `messages`. Use `turn_count` for the number of stored prompt and response pairs, including prompts without a reply. Earlier exports used `message_count` for this value.

### Event-Driven Platform
- **Event Bus**: Async pub/sub system with typed event subscriptions
- **Webhook API**: FastAPI server receiving GitHub and generic webhooks with signature verification
- **Job Scheduler**: APScheduler cron jobs with persistent storage
- **Notifications**: Rate-limited Telegram delivery for agent responses

### Claude Code Integration
- Asynchronous streaming through the Claude Agent SDK
- Session management per user/project
- Tool usage visibility
- Cost tracking and limits

### Security & Access Control
- Approved directory boundaries
- User authentication (Telegram ID whitelist)
- Rate limiting per user
- Webhook authentication (HMAC-SHA256, Bearer token)
- Audit logging

## Technical Architecture

### Components

[Application startup](../src/main.py) builds the dependencies in `create_application()`. The bot injects them into `context.bot_data`. For example, handlers use `context.bot_data["auth_manager"]`, `["security_validator"]`, `["claude_integration"]` and `["storage"]`. The compatibility key `claude_integration` now holds the [AgentRouter](../src/agents/router.py).

| Area | Where to make changes |
| --- | --- |
| Configuration | [Settings](../src/config/settings.py) defines Pydantic v2 fields and validators. [loader.py](../src/config/loader.py) applies environment profiles. [features.py](../src/config/features.py) exposes feature flags. |
| Telegram | [core.py](../src/bot/core.py) wires middleware. [orchestrator.py](../src/bot/orchestrator.py) selects a mode, checks topic routing and registers [commands, messages and callbacks](../src/bot/handlers/). |
| Features | [bot/features](../src/bot/features/) contains Git, uploads, image handling, quick actions, export, conversation mode and [voice transcription](../src/bot/features/voice_handler.py). Staged files stay under `.tmp/uploads/` with mode `0700` on POSIX. |
| Project topics | [registry.py](../src/projects/registry.py) loads YAML. [discovery.py](../src/projects/discovery.py) discovers directories. [thread_manager.py](../src/projects/thread_manager.py) synchronizes Telegram topics. Check the [registry preview](configuration.md#project-thread-mode) before applying changes. |
| Agent runs | [AgentBackend](../src/agents/types.py) defines the interface. [ClaudeIntegration](../src/claude/facade.py) wraps the [Claude SDK](../src/claude/sdk_integration.py) manager. Its [CodexIntegration](../src/agents/codex.py) subclass uses the Codex app-server manager. |
| Persistence | [storage](../src/storage/) uses aiosqlite. `database.py` owns connections and schema, `models.py` converts rows, and `repositories.py` and `facade.py` manage users, sessions, messages, tool usage, audit logs, costs and topic bindings. |
| Access | [WhitelistAuthProvider](../src/security/auth.py) checks Telegram IDs. The [security package](../src/security/) also contains validators, token bucket limits, budgets and audit logs. [middleware](../src/bot/middleware/) applies the checks to updates. |
| Automation | [FastAPI](../src/api/) and [APScheduler](../src/scheduler/) publish typed [events](../src/events/). The [notification service](../src/notifications/service.py) splits and delivers responses to Telegram with rate limiting. |

### Data Flow

1. Messages and inline callbacks pass through security (group `-3`), authentication (`-2`) and rate limiting (`-1`). Only the first matching handler in each group runs.
2. With `AGENTIC_MODE=true`, plain text reaches `MessageOrchestrator.agentic_text()` in group 10. Classic mode routes text through `handlers/message.py`. Slash commands use separate registrations in group 0.
3. Text handlers reserve budget before calling `claude_integration.run_command()`. The router selects a backend, the facade runs the request and the bot streams progress. The handlers record the interaction in SQLite via [persist_interaction](../src/bot/utils/claude_run.py) and send the final response. Automated runs use `run_claude_for_user()` in the same module.

#### Sessions

`/agent claude` and `/agent codex` persist the choice per Telegram user and canonical directory. Within a topic the preference stays with the topic root when the user enters a subdirectory. A session still belongs to its user, backend and working directory. [ProviderSessionStorage](../src/agents/storage.py) isolates loading, listing and eviction. [Session management](../src/claude/session.py) resumes eligible sessions from SQLite.

- **Claude** uses `ClaudeSDKManager` and `ClaudeSDKClient` for async streaming. Take the session ID from `ResultMessage`. If absent, the adapter can reuse an ID reported in the stream or the previous ID. Never generate one locally. A resumed conversation may return a new ID. [find_local_sessions](../src/claude/local_sessions.py) also reads JSONL under `~/.claude/projects/` for CLI and VS Code sessions.
- **Codex** stores `codex:<native thread id>`. Validate provider, owner and directory first. Strip the prefix for the app-server RPC and never send an unprefixed Claude ID to Codex. See [Codex settings and limits](configuration.md#codex) for context loading and token accounting.

#### Telegram output

Use [markdown_to_telegram_html](../src/bot/utils/html_format.py) to convert agent Markdown to Telegram HTML such as `<b>`, `<i>`, `<code>`, `<pre>` and `<a>`. Escape dynamic values and select `ParseMode.HTML`. Keep the plain-text fallback for rejected HTML. Apply [redact_secrets](../src/security/secret_patterns.py) before exposing output.

With `ENABLE_STREAM_DRAFTS=true`, [DraftStreamer](../src/bot/utils/draft_streamer.py) combines a compact tool header and response body. It reuses one `draft_id` for successive `sendMessageDraft` updates. The [verbosity setting](tools.md#verbose-output) controls progress details.

The [FastMCP stdio server](../src/mcp/telegram_server.py) validates `send_image_to_user` requests. The bot's stream callback intercepts the call, [validates the image path again](../src/bot/utils/image_extractor.py) against the run boundary and handles Telegram delivery.

#### Automation and delivery

- `POST /webhooks/{provider}` verifies GitHub HMAC-SHA256 or a generic Bearer token and atomically deduplicates deliveries in `webhook_events`. The async `EventBus` publishes a `WebhookEvent` to [AgentHandler.handle_webhook](../src/events/handlers.py). `WebhookAuditLogger` records events and cannot veto them. Keep `_WEBHOOK_READONLY_TOOLS` for untrusted payloads. It excludes Bash, file writes, delegation and web access.
- APScheduler persists cron jobs in SQLite and publishes scheduled events to `handle_scheduled()`. Both routes use `AUTOMATION_AGENT`, [AUTOMATION_USER_ID](../src/utils/constants.py) (`-1`) and `AUTOMATION_MAX_COST_PER_DAY`. With `ephemeral=True`, costs are recorded and the prompt and response go in audit JSON. No session foreign key is needed. The run consumes no slot in `max_sessions_per_user` and cannot evict the owner's sessions. All automated Codex runs have [read-only tools](configuration.md#codex).
- An `AgentResponseEvent` reaches `NotificationService`. It redacts and persists chunks in SQLite `notification_outbox` per event and chat **before** queueing. It checkpoints each successful send and removes the row only after the last chunk. A crash between acceptance and checkpointing can repeat the last chunk.
- After transient retries run out, delivery becomes due again in five minutes. Startup resumes from the first unconfirmed chunk. Permanent failures retain a diagnostic row and are excluded from retries. A shutdown timeout makes interrupted deliveries eligible for retry.
- Without SQLite, the notification service holds up to 256 queued responses. If that queue fills, it rejects the incoming response and logs its event ID. The sender limits concurrent delivery tasks to 16.

### Shutdown

`run_application()` owns teardown. Cancelling `start()` alone does not close the bot. Stop the schedulers, drain agent jobs, then drain the event bus before stopping notifications. Only then call `ClaudeCodeBot.stop()` to close the Telegram client, shut down the agent backends and close SQLite last. Otherwise a final notification can be lost.

A requested shutdown takes precedence over a simultaneous normal core task return. Unexpected core exits and `/restart` request a relaunch via a nonzero exit code. The launcher must handle it. See [shutdown tests](../tests/unit/test_main.py) and [delivery tests](../tests/unit/test_notifications/test_service.py).

### Security Model

[Whitelist authentication and directory isolation](../SECURITY.md#security-model) apply in both modes. Classic mode adds text validation. Agentic prompts rely on [per-tool controls](tools.md#security-layers). Maintain the webhook checks above, rate limits and audit trail for both successful and rejected operations.

## Development Principles

1. **Security First**: Every feature must consider security implications
2. **Conversational by Default**: Agentic mode as the primary interaction model
3. **Event-Driven**: Decoupled components communicating through the event bus
4. **Testability**: Comprehensive test coverage
5. **Documentation**: Clear docs for users and contributors

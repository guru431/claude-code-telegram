# Configuration Guide

This document provides comprehensive information about configuring the Claude Code Telegram Bot.

## Overview

The bot uses a configuration system built with Pydantic Settings v2 that provides:

- **Type Safety**: All configuration values are validated and type-checked
- **Environment Support**: Automatic environment-specific overrides
- **Feature Flags**: Dynamic enabling/disabling of functionality
- **Validation**: Cross-field validation and runtime checks

## Configuration Sources

Highest precedence first:

1. **Environment variables** — an explicitly set variable always wins. It beats
   the `.env` file (pydantic-settings ranks the process environment above the
   dotenv source) *and* the environment profile: `_apply_environment_overrides`
   skips every field present in `model_fields_set`, so `RATE_LIMIT_REQUESTS=20`
   survives `ENVIRONMENT=production`.
2. **`.env` file** (if present) — loaded into the process environment at
   startup, so values there are also "set" for the rule above.
3. **Environment-specific overrides** (development/testing/production) — applied
   only to fields nobody set explicitly.
4. **Default values** defined in the Settings class.

## Environment Variables

### Required Settings

Set private values in your environment or a local copy of [.env.example](../.env.example). Configure [user access](#user-access-control) before starting the bot.
```bash
# Telegram Bot Configuration
TELEGRAM_BOT_TOKEN=
TELEGRAM_BOT_USERNAME=your_bot_name

# Security
APPROVED_DIRECTORY=/path/to/your/projects
```

### User Access Control

```bash
# Comma-separated list of allowed Telegram user IDs
ALLOWED_USERS=123456789,987654321
```

The [Telegram ID whitelist](../src/main.py) is the only authentication method. Without an allowed user the bot refuses to start. The development-only exception requires **both** `DEVELOPMENT_MODE=true` and `ALLOW_ALL_USERS=true` and gives every Telegram user access.

Use `ADMIN_USERS` to limit privileged commands such as `/restart`, `/schedule` and `/events`. [Settings.is_admin](../src/config/settings.py) distinguishes an omitted variable (fall back to `ALLOWED_USERS`) from an empty `ADMIN_USERS=` (no administrators). Both lists take comma-separated Telegram IDs. Admin status does not bypass authentication.

### Optional Settings

#### Security Relaxation (Trusted Environments Only)

```bash
# Disable dangerous pattern validation in SecurityValidator (default: false)
# WARNING: This allows characters such as pipes and redirections in validated paths.
DISABLE_SECURITY_PATTERNS=false

# Hand the SDK no tool restrictions at all (default: false)
# WARNING: passes BOTH allowed_tools=None AND disallowed_tools=None to the SDK, so
# CLAUDE_DISALLOWED_TOOLS stops being enforced too. Per-call path checks
# (can_use_tool) and Bash directory-boundary checks still apply. An explicit
# per-run tool override (e.g. the read-only webhook set) is not widened.
DISABLE_TOOL_VALIDATION=false
```

#### Codex

Codex is an optional second backend. Install Codex CLI (tested: `0.163.0`) and
run `codex login` as the operating-system account that runs the bot. The CLI
uses its existing ChatGPT login or API-key authentication; the bot never copies
authentication files or requires the optional Python `openai` package.

Use `/agent` to inspect the current backend, `/agent codex` to select Codex,
and `/agent claude` to return to Claude. Selection persists in SQLite for each
Telegram user and canonical working directory. In project topics, the preference
stays with the topic root even after moving to a subdirectory.
Each backend keeps its own sessions; switching does not transfer conversation
history. `/new`, streaming, Stop, image inputs and session export work with both.
`/sessions` labels Codex sessions and restores their backend when selected.
Discovery of sessions created outside the bot remains Claude-only.

| Variable | Default | Purpose |
| --- | --- | --- |
| `DEFAULT_AGENT` | `claude` | Initial backend for user requests |
| `AUTOMATION_AGENT` | `claude` | Backend for webhook and scheduled runs |
| `CODEX_ENABLED` | `true` | Allow selecting Codex |
| `CODEX_CLI_PATH` | auto-detect | Codex executable or standard npm shim |
| `CODEX_HOME` | CLI default | Optional separate state directory; log in there separately |
| `CODEX_MODEL` | CLI default | Model identifier |
| `CODEX_REASONING_EFFORT` | CLI default | Reasoning effort |
| `CODEX_TIMEOUT_SECONDS` | `600` | Total run deadline, including user questions |
| `CODEX_MAX_TOKENS_PER_REQUEST` | `200000` | Soft limit on input + output tokens |
| `CODEX_MAX_TOKENS_PER_USER_PER_DAY` | `1000000` | Persistent UTC daily token limit |
| `CODEX_INPUT_COST_PER_MILLION` | unset | Optional input-token price estimate |
| `CODEX_CACHED_INPUT_COST_PER_MILLION` | unset | Optional cached-input price estimate |
| `CODEX_OUTPUT_COST_PER_MILLION` | unset | Optional output-token price estimate |

Codex reports tokens. The CLI supplies no billed dollar amount. `/cost` shows Codex's
daily token count and explicitly identifies unpriced usage. Set all three prices
only when a rate-based estimate is appropriate. Leave them unset for ChatGPT
login. Token limits are independent of dollar estimates and are checked as usage
events arrive. One model response can overshoot a limit. Usage on failed and
interrupted turns also counts when the CLI reports it. No automatic replay is
performed after a timeout or a process failure.

The effective token limit is bounded by the request cap and the available daily
allowance. At 60% the bot sends one
[in-turn notice](https://learn.chatgpt.com/docs/app-server#steer-an-active-turn)
via `turn/steer`. At the limit it interrupts an unfinished turn. Cached input
counts toward both limits. A late usage update cannot discard a completed answer.
All reported usage still counts.

The [adapter](../src/agents/codex.py) disables native project document loading.
It reads the first 8 KiB of one file in the working directory (`AGENTS.md`,
falling back to `CLAUDE.md`) as untrusted context. Keep project entry points short.
Use the file tools to consult relevant guides before changing code or configuration.
For a factual question, start with a literal search and read only the matching pages.

`read_file` returns numbered pages (120 lines by default, at most 400), with an
explicit continuation line. `search_files` performs case-insensitive literal
search over a file or directory, defaults to `*.md`, and returns matching lines
with nearby context. It accepts a filename glob and a match limit (default 20,
maximum 50), scans at most 500 files / 500 directories / 8 MiB, and skips secret
paths and dependency directories. Search paths in results are relative to the
working directory, or absolute when outside it but within the permitted boundary.
File pages, search results and directory listings have a 12,000-character content
budget; command stdout/stderr are capped at 6,000 characters each. Truncation is
explicit so the agent can request a narrower result. Text lookup never requires shell.

Codex receives application-owned dynamic tools for reading, listing, writing,
searching, editing and running commands. Every operation passes the existing
path/secret checks; commands additionally pass `check_bash_directory_boundary` and execute
through app-server's OS sandbox with network access disabled. Native shell and
patch escalation cannot bypass these tools. On native Windows, Git Bash is
required and the legacy OS sandbox provides write isolation, not complete read
isolation for arbitrary project scripts; the application's command checks remain
necessary, as with the Claude backend. Direct file tools reject outside paths
and secret files. Do not use untrusted executable project scripts as a substitute
for direct file tools.

The [command tool](../src/agents/tools.py) limits the RPC to 10 seconds on native
Windows, where the tested CLI lacks a custom output cap. The 6,000-character
display limit applies after buffering. POSIX uses 30 seconds and a 128 KiB RPC
output cap. Stop first requests `command/exec/terminate`. On unsupported versions
it terminates only the current run's process tree.

If the Windows sandbox fails, further shell attempts in that run fail immediately
and recommend the direct lookup tools. The bot never falls back to an unconfined shell.

Native shell, hooks, apps, plugins, memories and inherited MCP servers are
disabled. A regular run can use servers explicitly configured with `ENABLE_MCP`
and `MCP_CONFIG_PATH`. The bridge applies these rules to tool selection.

- An explicit override accepts SDK names and dynamic names, such as `Read` / `read_file`, `Grep` / `search_files`, `LS` or `Glob` / `list_directory`, `Write` / `write_file`, `Edit` / `edit_file` and `Bash` / `run_command`. An empty override exposes no tools. Any override disables external MCP.
- Configured denials take precedence over an override. A denial scoped to SDK arguments disables the entire corresponding dynamic tool because the bridge cannot reproduce argument matching.
- Webhooks and scheduled runs are ephemeral. Only reading, literal search and listing are available, even if an override includes writes. Shell, external MCP and network access stay disabled.
- Native execution and file-change approvals are declined. User input in Telegram cannot expand filesystem or network permissions. Answers must come from the original user in the same chat and reference the pending message. Stop, timeout and completion invalidate its buttons.

See [provider tests](../tests/unit/test_agents.py) and [file lookup tests](../tests/unit/test_agent_lookup.py) when changing these contracts.

The adapter requires permission profiles. If an existing Codex configuration
sets legacy `sandbox_mode`, use a separate `CODEX_HOME` without that setting and
authenticate there; the bot refuses to silently replace the restriction with
full access. App-server and dynamic tools are experimental, so verify compatibility
before updating the CLI.

#### Claude Configuration

```bash
# Authentication
ANTHROPIC_API_KEY=                    # Optional. Leave unset to use CLI authentication.

# Maximum conversation turns before requiring new session
CLAUDE_MAX_TURNS=10

# Timeout for Claude operations in seconds
CLAUDE_TIMEOUT_SECONDS=300

# Maximum cost per user in USD (daily budget for the rate limiter; the counter
# resets when the UTC calendar day rolls over, matching the cost_tracking table)
CLAUDE_MAX_COST_PER_USER=10.0

# Maximum cost per individual request in USD (SDK-level hard cap)
CLAUDE_MAX_COST_PER_REQUEST=5.0

# Allowed Claude tools (comma-separated list; see docs/tools.md for descriptions)
CLAUDE_ALLOWED_TOOLS=Read,Write,Edit,Bash,Glob,Grep,LS,Task,TaskOutput,MultiEdit,NotebookRead,NotebookEdit,WebFetch,TodoRead,TodoWrite,WebSearch,Skill,AskUserQuestion,EnterPlanMode,ExitPlanMode
```

In agentic mode `/cost` shows today's spending and remaining budget, 7-day and 30-day trends, the most expensive runs today and Codex token usage. [RateLimiter.BUDGET_WARN_FRACTION](../src/security/rate_limiter.py) triggers a warning in a reply once per user per daily window at 80% of the cost cap.

#### Rate Limiting

```bash
# Number of requests allowed per window
RATE_LIMIT_REQUESTS=10

# Rate limit window in seconds
RATE_LIMIT_WINDOW=60

# Burst capacity for rate limiting
RATE_LIMIT_BURST=20
```

#### Storage & Database

```bash
# Database URL (SQLite by default)
DATABASE_URL=sqlite:///data/bot.db

# Session management
SESSION_TIMEOUT_HOURS=24           # Session timeout in hours
MAX_SESSIONS_PER_USER=5            # Max concurrent sessions per user

# Data retention
DATA_RETENTION_DAYS=90            # Days to keep old data
AUDIT_LOG_RETENTION_DAYS=365     # Days to keep audit logs
```

#### Mode Selection

```bash
# Agentic mode (default: true)
# true  = conversational mode with agent selection and admin controls
# false = classic terminal mode with the full command set and inline keyboards
AGENTIC_MODE=true
```

See [commands by mode](../README.md#commands). The [registration checklist](development.md#adding-a-new-bot-command) covers handlers, menus, audit and tests.

#### Feature Flags

```bash
# Enable Model Context Protocol
ENABLE_MCP=false
MCP_CONFIG_PATH=/path/to/mcp/config.json

# Enable Git integration (classic mode)
ENABLE_GIT_INTEGRATION=true

# Enable file upload handling
ENABLE_FILE_UPLOADS=true

# Enable quick action buttons (classic mode)
ENABLE_QUICK_ACTIONS=true

# Render streaming drafts and choose the default level of progress detail
ENABLE_STREAM_DRAFTS=false
VERBOSE_LEVEL=1

# Enable voice message transcription
ENABLE_VOICE_MESSAGES=true
VOICE_PROVIDER=mistral              # 'mistral' (default) or 'openai'
VOICE_REVIEW_TRANSCRIPTION=false    # Let the user send, edit or cancel before execution
VOICE_BASE_URL=                     # Optional OpenAI-compatible endpoint
MISTRAL_API_KEY=                     # Required when VOICE_PROVIDER=mistral
OPENAI_API_KEY=                      # For OpenAI unless using a custom endpoint
VOICE_TRANSCRIPTION_MODEL=           # Default: voxtral-mini-latest (Mistral) or whisper-1 (OpenAI)
VOICE_MAX_FILE_SIZE_MB=20            # Max Telegram voice file size to download (1-200MB)
```

See [verbosity levels](tools.md#verbose-output) and [voice setup](setup.md#voice-message-transcription) for behavior and optional dependencies.

#### Agentic Platform

```bash
# Webhook API Server
ENABLE_API_SERVER=false               # Enable FastAPI webhook server
API_SERVER_PORT=8080                  # Server port (default: 8080)
API_DOCS_ENABLED=false                # Expose interactive /docs only in trusted environments

# Webhook Authentication
GITHUB_WEBHOOK_SECRET=               # GitHub HMAC-SHA256 secret
WEBHOOK_API_SECRET=                  # Bearer token for generic providers

# Job Scheduler
ENABLE_SCHEDULER=false                # Enable cron job scheduler

# Notifications
NOTIFICATION_CHAT_IDS=123456,789012  # Default Telegram chat IDs for proactive notifications
```

#### Project Thread Mode

```bash
# Strict project routing via Telegram project topics
ENABLE_PROJECT_THREADS=false

# Mode: private (default) or group
PROJECT_THREADS_MODE=private

# YAML registry file with project slugs/names/paths
PROJECTS_CONFIG_PATH=config/projects.yaml

# Required only for PROJECT_THREADS_MODE=group
PROJECT_THREADS_CHAT_ID=-1001234567890

# Minimum delay (seconds) between Telegram API calls during topic sync
# Set 0 to disable pacing
PROJECT_THREADS_SYNC_ACTION_INTERVAL_SECONDS=1.1
```

`PROJECTS_CONFIG_PATH` schema:

```yaml
projects:
  - slug: my-app
    name: My App
    path: my-app
    enabled: true
```

When `ENABLE_PROJECT_THREADS=true`:
- `PROJECT_THREADS_MODE=private`:
  - `/start` and `/sync_threads` are allowed outside topics in private chat.
  - all other updates must be inside mapped project topics.
- `PROJECT_THREADS_MODE=group`:
  - behavior remains forum-topic based using `PROJECT_THREADS_CHAT_ID`.

Use `/sync_threads preview` to see which saved topics would be created, reopened,
renamed, or closed. The preview reads the configured registry and current
bindings. Running `/sync_threads` recalculates the plan with the latest settings.
Disabled projects and unavailable directories keep their topics. Removing a
project from the registry closes its topic and preserves the conversation.

Start from [projects.example.yaml](../config/projects.example.yaml). The local registry
has two writers, [automatic discovery](../src/projects/discovery.py) and the
[sync script](../scripts/sync_projects_yaml.py). Both use the shared directory
scanner, path checks and atomic YAML writer. The sync script also requires
a `.git` file or directory for new entries. Preserve manual entries and existing
bindings. Check the [discovery](../tests/unit/test_projects/test_discovery.py)
and [sync](../tests/unit/test_projects/test_sync_script.py) tests when editing either writer.

Run `poetry run python scripts/sync_projects_yaml.py --dry-run` to preview changes
to the registry on disk. The script reads `PROJECTS_CONFIG_PATH` from the environment
or the checkout's `.env`. Missing directories remain listed unless you request
`--prune`. Review removals with `--dry-run --prune` first. The separate
`/sync_threads preview` command previews Telegram changes.

#### Automation Budget

```bash
# Daily budget for runs the event bus starts on its own (webhooks, scheduled
# jobs). These runs are attributed to a synthetic automation subject, not to
# ALLOWED_USERS[0], so they neither spend a person's budget nor evict their
# sessions — and they are no longer unmetered.
AUTOMATION_MAX_COST_PER_DAY=5.0
```

#### Uploads

```bash
# Extra extensions accepted for uploads, on top of the built-in allowlist.
# With or without the leading dot.
UPLOAD_EXTRA_EXTENSIONS=.parquet,svg
```

#### Tool Path Boundary

```bash
# What file tools, bash path checks and images sent via send_image_to_user
# are confined to.
#   approved (default) — APPROVED_DIRECTORY, as before
#   working            — the run's own project directory, so in project-thread
#                        mode a topic cannot read or write a sibling project
TOOL_PATH_BOUNDARY=approved
```

#### Project Settings Trust

```bash
# Load <working_directory>/.claude/settings.json as trusted agent configuration.
# Off by default: hooks declared there execute arbitrary commands, which makes
# project settings a source of executable code. The adapter treats CLAUDE.md
# as untrusted text. With project trust enabled it logs the hook names it found.
TRUST_PROJECT_SETTINGS=false
```

#### Monitoring & Logging

```bash
# Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
LOG_LEVEL=INFO
```

There is no telemetry or error-reporting integration. `ENABLE_TELEMETRY` and
`SENTRY_DSN` existed as settings that nothing ever read — no Sentry
initialization, no metrics — and were removed rather than left to imply a
monitoring control that was not there.

#### Development

```bash
# Enable debug mode
DEBUG=false

# Enable development features
DEVELOPMENT_MODE=false

# Environment override (development, testing, production).
# production is the default. Development relaxes rate limits and authentication.
# The interactive /docs route has its own API_DOCS_ENABLED switch in every profile.
ENVIRONMENT=production
```

#### Webhook (Telegram Polling vs Webhook)

```bash
# Webhook URL for bot (leave empty for polling mode)
WEBHOOK_URL=https://your-domain.com/webhook

# Webhook port
WEBHOOK_PORT=8443

# Webhook path
WEBHOOK_PATH=/webhook

# Bind address (defaults to loopback; use 0.0.0.0 only when the listener must
# be reachable directly rather than through a reverse proxy)
WEBHOOK_LISTEN=127.0.0.1

# Secret token -- REQUIRED when WEBHOOK_URL is set
TELEGRAM_WEBHOOK_SECRET=
```

**Webhook mode is fail-closed.** If `WEBHOOK_URL` is set but
`TELEGRAM_WEBHOOK_SECRET` is empty, the bot refuses to start. The secret is
passed to Telegram's `setWebhook` and echoed back in the
`X-Telegram-Bot-Api-Secret-Token` header of every delivery; updates whose
header does not match are dropped before any handler runs. Without it, anyone
who can reach the listening port can POST a forged `Update` carrying an allowed
user's ID and pass the whitelist all the way to Claude tools or `/restart`.

Generate a secret with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

The value must be 1-256 characters of `A-Z`, `a-z`, `0-9`, `_` or `-`.

## Environment-Specific Configuration

The bot automatically applies different settings based on the environment:

### Development Environment

Activated when `ENVIRONMENT=development`. (`DEBUG=true` alone does *not* select
this profile — only `ENVIRONMENT` chooses one.) Note that `production` is the
default when `ENVIRONMENT` is unset, and every difference below is a relaxation,
so the bot logs a warning listing them when this profile is active:

- `debug = true`
- `development_mode = true`
- `log_level = "DEBUG"`
- `rate_limit_requests = 100` (more lenient)
- `claude_timeout_seconds = 600` (longer timeout)

### Testing Environment

Activated when `ENVIRONMENT=testing`:

- `debug = true`
- `database_url = "sqlite:///:memory:"` (in-memory database)
- `approved_directory = <platform temp dir>/test_projects` (`tempfile.gettempdir()`, not a hardcoded `/tmp` — the suite also runs on Windows)
- `claude_timeout_seconds = 30` (faster timeout)
- `rate_limit_requests = 1000` (no effective rate limiting)

### Production Environment

Activated when `ENVIRONMENT=production`, and the default when `ENVIRONMENT` is
unset:

- `debug = false`
- `log_level = "INFO"`
- `claude_max_cost_per_user = 5.0` (stricter cost limit)
- `claude_max_cost_per_request = 2.0` (per-request SDK cap)
- `rate_limit_requests = 5` (stricter rate limiting)
- `session_timeout_hours = 12` (shorter session timeout)

## Feature Flags

Feature flags allow you to enable or disable functionality dynamically:

```python
from src.config import load_config, FeatureFlags

config = load_config()
features = FeatureFlags(config)

if features.agentic_mode_enabled:
    # Use agentic mode handlers
    pass

if features.api_server_enabled:
    # Start webhook API server
    pass
```

Available feature flags:

- `agentic_mode_enabled`: Agentic conversational mode (default: true)
- `api_server_enabled`: Webhook API server
- `scheduler_enabled`: Cron job scheduler
- `mcp_enabled`: Model Context Protocol support
- `git_enabled`: Git integration commands
- `file_uploads_enabled`: File upload handling
- `quick_actions_enabled`: Quick action buttons
- `webhook_enabled`: Telegram webhook mode (vs polling)
- `voice_messages_enabled` requires transcription to be enabled and a configured provider
- `stream_drafts_enabled` controls Telegram drafts (default off)
- `development_features_enabled`: Development-only features

## Validation

The configuration system performs extensive validation:

### Path Validation

- `APPROVED_DIRECTORY` must exist and be accessible
- `MCP_CONFIG_PATH` must exist if MCP is enabled

### Cross-Field Validation

- `MCP_CONFIG_PATH` is required when `ENABLE_MCP=true`
- `TELEGRAM_WEBHOOK_SECRET` is required when `WEBHOOK_URL` is set (and must match `[A-Za-z0-9_-]{1,256}`)
- `PROJECT_THREADS_CHAT_ID` is required when `PROJECT_THREADS_MODE=group`, and `PROJECTS_CONFIG_PATH` is required whenever `ENABLE_PROJECT_THREADS=true`

Voice credentials are checked when transcription is used. Missing credentials
disable transcription without blocking startup. An OpenAI-compatible service
can be configured with `VOICE_BASE_URL` alone. See
[voice_transcription_available](../src/config/settings.py).

### Value Validation

- `LOG_LEVEL` must be one of: DEBUG, INFO, WARNING, ERROR, CRITICAL
- `RATE_LIMIT_REQUESTS`, `RATE_LIMIT_WINDOW`, `RATE_LIMIT_BURST`, `CLAUDE_MAX_TURNS` and `CLAUDE_TIMEOUT_SECONDS` must be greater than 0
- `CLAUDE_RETRY_MAX_ATTEMPTS` must be ≥ 0 (0 disables retries); `VERBOSE_LEVEL` must be 0-2
- User IDs in `ALLOWED_USERS` must be valid integers

## Claude Integration Options

### Authentication Options

#### Option 1: Use Existing Claude CLI Authentication (Recommended)
```bash
# No ANTHROPIC_API_KEY needed - SDK will use CLI credentials
# Ensure Claude CLI is installed and authenticated: claude auth login
```

#### Option 2: Direct API Key
```bash
ANTHROPIC_API_KEY=                    # Set privately in the runtime environment
```

## Troubleshooting

### Common Issues

1. **"Approved directory does not exist"**
   - Ensure the path in `APPROVED_DIRECTORY` exists
   - Use absolute paths, not relative paths
   - Check file permissions

2. **"MCP config file does not exist"**
   - Ensure `MCP_CONFIG_PATH` points to an existing file
   - Or disable MCP with `ENABLE_MCP=false`

## Security Considerations

- **Never commit secrets** to version control
- **Use environment variables** for sensitive data
- **Restrict `APPROVED_DIRECTORY`** to only necessary paths
- **Monitor logs** for configuration errors and security events

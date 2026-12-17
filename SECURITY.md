# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 1.5.x   | Current development |

## Security Model

The Claude Code Telegram Bot implements a defense-in-depth security model with multiple layers:

### 1. Authentication & Authorization
- The Telegram ID whitelist is the only authentication method. Empty lists fail closed except for the [explicit development opt-in](docs/configuration.md#user-access-control). Check administrator privileges separately.
- **Session Management**: Secure session handling with timeout and cleanup

### 2. Directory Boundaries
- [Tool path boundaries](docs/configuration.md#tool-path-boundary) restrict project access to the approved directory or the working directory of the run. See the [tool checks and exceptions](docs/tools.md#security-layers).
- **Path Validation**: Prevents directory traversal attacks (../../../etc/passwd)
- **Startup Readability Check**: `APPROVED_DIRECTORY` is checked for read/execute access once at startup; the bot refuses to start otherwise. There is no per-operation permission check — the boundary is enforced by path resolution and the OS sandbox (where one exists — see the Windows note below)

### 3. Input Validation
- Classic mode checks ordinary message text for dangerous patterns. In both modes protect operations at the tool boundary.
- **File Type Validation**: Only allowed file types can be uploaded
- Path validation rejects traversal and checks dangerous patterns.
- **Secret File Protection**: Blocks access to `.env`, `.ssh`, `id_rsa`, `.pem` files

> **Agentic mode** is the default (`AGENTIC_MODE=true`). Prompts may contain
> normal code such as `;`, `&&`, `$()` and `..`. The classic message-content filter
> is deliberately skipped. Preserve SDK allow and deny lists, `can_use_tool`
> path and secret checks, `check_bash_directory_boundary` and the OS sandbox
> where supported. Keep `SANDBOX_ENABLED` on.

> **Windows:** the Claude CLI's OS sandbox runs on macOS, Linux and WSL2 only.
> On native Windows `SANDBOX_ENABLED=true` has no effect — the CLI prints
> "Sandbox disabled" and Bash runs without network or filesystem restrictions;
> the bot logs a warning the first time the CLI reports it. There, `can_use_tool` and
> `check_bash_directory_boundary` are the only confinement. Run the bot under
> WSL2 if you need the sandbox layer.

### 4. Rate Limiting
- **Request Rate Limiting**: Token bucket algorithm prevents abuse with configurable limits
- **Cost-Based Limiting**: Tracks and limits Claude usage costs per user, reset on the UTC calendar day
- **Burst Capacity**: `RATE_LIMIT_BURST` sets how many requests may arrive back-to-back before throttling applies

### 5. Audit Logging
- **Authentication Events**: All login attempts and auth failures logged
- **Command Execution**: All commands and file operations logged
- **Security Violations**: Path traversal attempts, injection attempts, and other violations logged
- **Risk Assessment**: Automatic severity classification for security events

### 6. Webhook Authentication
- **GitHub HMAC-SHA256**: Webhook payloads verified against `X-Hub-Signature-256` header using a shared secret
- **Generic Bearer Token**: Non-GitHub providers authenticated via `Authorization: Bearer <token>` header
- **Deduplication**: Atomic `INSERT OR IGNORE` on delivery ID prevents replay attacks
- **Audit Logging (log-only)**: `WebhookAuditLogger` records every webhook event reaching the bus. It is **not** an enforcement gate and cannot veto a run — the bus dispatches handlers concurrently with `return_exceptions=True`. Enforcement for webhook-driven runs is the signature check above plus the read-only tool set (`_WEBHOOK_READONLY_TOOLS`), `can_use_tool` and `check_bash_directory_boundary`

### Codex backend

Codex runs through a separate app-server process for each request. Native shell,
hooks, apps, plugins and unrelated user MCP servers are disabled. The bot exposes
project tools whose paths, secret filenames and Bash commands use the existing
security validators. Native file-change approvals and permission expansion cannot
bypass these checks. Only MCP servers explicitly configured for the bot are enabled.

Shell commands run through app-server's OS sandbox with network access disabled
and writes limited to the configured boundary. On native Windows the legacy
sandbox requires broad read access to launch commands: arbitrary executable project
scripts do not have complete OS read isolation. Direct file tools remain confined
by the bot; command checks are required as with Claude on Windows. Git Bash is used
explicitly so the command validator and the executing shell agree.

Unattended Codex runs expose only read/list tools and no shell, write, external MCP
or network. User decisions are scoped to the originating Telegram user, chat and
message. Only registered answers bypass the sequential queue; authentication still
applies. Stop terminates active command jobs, falling back to killing that run's
process tree on Windows CLI versions without command-termination RPC support.

## Current Security Status

The production configuration includes these controls.

- Telegram ID whitelist authentication (fail-closed on an empty production list)
- Rate limiting with token bucket algorithm (request and cost-based)
- Input validation with path traversal, command injection, and zip bomb protection (classic mode — see the agentic-mode note above)
- Directory isolation with approved directory boundaries
- Security audit logging with risk assessment and event tracking
- Bot middleware framework (auth, rate limit, security), wired for both messages and callback queries
- Webhook signature verification (GitHub HMAC-SHA256, generic Bearer token)
- Read-only tool set for unattended webhook runs, plus a separate daily budget for all bus-driven runs (`AUTOMATION_MAX_COST_PER_DAY`)
- Audit logging of webhook events on the bus (log-only; see the note above)
- Configuration security via Pydantic validators and SecretStr

## Security Configuration

### Required Security Settings

```bash
# Base directory for all operations (CRITICAL)
APPROVED_DIRECTORY=/path/to/approved/projects

# User access control (the only authentication method)
ALLOWED_USERS=123456789,987654321  # Telegram user IDs
```

### Webhook Security Settings

Set private secrets for the providers in use before enabling the API server.
```bash
# GitHub webhook signature verification
GITHUB_WEBHOOK_SECRET=

# Generic webhook Bearer token
WEBHOOK_API_SECRET=

# API server (required for webhooks)
ENABLE_API_SERVER=true
API_SERVER_PORT=8080
```

### Recommended Security Settings

```bash
# Strict rate limiting for production
RATE_LIMIT_REQUESTS=5
RATE_LIMIT_WINDOW=60
RATE_LIMIT_BURST=10

# Cost controls
CLAUDE_MAX_COST_PER_USER=5.0
AUTOMATION_MAX_COST_PER_DAY=2.0   # Webhook/cron runs, budgeted separately

# Security features
LOG_LEVEL=INFO                    # Capture security events
API_DOCS_ENABLED=false            # Keep the webhook surface unlisted
TRUST_PROJECT_SETTINGS=false      # Ignore a repo's .claude/settings.json hooks

# Environment
ENVIRONMENT=production  # Enables strict security defaults
```

## Security Best Practices

### For Administrators

1. **Directory Configuration**
   ```bash
   # Use minimal necessary permissions
   chmod 755 /path/to/approved/projects

   # Avoid sensitive directories
   # Don't use: /, /home, /etc, /var
   # Use: /home/user/projects, /opt/bot-projects
   ```

2. **Token Management**
   ```bash
   # Generate secure secrets
   openssl rand -hex 32

   # Store in environment, never in code
   export GITHUB_WEBHOOK_SECRET="generated-secret"
   export WEBHOOK_API_SECRET="generated-secret"
   ```

3. **User Management**
   ```bash
   # Get Telegram User ID: message @userinfobot
   # Add to whitelist
   export ALLOWED_USERS="123456789,987654321"
   ```

4. **Monitoring**
   ```bash
   # Enable logging and monitoring
   export LOG_LEVEL=INFO

   # Monitor logs for security events
   tail -f bot.log | grep -i "security\|auth\|violation"
   ```

### For Developers

1. **Never Commit Secrets** -- use `.gitignore` for `.env`, `*.key`, `*.pem`
2. **Use Type Safety** -- annotate every function and run [the project type check](docs/development.md#code-style). Use `poetry run mypy --strict src` for additional diagnostics.
3. **Validate Operations** -- use `SecurityValidator` for paths and the [Bash boundary checks](docs/tools.md#security-layers) for commands.
4. **Log Security Events** -- use structlog with `violation_type` and `user_id` context

## Threat Model

### Threats We Protect Against

1. **Directory Traversal** (High Priority) -- path traversal, symlink attacks
2. **Command Injection** (High Priority) -- shell injection, env var injection
3. **Unauthorized Access** (Medium Priority) -- non-whitelisted users, token replay
4. **Resource Abuse** (Medium Priority) -- rate limit bypass, cost limit violations
5. **Webhook Forgery** (Medium Priority) -- unsigned payloads, replay attacks
6. **Information Disclosure** (Low Priority) -- sensitive file exposure, error leakage

### Threats Outside Scope

- Network-level attacks (handled by hosting infrastructure)
- Telegram API vulnerabilities (handled by Telegram)
- Host OS security (handled by system administration)

## Reporting a Vulnerability

**Do not create public GitHub issues for security vulnerabilities.**

Report privately through **GitHub Security Advisories**: open the repository's **Security** tab and choose *Report a vulnerability*. This creates a private advisory visible only to the maintainers.

Include: description, steps to reproduce, potential impact, and suggested mitigation.

### Response Process

1. **Acknowledgment** within 48 hours
2. **Initial assessment** within 1 week
3. **Fix development** as soon as possible
4. **Security advisory** published after fix

## Production Checklist

- [ ] `APPROVED_DIRECTORY` properly configured and restricted
- [ ] `ALLOWED_USERS` whitelist configured
- [ ] Rate limiting enabled and configured
- [ ] Logging enabled and monitored
- [ ] Authentication tokens properly secured
- [ ] `GITHUB_WEBHOOK_SECRET` set (if using GitHub webhooks)
- [ ] `WEBHOOK_API_SECRET` set (if using generic webhooks)
- [ ] API server behind reverse proxy with TLS (if enabled)
- [ ] Environment variables properly configured
- [ ] File permissions properly set
- [ ] Network access properly restricted
- [ ] All dependencies updated to latest secure versions

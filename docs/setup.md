# Setup and Installation Guide

## Quick Start

### 1. Prerequisites

- **Python 3.11+** -- [Download here](https://www.python.org/downloads/)
- **Telegram Bot Token** -- Get one from [@BotFather](https://t.me/botfather)
- **Claude Authentication** -- Choose one method below
- **For source installs:** [Poetry](https://python-poetry.org/docs/#installation)

### 2. Claude Authentication Setup

The bot uses the Claude Code Python SDK. Choose your authentication method:

#### Option A: CLI Authentication (Recommended)

Uses the SDK with your existing Claude CLI credentials.

```bash
# 1. Install Claude CLI (https://claude.ai/code)
# 2. Authenticate
claude auth login

# 3. Verify
claude auth status
# Should show: "You are authenticated"

# No ANTHROPIC_API_KEY needed — SDK uses CLI credentials
```

#### Option B: Direct API Key

Uses the SDK with a direct API key, no CLI auth needed.

```bash
# 1. Get your API key from https://console.anthropic.com/
# 2. Configure bot
ANTHROPIC_API_KEY=sk-ant-api03-...    # your key
```

### 3. Install the Bot

Choose your preferred installation method:

#### Option A: Install a release

```bash
# Using uv, in an isolated tool environment
uv tool install git+https://github.com/guru431/claude-code-telegram@v1.5.0

# Or using pip, in your activated Python environment
pip install git+https://github.com/guru431/claude-code-telegram@v1.5.0
```

> **Don't have uv?** Install it with `curl -LsSf https://astral.sh/uv/install.sh | sh`.

#### Option B: From source (for development)

```bash
git clone https://github.com/guru431/claude-code-telegram.git
cd claude-code-telegram
make dev
```

The release tags contain different feature sets. The commands above install
`v1.5.0`, which provides the Claude backend. The Codex instructions in the
current documentation apply to a checkout or to a release that includes Codex.

### 4. Configure Environment

For a source checkout, copy `.env.example` to `.env` in the checkout.
For pip or uv, create `.env` in the directory where you will run
`claude-telegram-bot` and add the settings below.

**Required Configuration:**

```bash
TELEGRAM_BOT_TOKEN=1234567890:ABC-DEF1234ghIkl-zyx57W2v1u123ew11
TELEGRAM_BOT_USERNAME=your_bot_username
APPROVED_DIRECTORY=/path/to/your/projects
ALLOWED_USERS=123456789  # Your Telegram user ID
```

### 5. Get Your Telegram User ID

1. Message [@userinfobot](https://t.me/userinfobot) on Telegram
2. It will reply with your user ID number
3. Add this number to your `ALLOWED_USERS` setting

### 6. Run the Bot

From the configuration directory for a pip or uv installation:

```bash
claude-telegram-bot --debug
```

From a source checkout:

```bash
make run-debug    # Recommended for first run
make run          # Production
```

### 7. Test the Bot

1. Find your bot on Telegram (search for your bot username)
2. Send `/start` to begin
3. Try asking Claude a question about your project
4. Use `/status` to check session info

## Agentic Platform Setup

The bot includes an event-driven platform for webhooks, scheduled jobs, and proactive notifications. All features are disabled by default.

### Webhook API Server

Enable to receive external webhooks (GitHub, etc.) and route them through Claude:

```bash
ENABLE_API_SERVER=true
API_SERVER_PORT=8080
```

#### GitHub Webhook Setup

1. Generate a webhook secret:
   ```bash
   openssl rand -hex 32
   ```

2. Add to your `.env`:
   ```bash
   GITHUB_WEBHOOK_SECRET=your-generated-secret
   GITHUB_WEBHOOK_EVENTS=pull_request,issues,push
   NOTIFICATION_CHAT_IDS=123456789  # Your Telegram chat ID for notifications
   ```

3. Configure an HTTPS reverse proxy with a publicly trusted certificate. Forward
   `/webhooks/github` to the webhook listener on `http://127.0.0.1:8080`.
   In your GitHub repository, open **Settings > Webhooks > Add webhook**.
   - **Payload URL**: `https://your-server.example/webhooks/github`
   - **Content type**: `application/json`
   - **Secret**: The secret you generated
   - **Events**: Choose which events to receive (push, pull_request, issues, etc.)

4. GitHub sends a `ping` when you configure the webhook. A valid ping returns
   HTTP 200 with `status: ignored`. Test an allowed `push` from the host:
   ```bash
   body='{"ref":"refs/heads/main","repository":{"full_name":"example/demo"},"commits":[{"message":"Update setup guide"}]}'
   delivery=$(python -c 'from uuid import uuid4; print(uuid4())')
   signature=$(printf '%s' "$body" | openssl dgst -sha256 -hmac "$GITHUB_WEBHOOK_SECRET" | awk '{print $NF}')
   curl -X POST http://localhost:8080/webhooks/github \
     -H "Content-Type: application/json" \
     -H "X-GitHub-Event: push" \
     -H "X-GitHub-Delivery: $delivery" \
     -H "X-Hub-Signature-256: sha256=$signature" \
     --data-binary "$body"
   ```
   Set the shell's `GITHUB_WEBHOOK_SECRET` to the same value as the bot before
   running the test. HTTP 200 with `status: accepted` and an `event_id` means the
   bot queued the delivery. Confirm agent execution in the bot log and the
   summary in a configured notification chat.

#### Generic Webhook Setup

For non-GitHub providers, use Bearer token authentication:

```bash
WEBHOOK_API_SECRET=your-api-secret
```

Send webhooks with:
```bash
curl -X POST http://localhost:8080/webhooks/custom \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer your-api-secret" \
  -H "X-Event-Type: deployment" \
  -H "X-Delivery-ID: unique-id-123" \
  -d '{"status": "success", "environment": "production"}'
```

### Job Scheduler

Enable to run recurring Claude tasks on a cron schedule:

```bash
ENABLE_SCHEDULER=true
NOTIFICATION_CHAT_IDS=123456789  # Where to deliver results
```

An administrator can run these commands in agentic mode:

```text
/schedule add 0 9 * * mon-fri Summarize the project changes
/schedule list
/schedule remove <job_id>
```

The five cron fields are minute, hour, day of month, month, and day of week.
Use weekday names such as `mon-fri`. The schedule follows the bot host's local
time zone. Jobs created in Telegram send results to the chat where they were
created. Programmatically created jobs use their explicit recipients when
provided, or `NOTIFICATION_CHAT_IDS` by default.

### Voice Message Transcription

Enable voice message support with automatic transcription:

```bash
ENABLE_VOICE_MESSAGES=true
# Optional review before sending the transcription to the agent
VOICE_REVIEW_TRANSCRIPTION=true
```

With review enabled, select Send, Edit, or Cancel after transcription. You can
also reply with the corrected text. Cancelled or expired reviews end before
the agent starts.

Choose your transcription provider:

**Mistral Voxtral (default):**
```bash
VOICE_PROVIDER=mistral
MISTRAL_API_KEY=your-mistral-api-key
```

**OpenAI Whisper:**
```bash
VOICE_PROVIDER=openai
OPENAI_API_KEY=your-openai-api-key
```

Install the `voice` extra in the same environment as the bot:
```bash
uv tool install 'claude-code-telegram[voice] @ git+https://github.com/guru431/claude-code-telegram@v1.5.0'
pip install 'claude-code-telegram[voice] @ git+https://github.com/guru431/claude-code-telegram@v1.5.0'
poetry install --extras voice
```

Optionally override the transcription model with `VOICE_TRANSCRIPTION_MODEL` (defaults to `voxtral-mini-latest` for Mistral, `whisper-1` for OpenAI).

### Notification Recipients

Configure which Telegram chats receive proactive notifications from webhooks and scheduled jobs:

```bash
NOTIFICATION_CHAT_IDS=123456789,987654321
```

## Advanced Configuration

### Authentication Methods Comparison

| Feature | SDK + CLI Auth | SDK + API Key |
|---------|----------------|---------------|
| Performance | Best | Best |
| CLI Required | Yes | No |
| Streaming | Yes | Yes |

### Security Configuration

#### Directory Isolation
```bash
# Set to a specific project directory, not your home directory
APPROVED_DIRECTORY=/Users/yourname/projects
```

#### User Access Control
```bash
# Whitelist specific users (the only authentication method)
ALLOWED_USERS=123456789,987654321
```

### Rate Limiting

```bash
RATE_LIMIT_REQUESTS=10
RATE_LIMIT_WINDOW=60
RATE_LIMIT_BURST=20
CLAUDE_MAX_COST_PER_USER=10.0
```

### Development Setup

```bash
DEBUG=true
DEVELOPMENT_MODE=true
LOG_LEVEL=DEBUG
ENVIRONMENT=development
RATE_LIMIT_REQUESTS=100
CLAUDE_TIMEOUT_SECONDS=600
```

## Running on a Remote Mac (SSH)

If you're running the bot on a remote Mac Mini (or any Mac accessed via SSH), Claude Code's OAuth tokens stored in the macOS keychain will be inaccessible because the keychain is locked in SSH sessions. This causes Claude invocations to fail silently or with authentication errors.

### Quick Start: `make run-remote`

The simplest fix is to unlock the keychain before starting the bot:

```bash
make run-remote
```

This prompts for your keychain password, then starts the bot in a detached tmux session that persists after SSH disconnect. Manage the session with:

```bash
make remote-attach   # View logs
make remote-stop     # Kill the bot
```

### Alternative: Unlock Keychain in Shell Profile

Add this to your `~/.zshrc` or `~/.bash_profile` so the keychain unlocks automatically on SSH login:

```bash
if [ -n "$SSH_CONNECTION" ] && [ -z "$KEYCHAIN_UNLOCKED" ]; then
  security unlock-keychain ~/Library/Keychains/login.keychain-db
  export KEYCHAIN_UNLOCKED=true
fi
```

### Extend Keychain Lock Timeout

By default the keychain re-locks after a short idle period. Set it to 8 hours:

```bash
security set-keychain-settings -t 28800 ~/Library/Keychains/login.keychain-db
```

### Alternative: Use an API Key Instead

Bypass the keychain entirely by using a direct API key (Option B in the authentication section above). Set `ANTHROPIC_API_KEY` in your `.env` and the keychain is never consulted.

## Troubleshooting

### Bot doesn't respond
```bash
# Check the bot token is set, without printing it: a pasted token in a
# terminal or issue report is a live credential and must then be rotated.
[ -n "$TELEGRAM_BOT_TOKEN" ] && echo "token set (${#TELEGRAM_BOT_TOKEN} chars)" || echo "TOKEN MISSING"

# Verify user ID (message @userinfobot)
# Check bot logs
make run-debug
```

### Claude authentication issues

**SDK + CLI Auth:**
```bash
claude auth status
# If not authenticated: claude auth login
```

**SDK + API Key:**
```bash
# Verify the key is present and has the expected prefix, without printing it
case "$ANTHROPIC_API_KEY" in
  sk-ant-api03-*) echo "key set, prefix ok (${#ANTHROPIC_API_KEY} chars)" ;;
  "")             echo "ANTHROPIC_API_KEY MISSING" ;;
  *)              echo "key set but prefix is not sk-ant-api03-" ;;
esac
```

### Permission errors
```bash
# Check approved directory exists and is accessible
ls -la /path/to/your/projects
```

## Production Deployment

```bash
ENVIRONMENT=production
DEBUG=false
LOG_LEVEL=INFO
RATE_LIMIT_REQUESTS=5
CLAUDE_MAX_COST_PER_USER=5.0
SESSION_TIMEOUT_HOURS=12
```

## Getting Help

- **Documentation**: Check the main [README.md](../README.md)
- **Configuration**: See [configuration.md](configuration.md) for all options
- **Security**: See [SECURITY.md](../SECURITY.md) for security concerns
- **Issues**: [Open an issue](https://github.com/guru431/claude-code-telegram/issues)

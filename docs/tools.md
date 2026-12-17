# Available Tools

This document describes the tools that Claude Code can use when interacting through the Telegram bot. Tools are the operations Claude performs behind the scenes to read, write, search, and execute code on your behalf.

## Overview

By default, the bot allows **20 tools**. These are configured via the `CLAUDE_ALLOWED_TOOLS` environment variable and passed to the SDK as its allow-list, so a tool outside the list is never offered to Claude in the first place. Calls that are allowed by name are still checked per-call by the SDK [`can_use_tool` callback](../src/claude/sdk_integration.py) (path boundaries, secret basenames) and by [`check_bash_directory_boundary`](../src/claude/monitor.py).

When Claude uses a tool during a conversation, the tool name appears in real-time if verbose output is enabled (`/verbose 1` or `/verbose 2`). A tool outside the allow-list is not available to Claude at all, so there is no "blocked tool" message to see — narrowing the list simply removes the capability.

## Tool Reference

### File Operations

| Tool | Icon | Description |
|------|------|-------------|
| **Read** | 📖 | Read file contents from disk. Supports text files, images, PDFs, and Jupyter notebooks. |
| **Write** | ✏️ | Create a new file or overwrite an existing file with new contents. |
| **Edit** | ✏️ | Perform targeted string replacements within an existing file without rewriting the entire file. |
| **MultiEdit** | ✏️ | Apply multiple edits to a single file in one operation. Useful for making several changes at once. |

### Search & Navigation

| Tool | Icon | Description |
|------|------|-------------|
| **Glob** | 🔍 | Find files by name pattern (e.g., `**/*.py`, `src/**/*.ts`). Returns matching file paths sorted by modification time. |
| **Grep** | 🔍 | Search file contents using regular expressions. Supports filtering by file type or glob pattern, context lines, and multiple output modes. |
| **LS** | 📂 | List directory contents. |

### Execution

| Tool | Icon | Description |
|------|------|-------------|
| **Bash** | 💻 | Execute shell commands (e.g., `git`, `npm`, `pytest`, `make`). Bash path checks apply in both modes. Classic mode also checks the user's message text. |

### Notebooks

| Tool | Icon | Description |
|------|------|-------------|
| **NotebookRead** | 📓 | Read a Jupyter notebook (`.ipynb`) and return all cells with their outputs. |
| **NotebookEdit** | 📓 | Replace, insert, or delete cells in a Jupyter notebook. |

### Web

| Tool | Icon | Description |
|------|------|-------------|
| **WebFetch** | 🌐 | Fetch a URL and process its content. HTML is converted to markdown before analysis. |
| **WebSearch** | 🌐 | Search the web and return results. Useful for looking up documentation, current events, or information beyond Claude's training data. |

### Task Management

| Tool | Icon | Description |
|------|------|-------------|
| **TodoRead** | ☑️ | Read the current task list that Claude uses to track multi-step work. |
| **TodoWrite** | ☑️ | Create or update a task list to plan and track progress on complex operations. |

### Agent Orchestration

| Tool | Icon | Description |
|------|------|-------------|
| **Task** | 🧠 | Launch a sub-agent to handle complex, multi-step operations autonomously. The sub-agent runs with its own context and returns a result when finished. |
| **TaskOutput** | 🧠 | Read the output of a background sub-agent launched by **Task**. Required for retrieving results from agents that were run in the background. |
| **Skill** | 🧩 | Invoke a packaged skill — a set of instructions for a specific kind of task, loaded on demand. |

### Planning & Interaction

| Tool | Icon | Description |
|------|------|-------------|
| **AskUserQuestion** | ❓ | Ask you a multiple-choice question when a decision cannot be made from the request alone. |
| **EnterPlanMode** | 📋 | Switch to planning: research and propose an approach before changing anything. |
| **ExitPlanMode** | 📋 | Leave planning and present the finished plan for approval. |

## Verbose Output

When verbose output is enabled, each tool call is shown with its icon as Claude works:

```
You: Add type hints to utils.py

Bot: Working... (5s)
     📖 Read: utils.py
     💬 I'll add type annotations to all functions
     ✏️ Edit: utils.py
     💻 Bash: poetry run mypy src/utils.py
Bot: [Claude shows the changes and type-check results]
```

Set `VERBOSE_LEVEL` from 0 to 2 (default 1). In agentic mode `/verbose`
overrides it for your Telegram user across projects and sessions until the
bot restarts. The typing indicator refreshes about every four seconds at all levels.

| Level | Behavior |
|-------|----------|
| `/verbose 0` | Final response only (typing indicator stays active) |
| `/verbose 1` | Tool names + reasoning snippets (default) |
| `/verbose 2` | Tool names with input details + longer reasoning text |

## Configuration

### Allowing / Disallowing Tools

[Settings.claude_allowed_tools](../src/config/settings.py) defines the default SDK list. Use environment variables to override it. See [Codex](configuration.md#codex) for the separate dynamic tool mappings.

```bash
# Allow only specific tools (comma-separated)
CLAUDE_ALLOWED_TOOLS=Read,Write,Edit,Bash,Glob,Grep,LS,Task,TaskOutput,MultiEdit,NotebookRead,NotebookEdit,WebFetch,TodoRead,TodoWrite,WebSearch,Skill,AskUserQuestion,EnterPlanMode,ExitPlanMode

# Explicitly block specific tools (comma-separated, takes precedence over allowed)
CLAUDE_DISALLOWED_TOOLS=Bash,Write
```

Only in a trusted environment, `DISABLE_TOOL_VALIDATION` can clear the two lists passed to `ClaudeAgentOptions` for runs without an explicit override. This can enable MCP tools outside the default list.

```bash
# Passes BOTH allowed_tools=None AND disallowed_tools=None to the SDK, so
# CLAUDE_DISALLOWED_TOOLS stops being enforced too. Path and bash boundary
# checks still apply. An explicit per-run tool set, including the read-only
# webhook override, retains the configured denials. Trusted environments only.
DISABLE_TOOL_VALIDATION=true
```

### Security Layers

Even when a tool is allowed, additional security checks apply. The exact checks depend on the run mode:

1. **File path validation** applies to `Read`, `Write`, `Edit`, `MultiEdit`, `Grep`, `Glob`, `LS` and notebook tools. The [SDK callback](../src/claude/sdk_integration.py) checks traversal and secret basenames such as `.env`, `.ssh`, `id_rsa` and `*.pem`. The [tool path boundary](configuration.md#tool-path-boundary) also covers Bash operands and images sent via `send_image_to_user`. The narrow Claude-internal exception covers only `~/.claude/plans/` and `~/.claude/todos/`. Keep settings files outside this exception.

2. **Bash directory boundary checks** apply in all modes. The static check `check_bash_directory_boundary` covers the following cases.

   - a subshell or command substitution (`$(…)`, `` `…` ``, `<(…)`, `>(…)`) — **denied**, because its contents cannot be inspected;
   - a command that cannot be tokenized (e.g. an unclosed quote) — **denied**, fail-closed;
   - inline interpreter code (`python3 -c …`, `node -e …`, `eval "…"`) — **denied**, including through `sudo`/`env`/`xargs` wrappers, because a code string is not a path and would falsely "pass" a path check;
   - a remote URL given to `curl`/`wget`/`fetch` — **denied**, for the same reason;
   - path operands of filesystem-modifying commands (`mkdir`, `cp`, `mv`, `rm`, `tee`, `chmod`, `tar`, …), of read-only path commands (`cat`, `grep`, `sed`, `head`, …), of `find`, and every redirection target (`> file`, `2>>file`) — resolved and required to stay inside the configured boundary, and their basenames checked against the same secret blocklist;
   - directory flags of project tools (`git -C`, `poetry -C`, `npm --prefix`) — boundary-checked.

   An in-boundary command can still delete data. The check unwraps commands such as `sudo` and treats pipes as separators. Obtain authorization before destructive operations. Keep the OS sandbox enabled where supported. See [Windows limitations](../SECURITY.md#3-input-validation).

   `SANDBOX_EXCLUDED_COMMANDS` defaults to `git,poetry`. Keep `pip`, `npm`, `make` and `docker` sandboxed because installation scripts, recipes and mounts can execute code or affect the host. Pair every exclusion with directory-flag handling in `_FLAG_PATH_ONLY_COMMANDS` and `_PATH_BEARING_FLAGS` in [monitor.py](../src/claude/monitor.py). Cover changes in the [boundary tests](../tests/unit/test_claude/test_monitor.py).

3. **Message-content validation** through [validate_message_content](../src/bot/middleware/security.py) applies to ordinary classic-mode input. Callback queries and registered answers take separate paths. Agentic text is a prompt, so the shell-pattern filter is skipped. Path and tool checks remain necessary in both modes. `DISABLE_SECURITY_PATTERNS` relaxes pattern matching in [SecurityValidator](../src/security/validators.py). It does not switch off the separate middleware filter.

4. **Audit logging** (all modes) — Security violations and privileged commands are recorded for review.

### Historical changes

Version 1.4.0 replaced `ToolMonitor` with SDK tool lists and `can_use_tool`. The unregistered `threat_detection_middleware` was removed in July 2026. Its design lacked a bound on per-user state. Keep enforcement in the [registered middleware](../src/bot/core.py) and per-tool checks. See [Security](../SECURITY.md) for the full model.

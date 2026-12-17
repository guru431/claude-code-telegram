# Development Guide

This document provides detailed information for developers working on the Claude Code Telegram Bot.

## Getting Started

### Prerequisites

- Python 3.11 or higher
- Poetry 2 for dependency management and packaging
- Git for version control
- For a live bot, [Claude authentication](setup.md#2-claude-authentication-setup) or a configured [Codex backend](configuration.md#codex)

### Initial Setup

1. **Clone the repository**:
   ```bash
   git clone https://github.com/guru431/claude-code-telegram.git
   cd claude-code-telegram
   ```

2. **Install Poetry** (if not already installed):
   ```bash
   pip install poetry
   ```

3. **Install dependencies**:
   ```bash
   make dev
   ```

4. **Create configuration file**:
   ```bash
   cp .env.example .env
   # Edit .env with your development settings
   ```

## Development Workflow

### Daily Development

Run commands from the checkout root. [Makefile](../Makefile) defines the targets below. On Windows without Make, use the underlying Poetry commands or the Python interpreter in a prepared `.venv`.

This repository is public. Activate the [secret guard](../.githooks/pre-commit) once per clone with `make hooks` or `make dev`. The latter runs the hook setup first and fails if the hook is missing or not executable. Without Make, set `git config core.hooksPath .githooks` and check `git hook run pre-commit`. The hook scans staged filenames and added lines for secrets and applies the local `.sanitize-patterns` denylist when present. Keep that file private. Installing the pre-commit framework in `.git/hooks` would not replace this check. Investigate false positives without bypassing the hook.

### Available Make Commands

| Purpose | Target | Underlying command |
| --- | --- | --- |
| Development environment | `make dev` | `make hooks` followed by `poetry install` |
| Production dependencies | `make install` | `poetry install --only main` |
| Run the bot | `make run` | `poetry run claude-telegram-bot` |
| Debug logging | `make run-debug` | `poetry run claude-telegram-bot --debug` |
| Fast tests | `make test` | `poetry run pytest` |
| Format source and tests | `make format` | `poetry run black src tests` followed by `poetry run isort src tests` |
| Package version | `make version` | `poetry version -s` |

For CLI options without connecting to Telegram run `poetry run claude-telegram-bot --help`. For unattended runs add `--log-file bot.log` to rotate UTF-8 logs at 5 MiB with three backups. See [setup](setup.md) for installing optional voice support.

**Build** with `poetry build` to create the wheel and source distribution in `dist/`. Check lock consistency with `poetry check --lock`. Change dependencies in [pyproject.toml](../pyproject.toml), update [poetry.lock](../poetry.lock) with `poetry lock` and review the diff. See [version management](#version-management) before using any release target. `make help` lists targets and `make clean` removes local build, coverage and cache files.

**Lint** with `make lint`. If mypy reports a missing `openai` import in `voice_handler.py`, use `poetry install --extras voice` in the development environment. The voice libraries are optional at runtime. Keep the four checks below intact.

```bash
poetry run black --check src tests
poetry run isort --check-only src tests
poetry run flake8 src tests
poetry run python scripts/check_mypy.py
```

## Project Architecture

### Package Structure

Use the [module map](project-overview.md#components) to locate a change. Trace a [request](project-overview.md#data-flow) before changing routing, a provider, session ownership or notifications. The [entry point](../src/main.py) also owns [shutdown](project-overview.md#shutdown).

### Testing Structure

[Unit tests](../tests/unit/) follow the source layout. Shared fixtures live in [conftest.py](../tests/conftest.py). Test selection uses markers, independent of directory names. For a routing change check [test_orchestrator.py](../tests/unit/test_orchestrator.py) and [topic handlers](../tests/unit/test_bot/test_thread_mode_handlers.py).

## Code Standards

### Code Style

- **Black** formats at 88 columns. **isort** uses the Black profile.
- **flake8** reads [setup.cfg](../setup.cfg) and ignores E501.
- **mypy** requires typed function definitions (`disallow_untyped_defs`). [check_mypy.py](../scripts/check_mypy.py) compares errors for the Linux target against [mypy-baseline.txt](../scripts/mypy-baseline.txt), including duplicate counts. Remove resolved entries. Use `poetry run mypy src` for raw diagnostics.
- **autoflake** is available for unused imports. Review changes separately from `make format`.

### Type Hints

Annotate all functions, including async handlers. Use precise types for paths, configuration and optional values.

```python
from pathlib import Path

from src.config import Settings


def process_config(
    settings: Settings,
    overrides: dict[str, Path] | None = None,
) -> Path:
    """Return the directory used for this example."""
    return (overrides or {}).get("directory", settings.approved_directory)
```

### DateTime Convention

Use timezone-aware `datetime.now(UTC)`. SQLite connections use `PARSE_DECLTYPES`, so `TIMESTAMP` and `DATETIME` fields can already be Python datetimes. In [model](../src/storage/models.py) `from_row()` methods call `datetime.fromisoformat(value)` only when `isinstance(value, str)`.

### Error Handling

Use the custom exception hierarchy defined in `src/exceptions.py`:

```python
from src.exceptions import ConfigurationError

try:
    # Some operation
    pass
except ValueError as e:
    raise ConfigurationError(f"Invalid configuration: {e}") from e
```

### Logging

Use `structlog` throughout. [setup_logging](../src/main.py) emits JSON by default and uses the console renderer for debug runs. Keep tokens and unsanitized provider output out of logs.

```python
import structlog

logger = structlog.get_logger()

def some_function() -> None:
    logger.info("Operation started", operation="example", user_id=123)
    try:
        # Some operation
        logger.debug("Step completed", step="validation")
    except Exception as e:
        logger.error("Operation failed", error_type=type(e).__name__, operation="example")
        raise
```

## Testing Guidelines

### Test Organization

[pytest configuration](../pyproject.toml) sets `asyncio_mode = "auto"`, a 30-second timeout per test and four xdist workers grouped by file (`--dist=loadfile`). `make test` excludes `integration` and `manual` and has a 60-second budget. On Windows with a prepared environment run `.\.venv\Scripts\python.exe -m pytest -q`. Use `-n 0` for serial diagnostics.

```bash
# One regression
poetry run pytest tests/unit/test_config.py -k test_is_admin_empty_admin_users_disables_everyone -v -n 0
# Context loading, tool access and provider boundaries
poetry run pytest -n 0 tests/unit/test_agents.py tests/unit/test_agent_lookup.py tests/unit/test_claude/test_sdk_integration.py
# Full serial run including integrations, excluding manual cases
poetry run pytest -n 0 -m "not manual"
```

The full run includes the [secret guard tests](../tests/unit/test_review_backlog_20261115.py) in a temporary Git repository. Check requirements and authorization before running tests that need real services or incur costs. [CI](../.github/workflows/ci.yml) runs `make lint` and `make test` on Linux and a serial Windows smoke test.

```bash
poetry run pytest -n 0 tests/unit/test_review_backlog_20261212.py tests/unit/test_main.py tests/unit/test_bot/test_core_webhook.py
```

Use a fake clock and local fixtures for fast tests. Mark work requiring external services, real accounts or models as `integration`. Reserve `manual` for operator-driven cases. Measure slow tests with `poetry run pytest --durations=10` before changing their selection.

### Writing Tests

Use [create_test_config](../src/config/loader.py) with explicit overrides and a temporary directory. For example, an explicitly empty administrator list must keep privileged commands disabled.

```python
from pathlib import Path

from src.config import create_test_config


def test_empty_admin_list(tmp_path: Path) -> None:
    config = create_test_config(
        _env_file=None, approved_directory=tmp_path, allowed_users=[7], admin_users=[]
    )
    assert not config.is_admin(7)
```

Async tests can use `async def` directly. See [the SDK tests](../tests/unit/test_claude/test_sdk_integration.py) for examples using fakes.

### Test Coverage

Coverage is opt-in. Run `poetry run pytest --cov=src --cov-report=term-missing` to measure it. Aim for more than 80% overall and keep regression and boundary tests intact.

## Implementation Status

Use the [module map](project-overview.md#components) for current paths. The original implementation plan used these milestone numbers.

| Milestones | Historical scope |
| --- | --- |
| TODO-1 to TODO-3 | Poetry packaging, exceptions, logging, testing, settings, environment profiles, feature flags, whitelist, validation, rate limiting and audit |
| TODO-4 to TODO-6 | Telegram routing and keyboards, streaming, session persistence, timeouts, tool checks, cost reporting, SQLite repositories and migrations |
| TODO-7 | File and image handling, Git, quick actions and export to Markdown, JSON and HTML. These features shipped. |
| TODO-8 and TODO-9 | Proposed end-to-end, performance, security and load testing, Docker and Kubernetes deployment, user, admin and API guides |

For versioned changes see the [changelog](../CHANGELOG.md). The [archived SDK review](archive/SDK_DUPLICATION_REVIEW.md) describes the earlier integration.

## Development Environment Configuration

### Required Environment Variables

Use a private `.env` based on [.env.example](../.env.example). Set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_USERNAME`, an existing `APPROVED_DIRECTORY` and the test user's Telegram ID in `ALLOWED_USERS`. Follow [authentication setup](setup.md#2-claude-authentication-setup) and [access control](configuration.md#user-access-control). Keep keys out of examples, logs and diffs.

### Running in Development Mode

Use an isolated test bot and directory. Run `make run-debug` for debug logging. Select `ENVIRONMENT=development` only if you intend to use the [relaxed development profile](configuration.md#development-environment). The default profile is production. Do not start a second polling instance with the same token.

## Version Management

### How versioning works

The version is defined in a single place: `pyproject.toml`. At runtime, `src/__init__.py` reads it via `importlib.metadata`. There is no hardcoded version string to keep in sync.

### Cutting a release

Only run these targets with explicit authorization to publish. Check the staged changes and `make version` first. `make release` pushes the branch and the existing tag for the current version. It requires the tag to exist locally.

```bash
# Bump the version (choose one) — commits, tags, and pushes automatically
make bump-patch    # 1.2.0 -> 1.2.1
make bump-minor    # 1.2.0 -> 1.3.0
make bump-major    # 1.2.0 -> 2.0.0
```

`make bump-*` runs `poetry version`, commits `pyproject.toml`, creates a git tag, and pushes both to GitHub. Pushing a new `v*` tag triggers the [release workflow](../.github/workflows/release.yml).

1. Checks Black, isort and flake8, then runs the fast test suite
2. Creates a GitHub Release with auto-generated release notes
3. Updates the rolling `latest` git tag (stable releases only)

### Pre-releases

Tags containing `-rc`, `-beta`, or `-alpha` (e.g. `v1.3.0-rc1`) are marked as pre-releases on GitHub and do **not** update the `latest` tag.

## Contributing

### Before Submitting a PR

1. Reproduce the issue or identify the contract and run the relevant tests before and after the change. Update examples and documentation with the implementation.
2. Run `make format` if needed, review the diff, then run `make lint` and `make test`. For packaging changes also check the lock and build the distributions. Report skipped checks and their reasons.
3. Check relative links and anchors after moving content. Review `git diff --check` and the staged diff. Run `git hook run pre-commit` with the intended files staged. A clean hook run on an empty index checks no content.

### Commit Message Format

Use conventional commits:

```
feat: add rate limiting functionality
fix: resolve configuration validation issue
docs: update development guide
test: add tests for authentication system
```

### Code Review Guidelines

- All code must pass linting and type checking
- Test coverage should not decrease
- New features require documentation updates
- Security-related changes require extra review

## Common Development Tasks

### Adding a New Bot Command

1. Choose the supported modes in [MessageOrchestrator](../src/bot/orchestrator.py). In agentic mode implement the handler there and register it in `_register_agentic_handlers()`. Register before the unknown-command fallback, which forwards unrecognized slash commands to the agent.
2. For classic mode put the handler in [handlers/command.py](../src/bot/handlers/command.py) and register it in `_register_classic_handlers()`. Reuse a shared handler across modes when appropriate. For example, `/sync_threads` is registered in both modes only with `ENABLE_PROJECT_THREADS=true`.
3. Update each applicable branch of `get_bot_commands()`, help text and the [English](../README.md#commands) and [Russian](../README.ru.md#команды) command lists. Keep command routing and menu visibility consistent.
4. Enforce access in the handler, including `Settings.is_admin()` for privileged operations. Log the command and denials through the audit logger. Follow the [Telegram output rules](project-overview.md#telegram-output).
5. Update [registration and menu tests](../tests/unit/test_orchestrator.py) and exercise the applicable topic, permission and [quick-action](../tests/unit/test_bot/test_quick_action_contract.py) paths. Run `poetry run pytest -n 0 tests/unit/test_orchestrator.py tests/unit/test_bot/test_thread_mode_handlers.py tests/unit/test_bot/test_quick_action_contract.py`.

### Adding a New Configuration Option

1. **Add to Settings class** in `src/config/settings.py`:
   ```python
   new_setting: bool = Field(False, description="Description of new setting")
   ```

2. **Add to .env.example** with documentation

3. **Add validation** if needed

4. **Write tests** in `tests/unit/test_config.py`

5. **Update documentation** in [configuration.md](configuration.md). For changes to `claude_allowed_tools` also update [tools.md](tools.md), `.env.example` and `_TOOL_ICONS` in [orchestrator.py](../src/bot/orchestrator.py).

### Adding a New Feature Flag

1. **Add property** to `FeatureFlags` class in `src/config/features.py`:
   ```python
   @property
   def new_feature_enabled(self) -> bool:
       return self.settings.enable_new_feature
   ```

2. **Add to enabled features list**

3. **Write tests**

### Debugging Configuration Issues

1. **Use debug logging**:
   ```bash
   make run-debug
   ```

2. **Check validation errors** in the logs

3. Verify that the required settings are present without printing their values. Check [configuration precedence](configuration.md#configuration-sources).
4. Exercise parsing and validation with `poetry run pytest -n 0 tests/unit/test_config.py tests/unit/test_environments.py`. Never paste environment dumps into reports.

## Troubleshooting

### Common Issues

1. **Import errors**: Check the interpreter with `poetry env info --executable` and run commands through `poetry run`

2. **Configuration validation errors**: Check that required environment variables are set

3. **Test failures**: Ensure test dependencies are installed (`make dev`)

4. **Type checking errors**: Run `poetry run mypy src` to see detailed errors

5. **Poetry issues**: Run `poetry check --lock` to check the lock against the manifest

### Getting Help

- Check the logs with `make run-debug`
- Review test output with `make test`
- Examine the implementation documentation in `docs/`
- Look at existing code patterns in the completed modules

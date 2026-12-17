# Contributing to Claude Code Telegram Bot

Thank you for your interest in contributing! This document provides guidelines for contributing to the project.

## Development Status

Review the [implemented features](docs/project-overview.md#key-features) and [release history](CHANGELOG.md) before proposing a change. The [development guide](docs/development.md#implementation-status) explains the original milestones.

## Getting Started

### Prerequisites

- Python 3.11 or higher
- Poetry 2 for dependency management
- Git for version control

### Setting Up Development Environment

1. **Fork and clone the repository**:
   ```bash
   git clone https://github.com/your-username/claude-code-telegram.git
   cd claude-code-telegram
   ```

2. **Install dependencies**:
   ```bash
   make dev
   ```
   > **Linux users**: If `make dev` shows a `DBusErrorResponse` / `ItemNotFoundException`
   > error for `aiolimiter`, this is a known Poetry keyring issue on Linux. To prevent
   > it, disable the keyring backend before running `make dev`:
   > ```bash
   > PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring make dev
   > ```
   > Or configure Poetry once to disable keyring globally:
   > ```bash
   > poetry config keyring.enabled false
   > make dev
   > ```
   > If you already ran `make dev` and see 2 test failures, install `aiolimiter`
   > manually and re-run tests:
   > ```bash
   > poetry run pip install aiolimiter
   > make test
   > ```

3. **Set up configuration**:
   ```bash
   cp .env.example .env
   # Edit .env with your development settings
   ```

4. **Verify setup** using the [development checks](docs/development.md#available-make-commands).
   ```bash
   make test
   make lint
   ```

## Development Workflow

### Before Starting Work

1. **Check existing issues** for similar work
2. **Create an issue** if none exists
3. **Comment on the issue** to indicate you're working on it
4. **Create a feature branch** from main

### Making Changes

1. Find the affected component in the [module map](docs/project-overview.md#components). Follow the [command checklist](docs/development.md#adding-a-new-bot-command) when changing Telegram commands.
2. Write tests for the behavior or contract. Follow the [test selection rules](docs/development.md#testing-guidelines) and run `make test`.
3. Run `make format` as needed, then `make lint`. Check the [pre-commit hook](docs/development.md#daily-development).
4. Update the relevant guides and links.

### Code Standards

Use the [development examples](docs/development.md#code-standards) for type annotations, exception handling, SQLite timestamps and structured logging. For async handlers, annotate both parameters and the return value.

```python
from pathlib import Path
from typing import Any


async def process_data(
    items: list[dict[str, Any]],
    config: Path | None = None,
) -> bool:
    """Process data with optional config."""
    # Implementation
    return True
```

## Contribution Types

### Bot features

[Uploads, image handling, Git, quick actions and session export](src/bot/features/) already have implementations. Check the [bot tests](tests/unit/test_bot/) and [current commands](README.md#commands) before extending them.

### Documentation Improvements

- API documentation
- User guides
- Deployment guides
- Architecture documentation

### Testing Improvements

- Integration tests
- End-to-end tests
- Performance tests
- Security tests

## Submitting Changes

### Pull Request Process

1. **Ensure tests pass**:
   ```bash
   make test
   make lint
   ```

2. **Update documentation** if needed

3. **Create pull request** with:
   - Clear title and description
   - Reference to related issue
   - List of changes made
   - Screenshots if UI-related

4. **Respond to review feedback** promptly

### Commit Message Format

Use conventional commits:

```
feat: add rate limiting functionality
fix: resolve configuration validation issue  
docs: update development guide
test: add tests for authentication system
refactor: reorganize bot handlers
```

### Pull Request Template

```markdown
## Description
Brief description of changes made.

## Related Issue
Fixes #123

## Type of Change
- [ ] Bug fix
- [ ] New feature  
- [ ] Breaking change
- [ ] Documentation update

## Testing
- [ ] Tests added/updated
- [ ] All tests pass
- [ ] Manual testing completed

## Checklist
- [ ] Code follows project style guidelines
- [ ] Self-review completed
- [ ] Documentation updated
- [ ] No breaking changes (or clearly documented)
```

## Code Review Guidelines

### For Contributors

- **Self-review** your code before submitting
- **Write clear commit messages** and PR descriptions
- **Respond promptly** to review feedback
- **Keep PRs focused** on a single change
- **Add tests** for new functionality

### For Reviewers

- **Be constructive** and helpful in feedback
- **Test functionality** when possible
- **Check for security implications**
- **Verify documentation updates**
- **Ensure tests are comprehensive**

## Issue Guidelines

### Bug Reports

```markdown
**Describe the bug**
A clear description of what the bug is.

**To Reproduce**
Steps to reproduce the behavior.

**Expected behavior**
What you expected to happen.

**Environment**
- OS: [e.g. macOS, Linux]
- Python version: [e.g. 3.9]
- Poetry version: [e.g. 1.7.1]

**Additional context**
Any other context about the problem.
```

### Feature Requests

```markdown
**Is your feature request related to a problem?**
A clear description of what the problem is.

**Describe the solution you'd like**
A clear description of what you want to happen.

**Describe alternatives you've considered**
Alternative solutions or features you've considered.

**Additional context**
Any other context about the feature request.
```

## Security

### Reporting Security Issues

Report security concerns privately through [GitHub Security Advisories](SECURITY.md#reporting-a-vulnerability). Include the details requested there. Do not file a public issue or disclose details before the maintainers respond.

### Security Guidelines

- **Never commit secrets** or credentials
- **Validate all inputs** thoroughly
- **Use parameterized queries** for database operations
- **Follow principle of least privilege**
- **Log security-relevant events**

## Development Environment

### Required Tools

- **Poetry**: Dependency management
- **Black**: Code formatting  
- **isort**: Import sorting
- **flake8**: Linting
- **mypy**: Type checking
- **pytest**: Testing

### Recommended IDE Setup

#### VS Code
```json
{
    "python.defaultInterpreterPath": ".venv/bin/python",
    "python.formatting.provider": "black",
    "python.linting.enabled": true,
    "python.linting.flake8Enabled": true,
    "python.linting.mypyEnabled": true
}
```

#### PyCharm
- Configure Poetry interpreter
- Enable Black formatting
- Enable flake8 and mypy inspections

## Community Guidelines

### Code of Conduct

- **Be respectful** and inclusive
- **Welcome newcomers** and help them get started
- **Give constructive feedback**
- **Focus on the code**, not the person
- **Assume good intentions**

### Communication

- **Use clear, concise language**
- **Provide context** in issues and PRs
- **Ask questions** when unsure
- **Share knowledge** and help others

## Getting Help

### Documentation
- Check `docs/` directory for guides
- Review existing code for patterns
- Read the configuration guide

### Asking Questions
- Search existing issues first
- Provide context and examples
- Include relevant environment details
- Be specific about what you've tried

### Debugging
- Use `make run-debug` for detailed logging
- Check test output with `make test`
- Follow the [type checking guide](docs/development.md#code-style) to distinguish new errors from known diagnostics

## Recognition

Contributors will be recognized in:
- `CHANGELOG.md` for their contributions
- Project documentation
- Release notes

Thank you for contributing to Claude Code Telegram Bot! 🚀

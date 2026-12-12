"""Claude-specific exceptions.

The base classes live in :mod:`src.exceptions` (one tree under
``ClaudeCodeTelegramError``) and are re-exported here, so ``except ClaudeError``
catches the same classes whichever module it was imported from.
"""

from typing import Optional

from ..exceptions import (
    ClaudeError,
    ClaudeParsingError,
    ClaudeProcessError,
    ClaudeTimeoutError,
)

__all__ = [
    "ClaudeError",
    "ClaudeTimeoutError",
    "ClaudeProcessError",
    "ClaudeSessionUnavailable",
    "ClaudeParsingError",
    "ClaudeSessionError",
    "ClaudeMCPError",
]


class ClaudeSessionError(ClaudeError):
    """Session management error."""


class ClaudeSessionUnavailable(ClaudeProcessError):
    """A backend rejected a missing session before any work started."""


class ClaudeMCPError(ClaudeError):
    """MCP server connection or configuration error."""

    def __init__(self, message: str, server_name: Optional[str] = None):
        super().__init__(message)
        self.server_name = server_name

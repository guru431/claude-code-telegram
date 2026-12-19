"""High-level Claude Code integration facade.

Provides simple interface for bot handlers.
"""

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

import structlog

from ..agents.types import AgentBackend, StreamCallback
from ..config.settings import Settings
from ..projects.registry import canonical_path_key
from .exceptions import ClaudeProcessError, ClaudeSessionUnavailable, ClaudeTimeoutError
from .local_sessions import find_latest_local_session
from .sdk_integration import ClaudeResponse
from .session import ClaudeSession, SessionManager

logger = structlog.get_logger()

# Substrings that indicate the resumed session no longer exists on Claude's
# side (expired/deleted), which is the only situation where silently retrying
# as a fresh session is safe — no tool side effects have run yet.
_SESSION_GONE_MARKERS = (
    "no conversation found",
    "no such session",
    "session not found",
    "could not resume",
    "session does not exist",
    "unknown session",
    "session expired",
    "invalid session",
)


def _is_session_gone_error(error: Exception) -> bool:
    """Return True if *error* means the resumed session is missing/expired.

    Timeouts and process crashes are NOT session-gone — replaying the prompt
    after a mutating tool already ran would duplicate side effects (or double
    the wait on timeout), so those must propagate instead of triggering a
    fresh-session restart.
    """
    if isinstance(error, (ClaudeTimeoutError, ClaudeProcessError)):
        return False
    text = str(error).lower()
    return any(marker in text for marker in _SESSION_GONE_MARKERS)


class ClaudeIntegration:
    """Main integration point for Claude Code."""

    def __init__(
        self,
        config: Settings,
        sdk_manager: Optional[AgentBackend] = None,
        session_manager: Optional[SessionManager] = None,
    ):
        """Initialize Claude integration facade."""
        if session_manager is None:
            raise ValueError(
                "session_manager is required: ClaudeIntegration methods depend "
                "on it and would otherwise raise AttributeError"
            )
        # sdk_manager is required for the same reason session_manager is, plus a
        # security one: a default-constructed ClaudeSDKManager has no
        # SecurityValidator, so options.can_use_tool is never wired and the only
        # remaining tool-level protection (path boundaries, secret basenames,
        # bash directory checks) silently disappears. Fail loudly instead.
        if sdk_manager is None:
            raise ValueError(
                "sdk_manager is required: a default-constructed ClaudeSDKManager "
                "has no SecurityValidator, which disables the can_use_tool "
                "tool-level checks"
            )
        self.config = config
        self.sdk_manager = sdk_manager
        self.session_manager = session_manager

    async def run_command(
        self,
        prompt: str,
        working_directory: Path,
        user_id: int,
        session_id: Optional[str] = None,
        on_stream: Optional[StreamCallback] = None,
        force_new: bool = False,
        allowed_tools_override: Optional[List[str]] = None,
        images: Optional[List[Dict[str, str]]] = None,
        interrupt_event: Optional["asyncio.Event"] = None,
        ephemeral: bool = False,
    ) -> ClaudeResponse:
        """Run Claude Code command with full integration.

        *allowed_tools_override* restricts the tools the SDK may use for this
        run, overriding ``claude_allowed_tools`` (and ignoring
        ``DISABLE_TOOL_VALIDATION``). Used to run untrusted, unattended
        triggers (e.g. webhooks) with a read-only tool set.

        *ephemeral* runs without a persistent session: nothing is written to the
        ``sessions`` table and the run does not consume a slot in the subject's
        session quota. Used by the bus (webhooks, cron), whose one-shot runs
        would otherwise evict the owner's real sessions.
        """
        logger.info(
            "Running Claude command",
            user_id=user_id,
            working_directory=str(working_directory),
            session_id=session_id,
            prompt_length=len(prompt),
            force_new=force_new,
        )

        # If no session_id provided, try to find an existing session for this
        # user+directory combination (auto-resume).
        # Skip auto-resume when force_new is set (e.g. after /new command).
        if force_new:
            session_id = None
        if not session_id and not force_new:
            existing_session = await self._find_resumable_session(
                user_id, working_directory
            )
            if existing_session:
                session_id = existing_session.session_id
                logger.info(
                    "Auto-resuming existing session for project",
                    session_id=session_id,
                    project_path=str(working_directory),
                    user_id=user_id,
                )

        # Get or create session
        session = await self.session_manager.get_or_create_session(
            user_id, working_directory, session_id, ephemeral=ephemeral
        )

        # Execute command
        try:
            # Continue session if we have an existing session with a real ID
            should_continue = not session.is_new_session and bool(session.session_id)

            # For new sessions, don't pass session_id to Claude Code
            claude_session_id = session.session_id if should_continue else None

            try:
                response = await self._execute(
                    prompt=prompt,
                    working_directory=working_directory,
                    session_id=claude_session_id,
                    continue_session=should_continue,
                    stream_callback=on_stream,
                    allowed_tools_override=allowed_tools_override,
                    images=images,
                    interrupt_event=interrupt_event,
                    ephemeral=ephemeral,
                )
            except ClaudeSessionUnavailable:
                if claude_session_id:
                    try:
                        await self.session_manager.remove_session(claude_session_id)
                    except Exception:
                        logger.exception(
                            "Could not archive unavailable agent session",
                            session_id=claude_session_id,
                        )
                raise
            except Exception as resume_error:
                # If resume failed *because the session is gone* (expired/missing
                # on Claude's side), retry as a fresh session. Do NOT restart on
                # timeouts or process crashes: a mutating tool may already have
                # run, so replaying the whole prompt would duplicate side effects
                # (and double the wait on timeout). Those propagate unchanged.
                if should_continue and _is_session_gone_error(resume_error):
                    logger.warning(
                        "Session resume failed, starting fresh session",
                        failed_session_id=claude_session_id,
                        error=str(resume_error),
                    )
                    # Clean up the stale session only if it has a real ID.
                    # A new session that crashed before getting an ID from
                    # Claude would have an empty session_id; calling
                    # remove_session("") would no-op against storage but
                    # still mutate the in-memory cache unexpectedly.
                    if session.session_id:
                        await self.session_manager.remove_session(session.session_id)

                    # Create a fresh session and retry
                    session = await self.session_manager.get_or_create_session(
                        user_id, working_directory, ephemeral=ephemeral
                    )
                    response = await self._execute(
                        prompt=prompt,
                        working_directory=working_directory,
                        session_id=None,
                        continue_session=False,
                        stream_callback=on_stream,
                        allowed_tools_override=allowed_tools_override,
                        images=images,
                        interrupt_event=interrupt_event,
                        ephemeral=ephemeral,
                    )
                else:
                    raise

            response.ephemeral = ephemeral
            # A failed resume may have replaced the original session. Keep a
            # timed-out fresh run only if the backend gave us a resumable ID.
            if session.is_new_session and response.is_error:
                if response.error_type != "timeout" or not response.session_id:
                    return response
            # Update session (assigns real session_id for new sessions)
            await self.session_manager.update_session(session, response)

            # On resume Claude may fork to a *new* session_id. Don't clobber a
            # valid, differing response.session_id with the stale in-memory id —
            # re-key the session to the forked id so the conversation stays
            # resumable. Otherwise fall back to the session's stored id.
            if response.session_id and response.session_id != session.session_id:
                await self.session_manager.migrate_session_id(
                    session, response.session_id
                )
            else:
                response.session_id = session.session_id

            if not response.session_id:
                logger.warning(
                    "No session_id after execution; session cannot be resumed",
                    user_id=user_id,
                )

            logger.info(
                "Claude command completed",
                session_id=response.session_id,
                cost=response.cost,
                duration_ms=response.duration_ms,
                num_turns=response.num_turns,
                is_error=response.is_error,
            )

            return response

        except Exception as e:
            logger.error(
                "Claude command failed",
                error=str(e),
                user_id=user_id,
                session_id=session.session_id,
            )
            if isinstance(e, ClaudeTimeoutError) and e.session_id:
                await self._keep_timed_out_session(session, e)
            raise

    async def _keep_timed_out_session(
        self, session: ClaudeSession, error: ClaudeTimeoutError
    ) -> None:
        """Make the session of a timed-out run resumable.

        The CLI saved the conversation up to the timeout. Persisting its id
        lets the next message continue it instead of starting over without the
        question that timed out (owner's call, 2026-10-20). Mirrors the success
        path: assign the id to a new session, re-key a forked one.
        """
        response = ClaudeResponse(
            content=error.partial_content,
            session_id=error.session_id or "",
            cost=0.0,
            duration_ms=0,
            num_turns=0,
            is_error=True,
            error_type="timeout",
        )
        try:
            await self.session_manager.update_session(session, response)
            if response.session_id != session.session_id:
                await self.session_manager.migrate_session_id(
                    session, response.session_id
                )
        except Exception as keep_error:
            # The timeout is what the caller has to see; this is best effort.
            logger.warning(
                "Could not keep the timed-out session resumable",
                session_id=error.session_id,
                error=str(keep_error),
            )

    async def _execute(
        self,
        prompt: str,
        working_directory: Path,
        session_id: Optional[str] = None,
        continue_session: bool = False,
        stream_callback: Optional[StreamCallback] = None,
        allowed_tools_override: Optional[List[str]] = None,
        images: Optional[List[Dict[str, str]]] = None,
        interrupt_event: Optional[asyncio.Event] = None,
        ephemeral: bool = False,
    ) -> ClaudeResponse:
        """Execute command via SDK."""
        return await self.sdk_manager.execute_command(
            prompt=prompt,
            working_directory=working_directory,
            session_id=session_id,
            continue_session=continue_session,
            stream_callback=stream_callback,
            allowed_tools_override=allowed_tools_override,
            images=images,
            interrupt_event=interrupt_event,
            ephemeral=ephemeral,
        )

    async def find_resumable_session(
        self,
        user_id: int,
        working_directory: Path,
    ) -> Optional["ClaudeSession"]:  # noqa: F821
        """Answer "which session would resume in this directory?".

        Public counterpart of :meth:`_find_resumable_session`: five handlers
        outside this class (``/cd``, ``/status``, the directory callback,
        ``/repo`` and the project-thread router) need exactly this answer, which
        makes it part of the facade's API rather than an internal detail.
        """
        return await self._find_resumable_session(user_id, working_directory)

    async def _find_resumable_session(
        self,
        user_id: int,
        working_directory: Path,
    ) -> Optional["ClaudeSession"]:  # noqa: F821
        """Find the most recent resumable session for a user in a directory.

        First checks the bot's own SQLite storage. If nothing is found and the
        user is an admin, falls back to scanning ``~/.claude/projects/`` for
        sessions started in VS Code or the CLI, so the operator can seamlessly
        continue them via the bot.

        The admin gate matches ``/sessions`` and the ``resume:`` callback:
        sessions discovered on disk carry no Telegram owner, so resuming one
        replays whatever another operator (or the local CLI) was doing into this
        user's context. Auto-resume used to skip that check entirely, which made
        the silent path more permissive than the explicit one.

        Returns the session if one exists that is non-expired and has a real
        (non-temporary) session ID from Claude. Returns None otherwise.
        """
        from .session import ClaudeSession

        sessions = await self.session_manager._get_user_sessions(user_id)

        project_key = canonical_path_key(working_directory.resolve())
        matching_sessions = [
            s
            for s in sessions
            if canonical_path_key(s.project_path.resolve()) == project_key
            and bool(s.session_id)
            and not s.is_expired(self.config.session_timeout_hours)
        ]

        if matching_sessions:
            return max(matching_sessions, key=lambda s: s.last_used)

        # Fallback: discover sessions from ~/.claude/projects/ (VS Code / CLI).
        # Admins only — see the docstring. A non-admin with no session of their
        # own simply starts a new one.
        if not self.config.is_admin(user_id):
            return None

        # Synchronous JSONL filesystem scan — offload to a thread so it does not
        # block the event loop.
        known_ids = {s.session_id for s in sessions if s.session_id}
        local = await asyncio.to_thread(
            find_latest_local_session, working_directory, exclude_ids=known_ids
        )
        # _encode_path() collapses distinct dirs to the same folder name, so the
        # folder match alone can return a *sibling* directory's session. Verify
        # the session's recorded cwd actually equals the requested directory
        # before resuming, or we'd resume cross-project history into the wrong
        # context. A blank/unresolvable cwd is rejected (fail closed).
        if local and local.cwd:
            # Compared as the registry compares project paths: case folds on
            # macOS too, where resolve() keeps the spelling it was given.
            try:
                same_dir = canonical_path_key(
                    Path(local.cwd).resolve()
                ) == canonical_path_key(working_directory.resolve())
            except (ValueError, OSError):
                same_dir = False
            if not same_dir:
                logger.info(
                    "Ignoring local session from a different directory",
                    session_id=local.session_id,
                    local_cwd=local.cwd,
                    requested=str(working_directory),
                )
                local = None
        elif local:
            logger.info(
                "Ignoring local session without a recorded cwd",
                session_id=local.session_id,
                requested=str(working_directory),
            )
            local = None
        if local:
            logger.info(
                "Found local CLI/VS Code session to resume",
                session_id=local.session_id,
                cwd=local.cwd,
                source="~/.claude/projects",
            )
            # Wrap as a ClaudeSession so the rest of the flow works unchanged
            from datetime import UTC, datetime

            return ClaudeSession(
                session_id=local.session_id,
                user_id=user_id,
                project_path=working_directory,
                created_at=local.timestamp,
                last_used=datetime.now(UTC),
            )

        return None

    async def continue_session(
        self,
        user_id: int,
        working_directory: Path,
        prompt: Optional[str] = None,
        on_stream: Optional[StreamCallback] = None,
    ) -> Optional[ClaudeResponse]:
        """Continue the most recent session."""
        logger.info(
            "Continuing session",
            user_id=user_id,
            working_directory=str(working_directory),
            has_prompt=bool(prompt),
        )

        # Get user's sessions
        sessions = await self.session_manager._get_user_sessions(user_id)

        # Find most recent session in this directory (exclude sessions without IDs)
        project_key = canonical_path_key(working_directory.resolve())
        matching_sessions = [
            s
            for s in sessions
            if canonical_path_key(s.project_path.resolve()) == project_key
            and bool(s.session_id)
        ]

        if not matching_sessions:
            logger.info("No matching sessions found", user_id=user_id)
            return None

        # Get most recent
        latest_session = max(matching_sessions, key=lambda s: s.last_used)

        # Continue session with default prompt if none provided
        # Claude CLI requires a prompt, so we use a placeholder
        return await self.run_command(
            prompt=prompt or "Please continue where we left off",
            working_directory=working_directory,
            user_id=user_id,
            session_id=latest_session.session_id,
            on_stream=on_stream,
        )

    async def get_session_info(
        self, session_id: str, user_id: int
    ) -> Optional[Dict[str, Any]]:
        """Get session information (scoped to requesting user)."""
        return await self.session_manager.get_session_info(session_id, user_id)

    async def get_user_sessions(self, user_id: int) -> List[Dict[str, Any]]:
        """Get all sessions for a user."""
        sessions = await self.session_manager._get_user_sessions(user_id)
        return [
            {
                "session_id": s.session_id,
                "project_path": str(s.project_path),
                "created_at": s.created_at.isoformat(),
                "last_used": s.last_used.isoformat(),
                "total_cost": s.total_cost,
                "message_count": s.message_count,
                "tools_used": s.tools_used,
                "expired": s.is_expired(self.config.session_timeout_hours),
            }
            for s in sessions
        ]

    async def cleanup_expired_sessions(self) -> int:
        """Clean up expired sessions."""
        return await self.session_manager.cleanup_expired_sessions()

    async def get_user_summary(self, user_id: int) -> Dict[str, Any]:
        """Get comprehensive user summary."""
        session_summary = await self.session_manager.get_user_session_summary(user_id)

        return {
            "user_id": user_id,
            **session_summary,
        }

    async def shutdown(self) -> None:
        """Shutdown integration and cleanup resources."""
        logger.info("Shutting down Claude integration")

        await self.cleanup_expired_sessions()

        logger.info("Claude integration shutdown complete")

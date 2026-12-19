"""Claude Code session management."""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

import structlog

from ..config.settings import Settings
from ..projects.registry import canonical_path_key
from .sdk_integration import ClaudeResponse

logger = structlog.get_logger()


def _to_utc(dt: datetime) -> datetime:
    """Normalize datetime to timezone-aware UTC.

    Backward compatibility: legacy persisted sessions may contain naive
    timestamps; treat naive values as UTC.
    """
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass
class ClaudeSession:
    """Claude Code session state."""

    session_id: str
    user_id: int
    project_path: Path
    created_at: datetime
    last_used: datetime
    total_cost: float = 0.0
    total_turns: int = 0
    message_count: int = 0
    tools_used: List[str] = field(default_factory=list)
    is_new_session: bool = False  # True if session hasn't been sent to Claude Code yet
    # Ephemeral sessions belong to a single bus-driven run (webhook, cron). They
    # are never written to storage and never counted against
    # ``max_sessions_per_user``, so automation cannot evict a person's working
    # sessions or fill their /sessions list with one-shot rows.
    ephemeral: bool = False

    def is_expired(self, timeout_hours: int) -> bool:
        """Check if session has expired."""
        age = datetime.now(UTC) - _to_utc(self.last_used)
        return age > timedelta(hours=timeout_hours)

    def update_usage(self, response: ClaudeResponse) -> None:
        """Update session with usage from response."""
        self.last_used = _to_utc(datetime.now(UTC))
        self.total_cost += response.cost
        self.total_turns += response.num_turns
        self.message_count += 1

        # Track unique tools
        if response.tools_used:
            for tool in response.tools_used:
                tool_name = tool.get("name")
                if tool_name and tool_name not in self.tools_used:
                    self.tools_used.append(tool_name)

    def to_dict(self) -> Dict:
        """Convert session to dictionary for storage."""
        return {
            "session_id": self.session_id,
            "user_id": self.user_id,
            "project_path": str(self.project_path),
            "created_at": self.created_at.isoformat(),
            "last_used": self.last_used.isoformat(),
            "total_cost": self.total_cost,
            "total_turns": self.total_turns,
            "message_count": self.message_count,
            "tools_used": self.tools_used,
        }

    @classmethod
    def from_dict(cls, data: Dict) -> "ClaudeSession":
        """Create session from dictionary."""
        return cls(
            session_id=data["session_id"],
            user_id=data["user_id"],
            project_path=Path(data["project_path"]),
            created_at=_to_utc(datetime.fromisoformat(data["created_at"])),
            last_used=_to_utc(datetime.fromisoformat(data["last_used"])),
            total_cost=data.get("total_cost", 0.0),
            total_turns=data.get("total_turns", 0),
            message_count=data.get("message_count", 0),
            tools_used=data.get("tools_used", []),
        )


class SessionStorage:
    """Abstract base class for session storage."""

    async def save_session(self, session: ClaudeSession) -> None:
        """Save session to storage."""
        raise NotImplementedError

    async def load_session(
        self, session_id: str, user_id: int
    ) -> Optional[ClaudeSession]:
        """Load session owned by user_id from storage."""
        raise NotImplementedError

    async def delete_session(self, session_id: str) -> None:
        """Delete session from storage."""
        raise NotImplementedError

    async def get_user_sessions(self, user_id: int) -> List[ClaudeSession]:
        """Get all sessions for a user."""
        raise NotImplementedError

    async def get_all_sessions(self) -> List[ClaudeSession]:
        """Get all sessions."""
        raise NotImplementedError

    async def session_known(self, session_id: str) -> bool:
        """Whether the bot ever recorded *session_id*, for any user, active or
        not."""
        raise NotImplementedError


class SessionManager:
    """Manage Claude Code sessions."""

    def __init__(self, config: Settings, storage: SessionStorage):
        """Initialize session manager."""
        self.config = config
        self.storage = storage
        self.active_sessions: Dict[str, ClaudeSession] = {}
        self._save_lock = asyncio.Lock()

    async def get_or_create_session(
        self,
        user_id: int,
        project_path: Path,
        session_id: Optional[str] = None,
        ephemeral: bool = False,
    ) -> ClaudeSession:
        """Get existing session or create new one.

        With *ephemeral* set the session exists only for the duration of one run:
        it is not persisted, not cached, and does not consume a slot in the
        user's ``max_sessions_per_user`` quota.
        """
        logger.info(
            "Getting or creating session",
            user_id=user_id,
            project_path=str(project_path),
            session_id=session_id,
            ephemeral=ephemeral,
        )

        if ephemeral:
            return ClaudeSession(
                session_id="",
                user_id=user_id,
                project_path=project_path,
                created_at=datetime.now(UTC),
                last_used=datetime.now(UTC),
                is_new_session=True,
                ephemeral=True,
            )

        # Check for existing session
        if session_id and session_id in self.active_sessions:
            session = self.active_sessions[session_id]
            if session.user_id != user_id:
                # Ownership mismatch is a hard security boundary — never serve
                # another user's cached session. Falling through to load_session
                # already filters by user_id at the DB layer, but we still drop
                # the requested session_id so we don't lazily re-attach to it.
                logger.warning(
                    "Session ownership mismatch in active cache",
                    session_id=session_id,
                    session_owner=session.user_id,
                    requesting_user=user_id,
                )
                session_id = None
            elif self._can_resume(session, project_path):
                logger.debug("Using active session", session_id=session_id)
                return session

        # Try to load from storage (filtered by user_id)
        if session_id:
            session = await self.storage.load_session(session_id, user_id)
            if session and self._can_resume(session, project_path):
                self.active_sessions[session_id] = session
                logger.info("Loaded session from storage", session_id=session_id)
                return session

        # An id the bot never recorded belongs to a session Claude Code started
        # outside the bot (VS Code, the CLI), which auto-resume and the
        # /sessions resume button hand to admins only. Resume it: dropping the
        # id started a new conversation while /cd and /repo said "session
        # resumed". An id that has a row — another user's, ended, expired —
        # stays refused by the checks above.
        if session_id and not await self.storage.session_known(session_id):
            logger.info(
                "Resuming session started outside the bot",
                session_id=session_id,
                user_id=user_id,
            )
            return ClaudeSession(
                session_id=session_id,
                user_id=user_id,
                project_path=project_path,
                created_at=datetime.now(UTC),
                last_used=datetime.now(UTC),
            )

        # Create session with empty ID — Claude will provide the real one
        new_session = ClaudeSession(
            session_id="",
            user_id=user_id,
            project_path=project_path,
            created_at=datetime.now(UTC),
            last_used=datetime.now(UTC),
            is_new_session=True,
        )

        # Don't save to storage yet — deferred until after Claude responds
        # with a real session_id (via update_session)

        logger.info(
            "Created new session (pending Claude session ID)",
            user_id=user_id,
            project_path=str(project_path),
        )

        return new_session

    def _can_resume(self, session: ClaudeSession, project_path: Path) -> bool:
        if session.is_expired(self.config.session_timeout_hours):
            return False
        stored_key = canonical_path_key(session.project_path.resolve())
        return stored_key == canonical_path_key(project_path.resolve())

    async def update_session(
        self, session: ClaudeSession, response: ClaudeResponse
    ) -> None:
        """Update session with response data and persist."""
        if session.is_new_session:
            # Assign the real session ID from Claude
            if response.session_id:
                session.session_id = response.session_id
            else:
                logger.warning(
                    "Claude returned no session_id for new session; "
                    "session will not be resumable",
                    user_id=session.user_id,
                    project_path=str(session.project_path),
                )
            session.is_new_session = False

            logger.info(
                "New session assigned Claude session ID",
                session_id=session.session_id,
            )

        session.update_usage(response)

        if session.ephemeral:
            # One-shot bus run: nothing to persist, nothing to cache. Keeping it
            # would put an automation session into the owner's /sessions list and
            # into the quota that evicts their real work.
            logger.debug("Ephemeral session not persisted")
            return

        # Persist to storage and track as active
        if session.session_id:
            async with self._save_lock:
                was_active = session.session_id in self.active_sessions
                await self.storage.save_session(session)
                self.active_sessions[session.session_id] = session
                if not was_active:
                    sessions = await self._get_user_sessions(session.user_id)
                    excess = len(sessions) - self.config.max_sessions_per_user
                    if excess > 0:
                        others = (
                            item
                            for item in sessions
                            if item.session_id != session.session_id
                        )
                        for oldest in sorted(others, key=lambda item: item.last_used)[
                            :excess
                        ]:
                            await self.remove_session(oldest.session_id)

        logger.debug(
            "Session updated",
            session_id=session.session_id,
            total_cost=session.total_cost,
            message_count=session.message_count,
        )

    async def migrate_session_id(
        self, session: ClaudeSession, new_session_id: str
    ) -> None:
        """Re-key a session to *new_session_id* after Claude forked the id.

        On resume Claude may return a different session_id than the one we
        sent (a fork). Without re-keying, the stored session keeps the old id
        and the fresh conversation can no longer be resumed. This moves the
        session under the new id in both the in-memory cache and storage.
        """
        old_session_id = session.session_id
        if not new_session_id or new_session_id == old_session_id:
            return

        if session.ephemeral:
            # Re-key in place only: an ephemeral session has no storage row and
            # no cache entry to move.
            session.session_id = new_session_id
            return

        if old_session_id in self.active_sessions:
            del self.active_sessions[old_session_id]

        session.session_id = new_session_id
        self.active_sessions[new_session_id] = session
        await self.storage.save_session(session)
        if old_session_id:
            await self.storage.delete_session(old_session_id)

        logger.info(
            "Migrated session to forked Claude session id",
            old_session_id=old_session_id,
            new_session_id=new_session_id,
        )

    async def remove_session(self, session_id: str) -> None:
        """Remove session."""
        if session_id in self.active_sessions:
            del self.active_sessions[session_id]

        await self.storage.delete_session(session_id)
        logger.info("Session removed", session_id=session_id)

    async def cleanup_expired_sessions(self) -> int:
        """Remove expired sessions."""
        logger.info("Starting session cleanup")

        all_sessions = await self.storage.get_all_sessions()
        expired_count = 0

        for session in all_sessions:
            if session.is_expired(self.config.session_timeout_hours):
                await self.remove_session(session.session_id)
                expired_count += 1

        # ``active_sessions`` is a cache, not a mirror of storage: an entry whose
        # row was deleted elsewhere (quota eviction, /new, a forked id) is not
        # reached by the loop above and would sit in the dict until the process
        # restarts. Sweep expired entries directly so it cannot grow unbounded on
        # a long-lived instance.
        stale_ids = [
            session_id
            for session_id, session in self.active_sessions.items()
            if session.is_expired(self.config.session_timeout_hours)
        ]
        for session_id in stale_ids:
            del self.active_sessions[session_id]

        logger.info(
            "Session cleanup completed",
            expired_sessions=expired_count,
            evicted_from_cache=len(stale_ids),
        )
        return expired_count

    async def _get_user_sessions(self, user_id: int) -> List[ClaudeSession]:
        """Get all sessions for a user."""
        return await self.storage.get_user_sessions(user_id)

    async def get_session_info(self, session_id: str, user_id: int) -> Optional[Dict]:
        """Get session info dict for a session owned by user_id."""
        session = self.active_sessions.get(session_id)

        if session and session.user_id != user_id:
            logger.warning(
                "Session ownership mismatch in get_session_info",
                session_id=session_id,
                session_owner=session.user_id,
                requesting_user=user_id,
            )
            session = None

        if not session:
            session = await self.storage.load_session(session_id, user_id)

        if session:
            return {
                "session_id": session.session_id,
                "project": str(session.project_path),
                "created": session.created_at.isoformat(),
                "last_used": session.last_used.isoformat(),
                "cost": session.total_cost,
                "turns": session.total_turns,
                "messages": session.message_count,
                "tools_used": session.tools_used,
                "expired": session.is_expired(self.config.session_timeout_hours),
            }

        return None

    async def get_user_session_summary(self, user_id: int) -> Dict:
        """Get summary of user's sessions."""
        sessions = await self._get_user_sessions(user_id)

        total_cost = sum(s.total_cost for s in sessions)
        total_messages = sum(s.message_count for s in sessions)
        active_sessions = [
            s for s in sessions if not s.is_expired(self.config.session_timeout_hours)
        ]

        return {
            "user_id": user_id,
            "total_sessions": len(sessions),
            "active_sessions": len(active_sessions),
            "total_cost": total_cost,
            "total_messages": total_messages,
            "projects": list(set(str(s.project_path) for s in sessions)),
        }

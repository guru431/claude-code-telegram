"""Shared session bookkeeping for the classic handlers.

Ending a session has two halves: clearing the Telegram-side context and
deactivating the persisted session row. Handlers used to do only the first, so
``/end`` told the user the session was terminated while it stayed active in
SQLite — still listed by ``/sessions``, still counted against
``max_sessions_per_user`` and still resumable by its stored id.

After a run, every classic entry point records the run's session the same way
(:func:`remember_run_session`).
"""

from hashlib import sha256
from typing import Any, Optional

import structlog
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from ...agents.storage import CODEX_PREFIX
from ...exceptions import ClaudeTimeoutError

logger = structlog.get_logger()


def short_session_id(session_id: str) -> str:
    return session_id.removeprefix(CODEX_PREFIX)[:8]


def session_button_key(session_id: str) -> str:
    return sha256(session_id.encode("utf-8")).hexdigest()[:20]


def export_keyboard(session_id: str) -> InlineKeyboardMarkup:
    key = session_button_key(session_id)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📝 Markdown", callback_data=f"export:markdown:{key}"
                ),
                InlineKeyboardButton("🌐 HTML", callback_data=f"export:html:{key}"),
            ],
            [
                InlineKeyboardButton("📋 JSON", callback_data=f"export:json:{key}"),
                InlineKeyboardButton("Cancel", callback_data="export:cancel"),
            ],
        ]
    )


def remember_run_session(context: Any, response: Any, force_new: bool) -> None:
    """Store a run's session ID and retire the one-shot ``/new`` flag.

    Callers read ``force_new_session`` before the run and pass it to
    ``run_command``; only the text handler used to, so a file, photo, voice
    note or button right after ``/new`` auto-resumed the session the user had
    just reset. The flag is cleared only on a run the SDK did not flag as an
    error, so the retry after a failed first message still starts fresh.
    """
    if force_new and response.is_error and response.error_type != "timeout":
        context.user_data.pop("claude_session_id", None)
        return
    if force_new and response.session_id:
        context.user_data["force_new_session"] = False
    context.user_data["claude_session_id"] = response.session_id


def remember_run_timeout(context: Any, error: Exception) -> None:
    if isinstance(error, ClaudeTimeoutError) and error.session_id:
        context.user_data.update(
            claude_session_id=error.session_id, force_new_session=False
        )


async def terminate_user_session(context: Any, user_id: int) -> Optional[str]:
    """End the user's current session and clear its Telegram context.

    Returns the id of the terminated session, or ``None`` when there was none.
    The context is cleared even if the storage deactivation fails, so the user
    never keeps talking to a session the bot told them was over.
    """
    raw_session_id = context.user_data.get("claude_session_id")
    session_id: Optional[str] = str(raw_session_id) if raw_session_id else None

    context.user_data["claude_session_id"] = None
    context.user_data["session_started"] = False
    context.user_data["last_message"] = None
    context.user_data["force_new_session"] = True

    if not session_id:
        return None

    claude_integration = context.bot_data.get("claude_integration")
    session_manager = getattr(claude_integration, "session_manager", None)
    if session_manager is None:
        return session_id

    try:
        await session_manager.remove_session(session_id)
    except Exception as e:
        logger.warning(
            "Failed to deactivate session in storage",
            user_id=user_id,
            session_id=session_id,
            error=str(e),
        )

    return session_id

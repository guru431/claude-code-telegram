"""Message orchestrator — single entry point for all Telegram updates.

Routes messages based on agentic vs classic mode. In agentic mode, provides
a minimal conversational interface (no inline keyboards); see
``_register_agentic_handlers`` for the command set. In classic mode, delegates
to existing full-featured handlers.
"""

import asyncio
import contextlib
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Callable,
    Dict,
    List,
    Optional,
    Tuple,
)
from uuid import uuid4

import structlog
from structlog.contextvars import bind_contextvars, unbind_contextvars
from telegram import (
    BotCommand,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ..agents.requests import decision_handler, preference_directory
from ..agents.router import AgentRouter
from ..agents.storage import CODEX_PREFIX, session_provider
from ..claude.exceptions import ClaudeProcessError, ClaudeTimeoutError
from ..claude.sdk_integration import StreamUpdate
from ..config.settings import Settings
from ..projects import PrivateTopicsUnavailableError
from ..security.secret_patterns import redact_secrets
from .features.file_handler import FileTooLargeError
from .features.image_handler import photo_group_messages, photo_prompt
from .features.voice_handler import reviewed_voice_prompt
from .handlers.command import command_tail
from .middleware.rate_limit import estimate_message_cost
from .utils.answer_file import add_answer_file, send_answer_file
from .utils.claude_run import persist_interaction
from .utils.draft_streamer import DraftStreamer, generate_draft_id
from .utils.html_format import escape_html, html_to_plain_text
from .utils.image_extractor import (
    MAX_IMAGES_PER_RESPONSE,
    ImageAttachment,
    send_response_images,
    validate_image_path,
)
from .utils.navigation import directory_button, find_directory_name, listing_pages
from .utils.session_control import remember_run_session, remember_run_timeout
from .utils.upload_limits import exceeds_upload_limit

if TYPE_CHECKING:
    from .utils.formatting import FormattedMessage

logger = structlog.get_logger()

# Tool name -> friendly emoji mapping for verbose output
_TOOL_ICONS: Dict[str, str] = {
    "Read": "\U0001f4d6",
    "Write": "\u270f\ufe0f",
    "Edit": "\u270f\ufe0f",
    "MultiEdit": "\u270f\ufe0f",
    "Bash": "\U0001f4bb",
    "Glob": "\U0001f50d",
    "Grep": "\U0001f50d",
    "LS": "\U0001f4c2",
    "Task": "\U0001f9e0",
    "TaskOutput": "\U0001f9e0",
    "WebFetch": "\U0001f310",
    "WebSearch": "\U0001f310",
    "NotebookRead": "\U0001f4d3",
    "NotebookEdit": "\U0001f4d3",
    "TodoRead": "\u2611\ufe0f",
    "TodoWrite": "\u2611\ufe0f",
    "Skill": "\U0001f9e9",
    "AskUserQuestion": "\u2753",
    "EnterPlanMode": "\U0001f4cb",
    "ExitPlanMode": "\U0001f4cb",
}


def _tool_icon(name: str) -> str:
    """Return emoji for a tool, with a default wrench."""
    return _TOOL_ICONS.get(name, "\U0001f527")


# Leading newline + spaces that indent a session preview under its list row.
_PREVIEW_INDENT = "\n   "


def _truncate(text: str, limit: int) -> str:
    """Shorten *text* to *limit* characters, marking the cut with an ellipsis."""
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


@dataclass
class _SessionEntry:
    """One row of the /sessions list, normalised across its two sources."""

    session_id: str
    cwd: str
    when: datetime
    preview: str = ""
    last_preview: str = ""
    is_local: bool = False
    available: bool = True


@dataclass
class _PhotoGroup:
    messages: dict[int, Message]
    deadline: float
    latest: float


@dataclass
class ActiveRequest:
    """Tracks an in-flight Claude request so it can be interrupted."""

    user_id: int
    interrupt_event: asyncio.Event = field(default_factory=asyncio.Event)
    interrupted: bool = False
    progress_msg: Any = None  # telegram Message object


@dataclass
class AgentDecision:
    user_id: int
    chat_id: int
    future: asyncio.Future
    choices: List[str]
    message: Any = None


class MessageOrchestrator:
    """Routes messages based on mode. Single entry point for all Telegram updates."""

    def __init__(self, settings: Settings, deps: Dict[str, Any]):
        self.settings = settings
        self.deps = deps
        self._known_commands: frozenset[str] = frozenset()
        self._photo_groups: dict[tuple[int, int, int | None, str], _PhotoGroup] = {}
        self._recent_photo_groups: dict[tuple[int, int, int | None, str], float] = {}
        self._active_requests: Dict[int, ActiveRequest] = {}
        # Per-user lock serializing in-flight requests so a second concurrent
        # request can't clobber the first's ActiveRequest (orphaning its
        # heartbeat/progress message and stealing its Stop button).
        self._request_locks: Dict[int, asyncio.Lock] = {}
        # How many of a user's requests are parked on that lock right now. Used
        # only to tell the waiting user their position — a second message used to
        # show the same silent "Working..." as the running one, so there was no
        # way to tell a queued request from a hung bot.
        self._queued_requests: Dict[int, int] = {}
        self._agent_decisions: Dict[str, AgentDecision] = {}

    _MAX_REQUEST_LOCKS = 10_000

    def _get_request_lock(self, user_id: int) -> asyncio.Lock:
        """Return (creating if needed) the per-user request serialization lock."""
        lock = self._request_locks.get(user_id)
        if lock is None:
            if len(self._request_locks) >= self._MAX_REQUEST_LOCKS:
                # Evict provably-unheld locks before growing the map, so an
                # unbounded user population (ALLOW_ALL_USERS) can't leak locks.
                # Only removes locks whose ``locked()`` is False, so an in-flight
                # request never loses the lock serializing it.
                for uid in [
                    uid
                    for uid, existing in self._request_locks.items()
                    if not existing.locked()
                ]:
                    self._request_locks.pop(uid, None)
            lock = asyncio.Lock()
            self._request_locks[user_id] = lock
        return lock

    async def _acquire_request_lock(self, user_id: int) -> asyncio.Lock:
        """Acquire and return the *canonical* per-user request lock.

        ``_get_request_lock`` is synchronous, so lookup+insert cannot interleave.
        But acquiring is not: between getting the reference and awaiting it, an
        eviction sweep (triggered by another user hitting ``_MAX_REQUEST_LOCKS``)
        can drop this still-unlocked lock from the map, after which a second
        request for the same user would create a *different* lock and run
        concurrently — exactly what the lock exists to prevent. Re-check that
        the acquired lock is still the mapped one and retry if it is not.
        """
        while True:
            lock = self._get_request_lock(user_id)
            await lock.acquire()
            if self._request_locks.get(user_id) is lock:
                return lock
            lock.release()

    def _inject_deps(self, handler: Callable) -> Callable:  # type: ignore[type-arg]
        """Wrap handler to inject dependencies into context.bot_data."""

        async def wrapped(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if context.user_data is None:
                return
            for key, value in self.deps.items():
                context.bot_data[key] = value
            context.bot_data["settings"] = self.settings
            message = update.message
            if (
                handler.__name__ in {"agentic_photo", "handle_photo"}
                and message
                and message.from_user
                and isinstance(message.media_group_id, str)
                and not photo_group_messages.get()
            ):
                self._collect_photo_group(wrapped, update, context)
                return
            if await self._consume_agent_reply(update):
                return
            context.user_data.pop("_thread_context", None)

            is_sync_bypass = handler.__name__ == "sync_threads"
            is_start_bypass = handler.__name__ in {"start_command", "agentic_start"}
            message_thread_id = self._extract_message_thread_id(update)
            should_enforce = self.settings.enable_project_threads

            if should_enforce:
                if self.settings.project_threads_mode == "private":
                    should_enforce = not is_sync_bypass and not (
                        is_start_bypass and message_thread_id is None
                    )
                else:
                    should_enforce = not is_sync_bypass

            if should_enforce:
                allowed = await self._apply_thread_routing_context(update, context)
                if not allowed:
                    return

            token = decision_handler.set(
                lambda kind, params: self._agent_request(update, context, kind, params)
            )
            thread_context = context.user_data.get("_thread_context")
            preference_token = preference_directory.set(
                Path(thread_context["project_root"]) if thread_context else None
            )
            try:
                await handler(update, context)
            finally:
                decision_handler.reset(token)
                preference_directory.reset(preference_token)
                if should_enforce:
                    self._persist_thread_state(context)

        return wrapped

    def _collect_photo_group(
        self, handler: Callable, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.message
        if message is None or message.from_user is None or not message.media_group_id:
            return
        key = (
            message.from_user.id,
            message.chat_id,
            message.message_thread_id,
            message.media_group_id,
        )
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self._recent_photo_groups.get(key, 0) > now:
            return
        group = self._photo_groups.get(key)
        if group is not None:
            if len(group.messages) < 10:
                group.messages[message.message_id] = message
                group.latest = now
            return

        group = _PhotoGroup({message.message_id: message}, now + 3.0, now)
        self._photo_groups[key] = group

        async def run_album() -> None:
            try:
                while delay := max(
                    0.0, min(group.deadline, group.latest + 0.65) - loop.time()
                ):
                    await asyncio.sleep(delay)
                self._recent_photo_groups[key] = loop.time() + 15.0
                if len(self._recent_photo_groups) > 512:
                    self._recent_photo_groups.pop(next(iter(self._recent_photo_groups)))
                messages = tuple(
                    group.messages[number] for number in sorted(group.messages)
                )
                token = photo_group_messages.set(messages)
                try:
                    processor = context.bot_data.get("update_processor")
                    if processor is not None:
                        await processor.process_update(update, handler(update, context))
                    else:
                        await handler(update, context)
                finally:
                    photo_group_messages.reset(token)
            finally:
                self._photo_groups.pop(key, None)

        context.application.create_task(run_album(), update=update)

    async def _apply_thread_routing_context(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> bool:
        """Enforce strict project-thread routing and load thread-local state."""
        manager = context.bot_data.get("project_threads_manager")
        if manager is None:
            await self._reject_for_thread_mode(
                update,
                "❌ <b>Project Thread Mode Misconfigured</b>\n\n"
                "Thread manager is not initialized.",
            )
            return False

        chat = update.effective_chat
        message = update.effective_message
        if not chat or not message:
            return False

        if self.settings.project_threads_mode == "group":
            if chat.id != self.settings.project_threads_chat_id:
                await self._reject_for_thread_mode(
                    update,
                    manager.guidance_message(mode=self.settings.project_threads_mode),
                )
                return False
        else:
            if getattr(chat, "type", "") != "private":
                await self._reject_for_thread_mode(
                    update,
                    manager.guidance_message(mode=self.settings.project_threads_mode),
                )
                return False

        message_thread_id = self._extract_message_thread_id(update)
        if not message_thread_id:
            await self._reject_for_thread_mode(
                update,
                manager.guidance_message(mode=self.settings.project_threads_mode),
            )
            return False

        project = await manager.resolve_project(chat.id, message_thread_id)
        if not project:
            await self._reject_for_thread_mode(
                update,
                manager.guidance_message(mode=self.settings.project_threads_mode),
            )
            return False

        state_key = f"{chat.id}:{message_thread_id}"
        thread_states = context.user_data.setdefault("thread_state", {})
        state = thread_states.get(state_key, {})

        project_root = project.absolute_path.resolve()
        current_dir_raw = state.get("current_directory")
        current_dir = (
            Path(current_dir_raw).resolve() if current_dir_raw else project_root
        )
        if not self._is_within(current_dir, project_root) or not current_dir.is_dir():
            current_dir = project_root

        context.user_data["current_directory"] = current_dir
        context.user_data["claude_session_id"] = state.get("claude_session_id")
        # Scope the one-shot /new flag per thread so a /new in one topic does
        # not force a new session (orphaning the resumable one) in another.
        context.user_data["force_new_session"] = bool(
            state.get("force_new_session", False)
        )
        context.user_data["_thread_context"] = {
            "chat_id": chat.id,
            "message_thread_id": message_thread_id,
            "state_key": state_key,
            "project_slug": project.slug,
            "project_root": str(project_root),
            "project_name": project.name,
        }
        return True

    def _persist_thread_state(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Persist compatibility keys back into per-thread state."""
        thread_context = context.user_data.get("_thread_context")
        if not thread_context:
            return

        project_root = Path(thread_context["project_root"])
        current_dir = context.user_data.get("current_directory", project_root)
        if not isinstance(current_dir, Path):
            current_dir = Path(str(current_dir))
        current_dir = current_dir.resolve()
        if not self._is_within(current_dir, project_root) or not current_dir.is_dir():
            current_dir = project_root

        thread_states = context.user_data.setdefault("thread_state", {})
        thread_states[thread_context["state_key"]] = {
            "current_directory": str(current_dir),
            "claude_session_id": context.user_data.get("claude_session_id"),
            "project_slug": thread_context["project_slug"],
            "force_new_session": bool(
                context.user_data.get("force_new_session", False)
            ),
        }

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        """Return True if path is within root."""
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    @staticmethod
    def _extract_message_thread_id(update: Update) -> Optional[int]:
        """Extract topic/thread id from update message for forum/direct topics."""
        message = update.effective_message
        if not message:
            return None
        message_thread_id = getattr(message, "message_thread_id", None)
        if isinstance(message_thread_id, int) and message_thread_id > 0:
            return message_thread_id
        dm_topic = getattr(message, "direct_messages_topic", None)
        topic_id = getattr(dm_topic, "topic_id", None) if dm_topic else None
        if isinstance(topic_id, int) and topic_id > 0:
            return topic_id
        # Telegram omits message_thread_id for the General topic in forum
        # supergroups; its canonical thread ID is 1.
        chat = update.effective_chat
        if chat and getattr(chat, "is_forum", False):
            return 1
        return None

    async def _reject_for_thread_mode(self, update: Update, message: str) -> None:
        """Send a guidance response when strict thread routing rejects an update."""
        query = update.callback_query
        if query:
            try:
                await query.answer()
            except Exception:
                pass
            if query.message:
                await query.message.reply_text(message, parse_mode="HTML")
            return

        if update.effective_message:
            await update.effective_message.reply_text(message, parse_mode="HTML")

    def register_handlers(self, app: Application) -> None:
        """Register handlers based on mode."""
        app.add_handler(
            CallbackQueryHandler(
                self._agent_decision_callback, pattern=r"^agent_decision:"
            )
        )
        app.add_handler(
            CallbackQueryHandler(send_answer_file, pattern=r"^answer_file:")
        )
        if self.settings.agentic_mode:
            self._register_agentic_handlers(app)
        else:
            self._register_classic_handlers(app)

    def _register_agentic_handlers(self, app: Application) -> None:
        """Register agentic handlers: commands + text/file/photo."""
        from .handlers import command

        # Commands
        handlers = [
            ("start", self.agentic_start),
            ("new", self.agentic_new),
            ("agent", self.agent_command),
            ("status", self.agentic_status),
            ("cost", self.agentic_cost),
            ("verbose", self.agentic_verbose),
            ("repo", self.agentic_repo),
            ("sessions", self.agentic_sessions),
            ("schedule", self.cmd_schedule),
            ("events", self.cmd_events),
            ("restart", command.restart_command),
        ]
        if self.settings.enable_project_threads:
            handlers.append(("sync_threads", command.sync_threads))

        # Derive known commands dynamically — avoids drift when commands change
        self._known_commands = frozenset(cmd for cmd, _ in handlers)

        for cmd, handler in handlers:
            app.add_handler(
                CommandHandler(
                    cmd,
                    self._inject_deps(handler),
                    filters=filters.UpdateType.MESSAGE,
                )
            )

        # Text messages -> Claude. UpdateType.MESSAGE ignores edited_message
        # updates (which would crash handlers reading update.message.text).
        app.add_handler(
            MessageHandler(
                filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND,
                self._inject_deps(self.agentic_text),
            ),
            group=10,
        )

        # Unknown slash commands -> Claude (passthrough in agentic mode).
        # PTB takes the first match in group 0. Put the fallback after the
        # CommandHandlers so their routing checks run only once.
        app.add_handler(
            MessageHandler(
                filters.UpdateType.MESSAGE & filters.COMMAND,
                self._inject_deps(self._handle_unknown_command),
            ),
        )

        # File uploads -> Claude
        app.add_handler(
            MessageHandler(
                filters.UpdateType.MESSAGE & filters.Document.ALL,
                self._inject_deps(self.agentic_document),
            ),
            group=10,
        )

        # Photo uploads -> Claude
        app.add_handler(
            MessageHandler(
                filters.UpdateType.MESSAGE & filters.PHOTO,
                self._inject_deps(self.agentic_photo),
            ),
            group=10,
        )

        # Voice messages -> transcribe -> Claude
        app.add_handler(
            MessageHandler(
                filters.UpdateType.MESSAGE & filters.VOICE,
                self._inject_deps(self.agentic_voice),
            ),
            group=10,
        )

        # Stop button callback (priority — bypasses sequential lock)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._handle_stop_callback),
                pattern=r"^stop:",
            )
        )

        # Only cd: callbacks (for project selection), scoped by pattern
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._agentic_callback),
                pattern=r"^cdh?:",
            )
        )

        # resume: callbacks (for session switching from /sessions)
        app.add_handler(
            CallbackQueryHandler(
                self._inject_deps(self._agentic_resume_callback),
                pattern=r"^resume:",
            )
        )

        logger.info("Agentic handlers registered")

    def _register_classic_handlers(self, app: Application) -> None:
        """Register full classic handler set (moved from core.py)."""
        from .handlers import callback, command, message

        handlers = [
            ("start", command.start_command),
            ("help", command.help_command),
            ("new", command.new_session),
            ("agent", self.agent_command),
            ("continue", command.continue_session),
            ("end", command.end_session),
            ("ls", command.list_files),
            ("cd", command.change_directory),
            ("pwd", command.print_working_directory),
            ("projects", command.show_projects),
            ("status", command.session_status),
            ("export", command.export_session),
            ("actions", command.quick_actions),
            ("git", command.git_command),
            ("restart", command.restart_command),
        ]
        if self.settings.enable_project_threads:
            handlers.append(("sync_threads", command.sync_threads))

        for cmd, handler in handlers:
            app.add_handler(
                CommandHandler(
                    cmd,
                    self._inject_deps(handler),
                    filters=filters.UpdateType.MESSAGE,
                )
            )

        # UpdateType.MESSAGE ignores edited_message updates (which would crash
        # handlers reading update.message.text).
        app.add_handler(
            MessageHandler(
                filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND,
                self._inject_deps(message.handle_text_message),
            ),
            group=10,
        )
        app.add_handler(
            MessageHandler(
                filters.UpdateType.MESSAGE & filters.Document.ALL,
                self._inject_deps(message.handle_document),
            ),
            group=10,
        )
        app.add_handler(
            MessageHandler(
                filters.UpdateType.MESSAGE & filters.PHOTO,
                self._inject_deps(message.handle_photo),
            ),
            group=10,
        )
        app.add_handler(
            MessageHandler(
                filters.UpdateType.MESSAGE & filters.VOICE,
                self._inject_deps(message.handle_voice),
            ),
            group=10,
        )
        app.add_handler(
            CallbackQueryHandler(self._inject_deps(callback.handle_callback_query))
        )

        # Counted, not hardcoded: the literal drifted every time a command was
        # added and disagreed with both the handler list and the docs.
        logger.info(
            "Classic handlers registered",
            commands=len(handlers),
            names=[cmd for cmd, _ in handlers],
        )

    async def get_bot_commands(self) -> list:  # type: ignore[type-arg]
        """Return bot commands appropriate for current mode."""
        if self.settings.agentic_mode:
            commands = [
                BotCommand("start", "Start the bot"),
                BotCommand("new", "Start a fresh session"),
                BotCommand("agent", "Choose Claude or Codex for this project"),
                BotCommand("status", "Show session status"),
                BotCommand("cost", "Show today's spend and remaining budget"),
                BotCommand("verbose", "Set output verbosity (0/1/2)"),
                BotCommand("repo", "List repos / switch workspace"),
                BotCommand("sessions", "List sessions (local + bot)"),
                BotCommand("schedule", "Manage scheduled jobs (admin)"),
                BotCommand("events", "Show failed webhook events (admin)"),
                BotCommand("restart", "Restart the bot"),
            ]
            if self.settings.enable_project_threads:
                commands.append(BotCommand("sync_threads", "Sync project topics"))
            return commands
        else:
            commands = [
                BotCommand("start", "Start bot and show help"),
                BotCommand("help", "Show available commands"),
                BotCommand("new", "Clear context and start fresh session"),
                BotCommand("agent", "Choose Claude or Codex for this project"),
                BotCommand("continue", "Explicitly continue last session"),
                BotCommand("end", "End current session and clear context"),
                BotCommand("ls", "List files in current directory"),
                BotCommand("cd", "Change directory (resumes project session)"),
                BotCommand("pwd", "Show current directory"),
                BotCommand("projects", "Show all projects"),
                BotCommand("status", "Show session status"),
                BotCommand("export", "Export current session"),
                BotCommand("actions", "Show quick actions"),
                BotCommand("git", "Git repository commands"),
                BotCommand("restart", "Restart the bot"),
            ]
            if self.settings.enable_project_threads:
                commands.append(BotCommand("sync_threads", "Sync project topics"))
            return commands

    # --- Agentic handlers ---

    async def agent_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show or persist /agent claude|codex for the current project."""
        if (
            update.message is None
            or update.effective_user is None
            or context.user_data is None
        ):
            return
        router = context.bot_data.get("claude_integration")
        if not isinstance(router, AgentRouter):
            await update.message.reply_text("Agent selection is not available.")
            return
        directory = Path(
            context.user_data.get("current_directory", self.settings.approved_directory)
        )
        user_id = update.effective_user.id
        args = (update.message.text or "").split()[1:]
        if not args:
            provider = await router.get_provider(user_id, directory)
            await update.message.reply_text(
                f"Agent: <b>{escape_html(provider)}</b>\n"
                "Choose <code>/agent claude</code> or <code>/agent codex</code>.\n"
                "The choice is saved for this project; each agent keeps its own history.",
                parse_mode="HTML",
            )
            return
        try:
            if len(args) != 1:
                raise ValueError("Usage: /agent claude|codex")
            provider = args[0].lower()
            await router.set_provider(user_id, directory, provider)
            session = await router.find_resumable_session(user_id, directory)
        except (ValueError, ClaudeProcessError) as exc:
            await update.message.reply_text(escape_html(str(exc)), parse_mode="HTML")
            return
        context.user_data["claude_session_id"] = session.session_id if session else None
        context.user_data.pop("force_new_session", None)
        await update.message.reply_text(
            f"Agent: <b>{escape_html(provider)}</b>. "
            + ("Previous session restored." if session else "Ready for a new session."),
            parse_mode="HTML",
        )
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=user_id, command="agent", args=[provider], success=True
            )

    async def _agent_request(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        kind: str,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        if kind == "voice_review":
            transcription = params["transcription"]
            selection = await self._ask_agent_decision(
                update,
                context,
                f"Voice transcription\n\n{transcription}",
                ["Send", "Edit", "Cancel"],
            )
            if selection == "Edit":
                selection = await self._ask_agent_decision(
                    update, context, "Reply with the corrected transcription.", []
                )
                return {"text": selection}
            if selection == "Send":
                return {"text": transcription}
            return {"text": None if selection == "Cancel" else selection}
        if kind == "approval":
            selected = await self._ask_agent_decision(
                update,
                context,
                "Codex requests approval:\n\n" + params.get("preview", ""),
                ["Approve", "Decline"],
            )
            return {"decision": "accept" if selected == "Approve" else "decline"}
        answers: Dict[str, Any] = {}
        questions = params.get("questions")
        if not isinstance(questions, list):
            return {"answers": answers}
        questions = [
            question
            for question in questions
            if isinstance(question, dict)
            and isinstance(question.get("id"), str)
            and question["id"]
        ]
        for number, question in enumerate(questions, 1):
            raw_options = question.get("options")
            options = [
                option
                for option in (raw_options if isinstance(raw_options, list) else [])
                if isinstance(option, dict)
                and isinstance(option.get("label"), str)
                and option["label"].strip()
            ]
            choices = [option["label"] for option in options]
            question_text = question.get("question")
            if not isinstance(question_text, str) or not question_text.strip():
                question_text = "Codex needs your input"
            prompt = f"Question {number}/{len(questions)}\n{question_text}"
            for index, option in enumerate(options, 1):
                label = _truncate(option["label"], 90)
                description = option.get("description")
                prompt += f"\n{index}. {label}"
                if isinstance(description, str) and description:
                    prompt += f" — {_truncate(description, 160)}"
            answer = await self._ask_agent_decision(
                update,
                context,
                prompt,
                choices,
            )
            if answer is not None:
                answers[question["id"]] = {"answers": [answer]}
        return {"answers": answers}

    async def _ask_agent_decision(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
        choices: List[str],
    ) -> Optional[str]:
        if (
            update.effective_user is None
            or update.effective_chat is None
            or update.effective_message is None
        ):
            return None
        token = uuid4().hex[:16]
        future = asyncio.get_running_loop().create_future()
        pending = AgentDecision(
            update.effective_user.id, update.effective_chat.id, future, choices
        )
        self._agent_decisions[token] = pending
        keyboard = (
            InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            f"{i + 1}. {_truncate(redact_secrets(choice), 55)}",
                            callback_data=f"agent_decision:{token}:{i}",
                        )
                    ]
                    for i, choice in enumerate(choices)
                ]
            )
            if choices
            else ForceReply(selective=True)
        )
        processor = context.bot_data.get("update_processor")
        stop_task = None
        try:
            pending.message = await update.effective_message.reply_text(
                escape_html(redact_secrets(prompt)[:3000])
                + "\n\nReply to this message to enter your own answer.",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            reply_key = (pending.chat_id, pending.message.message_id)
            if processor is not None:
                processor.priority_replies[reply_key] = pending.user_id
            active = self._active_requests.get(pending.user_id)
            if active is not None:
                stop_task = asyncio.create_task(active.interrupt_event.wait())
            waits = [future] + ([stop_task] if stop_task else [])
            done, _ = await asyncio.wait(
                waits, timeout=300, return_when=asyncio.FIRST_COMPLETED
            )
            return future.result() if future in done else None
        finally:
            self._agent_decisions.pop(token, None)
            if not future.done():
                future.cancel()
            if stop_task:
                stop_task.cancel()
                await asyncio.gather(stop_task, return_exceptions=True)
            if pending.message:
                if processor is not None:
                    processor.priority_replies.pop(
                        (pending.chat_id, pending.message.message_id), None
                    )
                with contextlib.suppress(Exception):
                    await pending.message.edit_reply_markup(reply_markup=None)

    async def _consume_agent_reply(self, update: Update) -> bool:
        message = update.effective_message
        if (
            not message
            or not message.reply_to_message
            or not message.text
            or update.effective_user is None
            or update.effective_chat is None
        ):
            return False
        for pending in self._agent_decisions.values():
            if (
                pending.message is not None
                and pending.user_id == update.effective_user.id
                and pending.chat_id == update.effective_chat.id
                and pending.message.message_id == message.reply_to_message.message_id
                and not pending.future.done()
            ):
                pending.future.set_result(message.text)
                return True
        return False

    async def _agent_decision_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        query = update.callback_query
        if query is None:
            return
        parts = (query.data or "").split(":")
        pending = self._agent_decisions.get(parts[1]) if len(parts) == 3 else None
        if (
            pending is None
            or pending.future.done()
            or pending.user_id != query.from_user.id
            or query.message is None
            or pending.message is None
            or pending.chat_id != query.message.chat.id
            or pending.message.message_id != query.message.message_id
            or not parts[2].isascii()
            or not parts[2].isdigit()
            or int(parts[2]) >= len(pending.choices)
        ):
            await query.answer("This request is not available to you.", show_alert=True)
            return
        pending.future.set_result(pending.choices[int(parts[2])])
        await query.answer()

    async def agentic_start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Brief welcome, no buttons."""
        user = update.effective_user
        sync_line = ""
        if (
            self.settings.enable_project_threads
            and self.settings.project_threads_mode == "private"
        ):
            if (
                not update.effective_chat
                or getattr(update.effective_chat, "type", "") != "private"
            ):
                await update.message.reply_text(
                    "🚫 <b>Private Topics Mode</b>\n\n"
                    "Use this bot in a private chat and run <code>/start</code> there.",
                    parse_mode="HTML",
                )
                return
            manager = context.bot_data.get("project_threads_manager")
            if manager:
                try:
                    result = await manager.sync_topics(
                        context.bot,
                        chat_id=update.effective_chat.id,
                    )
                    sync_line = (
                        "\n\n🧵 Topics synced"
                        f" (created {result.created}, reused {result.reused})."
                    )
                except PrivateTopicsUnavailableError:
                    await update.message.reply_text(
                        manager.private_topics_unavailable_message(),
                        parse_mode="HTML",
                    )
                    return
                except Exception:
                    sync_line = "\n\n🧵 Topic sync failed. Run /sync_threads to retry."
        current_dir = context.user_data.get(
            "current_directory", self.settings.approved_directory
        )
        dir_display = f"<code>{escape_html(str(current_dir))}/</code>"

        safe_name = escape_html(user.first_name)
        await update.message.reply_text(
            f"Hi {safe_name}! I'm your AI coding assistant.\n"
            f"Just tell me what you need — I can read, write, and run code.\n\n"
            f"Working in: {dir_display}\n"
            f"Commands: /new (reset) · /status"
            f"{sync_line}",
            parse_mode="HTML",
        )

    async def agentic_new(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Reset session, one-line confirmation."""
        context.user_data["claude_session_id"] = None
        context.user_data["session_started"] = True
        context.user_data["force_new_session"] = True

        await update.message.reply_text("Session reset. What's next?")

    async def agentic_status(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Compact one-line status, no buttons."""
        if update.effective_user is None:
            return
        current_dir = context.user_data.get(
            "current_directory", self.settings.approved_directory
        )
        dir_display = str(current_dir)

        session_id = context.user_data.get("claude_session_id")
        session_status = "active" if session_id else "none"
        router = context.bot_data.get("claude_integration")
        if isinstance(router, AgentRouter):
            provider = await router.get_provider(
                update.effective_user.id, Path(current_dir)
            )
            session_status += f" · Agent: {provider}"

        # Cost info
        cost_str = ""
        rate_limiter = context.bot_data.get("rate_limiter")
        if rate_limiter:
            try:
                user_status = rate_limiter.get_user_status(update.effective_user.id)
                cost_usage = user_status.get("cost_usage", {})
                current_cost = cost_usage.get("current", 0.0)
                cost_str = f" · Cost: ${current_cost:.2f}"
            except Exception:
                pass

        await update.message.reply_text(
            f"📂 {dir_display} · Session: {session_status}{cost_str}"
        )

    @staticmethod
    def _sparkline(values: List[float]) -> str:
        """Render *values* as a one-line block-character bar chart."""
        if not values:
            return ""
        blocks = "▁▂▃▄▅▆▇█"
        peak = max(values)
        if peak <= 0:
            return blocks[0] * len(values)
        return "".join(
            blocks[min(len(blocks) - 1, int(v / peak * (len(blocks) - 1) + 0.5))]
            for v in values
        )

    async def agentic_cost(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show today's spend, what is left, and where it went.

        Everything shown here was already being collected (``cost_tracking`` per
        day, ``messages.cost`` per run) but had no way out: the only visible
        signal was ``· Cost: $X.XX`` in /status, so a user met their budget as a
        mid-task refusal.
        """
        user_id = update.effective_user.id
        lines: List[str] = []

        rate_limiter = context.bot_data.get("rate_limiter")
        usage: Optional[Dict[str, Any]] = None
        if rate_limiter:
            # Guarded like agentic_status: a limiter failure must not take the
            # spend history below down with it.
            try:
                usage = rate_limiter.get_user_status(user_id).get("cost_usage", {})
            except Exception as exc:
                logger.warning("Failed to read cost usage", error=str(exc))
        if usage is not None:
            current = usage.get("current", 0.0)
            reserved = usage.get("reserved", 0.0)
            limit = usage.get("limit", self.settings.claude_max_cost_per_user)
            remaining = usage.get("remaining", max(0.0, limit - current - reserved))
            pct = (current / limit * 100) if limit else 0.0
            lines.append(
                f"💰 <b>Today:</b> ${current:.2f} / ${limit:.2f} ({pct:.0f}%) · "
                f"left ${remaining:.2f}"
            )
            if reserved:
                lines.append(f"   (${reserved:.2f} held by a run in flight)")
        else:
            lines.append("💰 Cost tracking is not available.")

        storage = context.bot_data.get("storage")
        if storage:
            try:
                daily = await storage.costs.get_user_daily_costs(user_id, days=30)
                by_day = {row.date: row.daily_cost for row in daily}
                today = datetime.now(UTC).date()
                last7 = [
                    by_day.get((today - timedelta(days=offset)).isoformat(), 0.0)
                    for offset in range(6, -1, -1)
                ]
                last30 = [
                    by_day.get((today - timedelta(days=offset)).isoformat(), 0.0)
                    for offset in range(29, -1, -1)
                ]
                lines.append("")
                lines.append(
                    f"7d  <code>{self._sparkline(last7)}</code>  " f"${sum(last7):.2f}"
                )
                lines.append(
                    f"30d <code>{self._sparkline(last30)}</code>  "
                    f"${sum(last30):.2f}"
                )

                top = await storage.messages.get_top_costly_messages(user_id, limit=5)
                if top:
                    lines.append("")
                    lines.append("<b>Most expensive runs today</b>")
                    for row in top:
                        first_line = (row.prompt or "").strip().splitlines()
                        label = first_line[0][:60] if first_line else "(no prompt)"
                        lines.append(f"· ${row.cost:.2f} — {escape_html(label)}")
                router = context.bot_data.get("claude_integration")
                if isinstance(router, AgentRouter):
                    tokens = await router.state.daily_codex_tokens(user_id)
                    limit = self.settings.codex_max_tokens_per_user_per_day
                    reset = today + timedelta(days=1)
                    lines.append(
                        f"\nCodex today: {tokens:,} / {limit:,} tokens ({tokens / limit:.0%})."
                    )
                    lines.append(
                        f"Token quota resets {reset.isoformat()} at 00:00 UTC."
                    )
                    usage = await storage.messages.latest_codex_usage(user_id)
                    if usage:
                        lines.append(
                            f"Last Codex run: {usage.get('inputTokens', 0):,} input "
                            f"({usage.get('cachedInputTokens', 0):,} cached), "
                            f"{usage.get('outputTokens', 0):,} output."
                        )
                    if any(
                        rate is None
                        for rate in (
                            self.settings.codex_input_cost_per_million,
                            self.settings.codex_cached_input_cost_per_million,
                            self.settings.codex_output_cost_per_million,
                        )
                    ):
                        lines.append(
                            "Codex dollar cost is unavailable; the dollar totals "
                            "above exclude unpriced Codex usage."
                        )
            except Exception as exc:
                logger.warning("Failed to build cost report", error=str(exc))
                lines.append("")
                lines.append("History is unavailable right now.")

        await update.message.reply_text("\n".join(lines), parse_mode="HTML")

        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=user_id, command="cost", args=[], success=True
            )

    def _get_verbose_level(self, context: ContextTypes.DEFAULT_TYPE) -> int:
        """Return effective verbose level: per-user override or global default."""
        user_override = context.user_data.get("verbose_level")
        if user_override is not None:
            return int(user_override)
        return self.settings.verbose_level

    async def agentic_verbose(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Set output verbosity: /verbose [0|1|2]."""
        args = update.message.text.split()[1:] if update.message.text else []
        if not args:
            current = self._get_verbose_level(context)
            labels = {0: "quiet", 1: "normal", 2: "detailed"}
            await update.message.reply_text(
                f"Verbosity: <b>{current}</b> ({labels.get(current, '?')})\n\n"
                "Usage: <code>/verbose 0|1|2</code>\n"
                "  0 = quiet (final response only)\n"
                "  1 = normal (tools + reasoning)\n"
                "  2 = detailed (tools with inputs + reasoning)",
                parse_mode="HTML",
            )
            return

        try:
            level = int(args[0])
            if level not in (0, 1, 2):
                raise ValueError
        except ValueError:
            await update.message.reply_text(
                "Please use: /verbose 0, /verbose 1, or /verbose 2"
            )
            return

        context.user_data["verbose_level"] = level
        labels = {0: "quiet", 1: "normal", 2: "detailed"}
        await update.message.reply_text(
            f"Verbosity set to <b>{level}</b> ({labels[level]})",
            parse_mode="HTML",
        )

    def _format_verbose_progress(
        self,
        activity_log: List[Dict[str, Any]],
        verbose_level: int,
        start_time: float,
    ) -> str:
        """Build the progress message text based on activity so far."""
        if not activity_log:
            return "Working..."

        elapsed = time.monotonic() - start_time
        lines: List[str] = [f"Working... ({elapsed:.0f}s)\n"]

        for entry in activity_log[-15:]:  # Show last 15 entries max
            kind = entry.get("kind", "tool")
            if kind == "text":
                # Claude's intermediate reasoning/commentary
                snippet = entry.get("detail", "")
                if verbose_level >= 2:
                    lines.append(f"\U0001f4ac {snippet}")
                else:
                    # Level 1: one short line
                    lines.append(f"\U0001f4ac {snippet[:80]}")
            else:
                # Tool call
                icon = _tool_icon(entry["name"])
                if verbose_level >= 2 and entry.get("detail"):
                    lines.append(f"{icon} {entry['name']}: {entry['detail']}")
                else:
                    lines.append(f"{icon} {entry['name']}")

        if len(activity_log) > 15:
            lines.insert(1, f"... ({len(activity_log) - 15} earlier entries)\n")

        return "\n".join(lines)

    @staticmethod
    def _summarize_tool_input(tool_name: str, tool_input: Dict[str, Any]) -> str:
        """Return a short summary of tool input for verbose level 2."""
        if not tool_input:
            return ""
        if tool_name in ("Read", "Write", "Edit", "MultiEdit"):
            path = tool_input.get("file_path") or tool_input.get("path", "")
            if path:
                # Show just the filename, not the full path (either separator:
                # the bot runs on Windows)
                return redact_secrets(re.split(r"[\\/]", path)[-1])
        if tool_name in ("Glob", "Grep"):
            pattern = tool_input.get("pattern", "")
            if pattern:
                return redact_secrets(pattern)[:60]
        if tool_name == "Bash":
            cmd = tool_input.get("command", "")
            if cmd:
                return redact_secrets(cmd)[:80]
        if tool_name in ("WebFetch", "WebSearch"):
            url = tool_input.get("url", "")
            if url:
                # URL query params often carry tokens that don't match the
                # generic secret patterns — mask every query-string value.
                url = re.sub(r"([?&][^=&\s]+=)[^&\s]+", r"\1***", url)
                return redact_secrets(url)[:60]
            return redact_secrets(tool_input.get("query", ""))[:60]
        if tool_name == "Task":
            desc = tool_input.get("description", "")
            if desc:
                return redact_secrets(desc)[:60]
        # Generic: show first key's value
        for v in tool_input.values():
            if isinstance(v, str) and v:
                return redact_secrets(v)[:60]
        return ""

    @staticmethod
    def _start_typing_heartbeat(
        chat: Any,
        interval: float = 4.0,
    ) -> "asyncio.Task[None]":
        """Start a background typing indicator task.

        Sends typing every *interval* seconds, independently of
        stream events. Cancel the returned task in a ``finally``
        block.

        Telegram shows "typing" for about 5 s, so 4 s keeps it continuous.
        Every 2 s it needed 30 calls a minute, more than PTB's 20-per-minute
        budget for a group, and the replies queued behind it.
        """

        async def _heartbeat() -> None:
            try:
                while True:
                    await asyncio.sleep(interval)
                    try:
                        await chat.send_action("typing")
                    except Exception:
                        pass
            except asyncio.CancelledError:
                pass

        return asyncio.create_task(_heartbeat())

    @staticmethod
    def _build_stop_kb(user_id: int) -> InlineKeyboardMarkup:
        """Build the inline 'Stop' keyboard that interrupts a running request."""
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("Stop", callback_data=f"stop:{user_id}")]]
        )

    @staticmethod
    def _build_queued_kb(user_id: int) -> InlineKeyboardMarkup:
        """Keyboard for a request waiting on the per-user lock.

        The only button that can do anything for a queued request is one that
        ends the run ahead of it, which is the same ``stop:`` action — labelled
        for what it means from here.
        """
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Stop current run", callback_data=f"stop:{user_id}"
                    )
                ]
            ]
        )

    async def _wait_for_turn(
        self, user_id: int, progress_msg: Any, stop_kb: InlineKeyboardMarkup
    ) -> asyncio.Lock:
        """Acquire the per-user lock, telling the user if they have to wait.

        Returns the acquired lock. While waiting, *progress_msg* shows the queue
        position and a button that stops the run being waited on; once the turn
        comes it goes back to the normal working message.
        """
        if not self._get_request_lock(user_id).locked():
            return await self._acquire_request_lock(user_id)

        ahead = self._queued_requests.get(user_id, 0) + 1
        self._queued_requests[user_id] = ahead
        try:
            await progress_msg.edit_text(
                f"⏳ In queue ({ahead} ahead of you)…",
                reply_markup=self._build_queued_kb(user_id),
            )
        except Exception:
            pass
        try:
            lock = await self._acquire_request_lock(user_id)
        finally:
            remaining = self._queued_requests.get(user_id, 1) - 1
            if remaining > 0:
                self._queued_requests[user_id] = remaining
            else:
                self._queued_requests.pop(user_id, None)
        try:
            await progress_msg.edit_text("Working...", reply_markup=stop_kb)
        except Exception:
            pass
        return lock

    @staticmethod
    def _error_with_ref(message: str, request_id: str) -> str:
        """Append a short correlation id to a user-facing error for log grep."""
        return f"{message}\n\n<code>ref: {request_id[:8]}</code>"

    @contextlib.asynccontextmanager
    async def _claude_run(
        self,
        *,
        user_id: int,
        chat: Any,
        progress_msg: Any,
        stop_kb: Optional[InlineKeyboardMarkup] = None,
    ) -> AsyncIterator[asyncio.Event]:
        """Own the lifecycle of one in-flight Claude run.

        Sets up on entry: the interrupt event (fed to ``run_command`` and the
        stream callback so the Stop button can cancel the run), the per-user
        serialization lock (so a second concurrent request can't clobber this
        one's ActiveRequest), the ActiveRequest registration (so the Stop
        callback can find and interrupt it) and the typing heartbeat. Tears all
        of it down on exit — heartbeat cancelled, ActiveRequest dropped, lock
        released — whether the body returns, raises or is cancelled. Yields the
        interrupt event.

        The Stop keyboard itself is built by the caller via ``_build_stop_kb``
        and shown on *progress_msg* before entry (created fresh with the button
        for the text path, edited onto an existing message for the media path),
        because those two paths differ in how the progress message is made.
        """
        interrupt_event = asyncio.Event()
        request_lock = await self._wait_for_turn(
            user_id, progress_msg, stop_kb or self._build_stop_kb(user_id)
        )
        self._active_requests[user_id] = ActiveRequest(
            user_id=user_id,
            interrupt_event=interrupt_event,
            progress_msg=progress_msg,
        )
        heartbeat = self._start_typing_heartbeat(chat)
        try:
            yield interrupt_event
        finally:
            heartbeat.cancel()
            self._active_requests.pop(user_id, None)
            request_lock.release()

    def _make_stream_callback(
        self,
        verbose_level: int,
        progress_msg: Any,
        tool_log: List[Dict[str, Any]],
        start_time: float,
        mcp_images: Optional[List[ImageAttachment]] = None,
        approved_directory: Optional[Path] = None,
        draft_streamer: Optional[DraftStreamer] = None,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
        interrupt_event: Optional[asyncio.Event] = None,
    ) -> Optional[Callable[[StreamUpdate], Any]]:
        """Create a stream callback for verbose progress updates.

        When *mcp_images* is provided, the callback also intercepts
        ``send_image_to_user`` tool calls and collects validated
        :class:`ImageAttachment` objects for later Telegram delivery.

        When *draft_streamer* is provided, tool activity and assistant
        text are streamed to the user in real time via
        ``sendMessageDraft``.

        Returns None when verbose_level is 0 **and** no MCP image
        collection or draft streaming is requested.
        Typing indicators are handled by a separate heartbeat task.
        """
        need_mcp_intercept = mcp_images is not None and approved_directory is not None

        if verbose_level == 0 and not need_mcp_intercept and draft_streamer is None:
            return None

        last_edit_time = [0.0]  # mutable container for closure
        # The progress edit runs as a task, at most one at a time, and is never
        # awaited here: this callback is awaited by the loop draining Claude's
        # output, and in a group topic each edit waits for PTB's per-group
        # limiter (20 calls/min). Awaiting it made every token delta cost
        # seconds, so a long answer outlasted the run timeout.
        edit_task: List[Optional["asyncio.Task[None]"]] = [None]

        async def _edit_progress(text: str) -> None:
            try:
                await progress_msg.edit_text(text, reply_markup=reply_markup)
            except Exception:
                pass

        async def _on_stream(update_obj: StreamUpdate) -> None:
            # Stop all streaming activity after interrupt
            if interrupt_event is not None and interrupt_event.is_set():
                return

            # Intercept send_image_to_user MCP tool calls.
            # The SDK namespaces MCP tools as "mcp__<server>__<tool>",
            # so match both the bare name and the namespaced variant.
            if update_obj.tool_calls and need_mcp_intercept:
                for tc in update_obj.tool_calls:
                    tc_name = tc.get("name", "")
                    if tc_name == "send_image_to_user" or tc_name.endswith(
                        "__send_image_to_user"
                    ):
                        tc_input = tc.get("input", {})
                        file_path = tc_input.get("file_path", "")
                        caption = tc_input.get("caption", "")
                        img = validate_image_path(
                            file_path, approved_directory, caption
                        )
                        # Cap total collected images per run so a flood of
                        # send_image_to_user calls can't spawn unbounded
                        # sequential Telegram sends (animations/documents each
                        # sleep 0.5s) or trip flood limits.
                        if img and len(mcp_images) < MAX_IMAGES_PER_RESPONSE:
                            mcp_images.append(img)

            # Capture tool calls
            if update_obj.tool_calls:
                for tc in update_obj.tool_calls:
                    name = tc.get("name", "unknown")
                    detail = (
                        self._summarize_tool_input(name, tc.get("input", {}))
                        if verbose_level >= 2
                        else ""
                    )
                    if verbose_level >= 1:
                        tool_log.append(
                            {"kind": "tool", "name": name, "detail": detail}
                        )
                    if draft_streamer and verbose_level >= 1:
                        icon = _tool_icon(name)
                        line = (
                            f"{icon} {name}: {detail}" if detail else f"{icon} {name}"
                        )
                        await draft_streamer.append_tool(line)

            # Capture assistant text (reasoning / commentary)
            if update_obj.type == "assistant" and update_obj.content:
                text = update_obj.content.strip()
                if text:
                    first_line = text.split("\n", 1)[0].strip()
                    if first_line:
                        # Redact secrets before this reasoning snippet reaches
                        # Telegram via the draft stream or verbose progress edit.
                        first_line = redact_secrets(first_line)
                        if verbose_level >= 1:
                            tool_log.append(
                                {"kind": "text", "detail": first_line[:120]}
                            )
                        if draft_streamer and verbose_level >= 1:
                            await draft_streamer.append_tool(
                                f"\U0001f4ac {first_line[:120]}"
                            )

            # Stream text to user via draft (prefer token deltas;
            # skip full assistant messages to avoid double-appending)
            if draft_streamer and verbose_level >= 1 and update_obj.content:
                if update_obj.type == "stream_delta":
                    # Redact secrets from live token deltas — the final message
                    # is redacted too, but the draft must not leak first.
                    await draft_streamer.append_text(redact_secrets(update_obj.content))

            # Throttle progress message edits to avoid Telegram rate limits.
            # A streamer that disabled itself (draft rejected by Telegram) is
            # treated as absent, so the user still sees progress.
            if verbose_level >= 1 and (
                draft_streamer is None or not draft_streamer.enabled
            ):
                now = time.time()
                in_flight = edit_task[0] is not None and not edit_task[0].done()
                if not in_flight and (now - last_edit_time[0]) >= 2.0 and tool_log:
                    last_edit_time[0] = now
                    new_text = self._format_verbose_progress(
                        tool_log, verbose_level, start_time
                    )
                    edit_task[0] = asyncio.create_task(_edit_progress(new_text))

        return _on_stream

    async def _send_images(
        self,
        update: Update,
        images: List[ImageAttachment],
        reply_to_message_id: Optional[int] = None,
        caption: Optional[str] = None,
        caption_parse_mode: Optional[str] = None,
    ) -> bool:
        return await send_response_images(
            update.message, images, reply_to_message_id, caption, caption_parse_mode
        )

    async def _deliver_response(
        self,
        update: Update,
        formatted_messages: List["FormattedMessage"],
        images: List[ImageAttachment],
    ) -> None:
        """Send a formatted Claude response back to the user.

        Shared by the text and media agentic handlers. When there is a single
        message that fits, text + images are combined into one captioned photo;
        otherwise the text messages are sent (HTML, falling back to plain text
        then a delivery-error notice) followed by the images. The messages are
        assumed to already have secrets redacted by the caller.
        """
        # Two independent facts, previously conflated into one flag: whether the
        # images have already gone out, and whether the response text rode along
        # as their caption. ``_send_images`` delivers the images in every branch
        # but only embeds the caption for a single photo with no per-image
        # caption of its own — so reading its ``False`` as "images not sent"
        # delivered every GIF, SVG and MCP-captioned photo twice.
        images_sent = False
        caption_embedded = False
        if images and len(formatted_messages) == 1:
            msg = formatted_messages[0]
            if msg.text and len(msg.text) <= 1024 and not msg.file_markup:
                # Set before awaiting: a partial failure inside _send_images must
                # not cause a second full pass over the same attachments.
                images_sent = True
                try:
                    caption_embedded = await self._send_images(
                        update,
                        images,
                        reply_to_message_id=update.message.message_id,
                        caption=msg.text,
                        caption_parse_mode=msg.parse_mode,
                    )
                except Exception as img_err:
                    logger.warning("Image+caption send failed", error=str(img_err))

        if not caption_embedded:
            for i, message in enumerate(formatted_messages):
                if not message.text or not message.text.strip():
                    continue
                try:
                    await update.message.reply_text(
                        message.text,
                        parse_mode=message.parse_mode,
                        reply_markup=message.file_markup,
                        reply_to_message_id=(
                            update.message.message_id if i == 0 else None
                        ),
                    )
                except Exception as send_err:
                    logger.warning(
                        "Failed to send HTML response, retrying as plain text",
                        error=str(send_err),
                        message_index=i,
                    )
                    try:
                        await update.message.reply_text(
                            (
                                html_to_plain_text(message.text)
                                if message.parse_mode
                                else message.text
                            ),
                            reply_markup=message.file_markup,
                            reply_to_message_id=(
                                update.message.message_id if i == 0 else None
                            ),
                        )
                    except Exception:
                        await update.message.reply_text(
                            "Failed to deliver response. Please try again.",
                            reply_to_message_id=(
                                update.message.message_id if i == 0 else None
                            ),
                        )
                if i < len(formatted_messages) - 1:
                    await asyncio.sleep(0.5)

            if images and not images_sent:
                try:
                    await self._send_images(
                        update,
                        images,
                        reply_to_message_id=update.message.message_id,
                    )
                except Exception as img_err:
                    logger.warning("Image send failed", error=str(img_err))

    async def _run_and_format(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
        user_id: int,
        progress_msg: Any,
        request_id: str,
        interrupt_event: asyncio.Event,
        mcp_images: List[ImageAttachment],
        stop_kb: Optional[InlineKeyboardMarkup] = None,
        images: Optional[List[Dict[str, str]]] = None,
        draft_streamer: Optional[DraftStreamer] = None,
    ) -> Tuple[List["FormattedMessage"], bool]:
        """Run one prompt through Claude and turn the outcome into messages.

        Single home for everything both agentic paths (text and media) must do
        identically: budget reservation, the run itself, the ``is_error`` branch,
        cost settlement, persistence and formatting. Keeping one copy is what
        stops the two paths from drifting on *when* a run is charged or stored.

        Must be called inside ``_claude_run`` (it needs that run's
        *interrupt_event*). Returns ``(formatted_messages, success)``. An empty
        message list means the outcome was already reported in place on
        *progress_msg* (integration missing, budget refused) — the caller must
        leave that message alone and stop.
        """
        from .handlers.message import _format_error_message
        from .utils.formatting import FormattedMessage, ResponseFormatter

        claude_integration = context.bot_data.get("claude_integration")
        if not claude_integration:
            await progress_msg.edit_text(
                "Claude integration not available. Check configuration.",
                reply_markup=None,
            )
            return [], False

        current_dir = context.user_data.get(
            "current_directory", self.settings.approved_directory
        )
        session_id = context.user_data.get("claude_session_id")
        # Check if /new was used — skip auto-resume for this first message. The
        # flag is only cleared after a successful run so retries keep the intent.
        force_new = bool(context.user_data.get("force_new_session"))

        verbose_level = self._get_verbose_level(context)
        tool_log: List[Dict[str, Any]] = []
        on_stream = self._make_stream_callback(
            verbose_level,
            progress_msg,
            tool_log,
            time.monotonic(),
            mcp_images=mcp_images,
            approved_directory=self.settings.file_tool_boundary(current_dir),
            draft_streamer=draft_streamer,
            reply_markup=stop_kb,
            interrupt_event=interrupt_event,
        )

        # Rate limiting was already enforced by rate_limit_middleware (group -1);
        # re-checking here would double-charge the token bucket. The money for
        # this specific run is held below and released in the finally on every
        # path (success, soft error, exception, cancel).
        rate_limiter = context.bot_data.get("rate_limiter")
        reservation_id: Optional[str] = None
        actual_cost = 0.0
        if rate_limiter:
            reservation_id, reserve_error = await rate_limiter.reserve_cost(
                user_id, estimate_message_cost(update)
            )
            if reserve_error:
                await progress_msg.edit_text(
                    escape_html(reserve_error), parse_mode="HTML", reply_markup=None
                )
                return [], False

        try:
            claude_response = await claude_integration.run_command(
                prompt=prompt,
                working_directory=current_dir,
                user_id=user_id,
                session_id=session_id,
                on_stream=on_stream,
                force_new=force_new,
                images=images,
                interrupt_event=interrupt_event,
            )

            remember_run_session(context, claude_response, force_new)

            # Charge whatever Claude reports, including on a run flagged
            # is_error: error_max_turns and the max_budget_usd cap both burn real
            # tokens before failing, and a budget that ignores them lets a
            # retry loop spend without moving the counter. A run that produced
            # no ResultMessage at all reports cost 0 and settles at 0.
            actual_cost = claude_response.cost

            # Persist every run, soft error included, so history, cost
            # reporting and the audit trail see the same set of runs whether the
            # prompt arrived as text or as media.
            await persist_interaction(
                context.bot_data.get("storage"),
                user_id,
                prompt,
                claude_response,
            )

            # The run completed without raising but the SDK flagged an error
            # (e.g. no ResultMessage / budget cap). Surface it explicitly and
            # keep force_new set so the next message still starts fresh.
            #
            # ``interrupted`` is checked first: a Stop cancels the run before any
            # ResultMessage arrives, so the SDK layer also sets
            # is_error/error_type="no_result_message". Testing is_error first threw
            # away the partial text the SDK carefully preserved and showed a
            # generic "Claude returned an error" instead — the interrupted branch
            # below was unreachable for a real Stop.
            if claude_response.is_error and not claude_response.interrupted:
                detail = _format_error_message(
                    claude_response.error_type or "Agent returned an error."
                )
                if getattr(claude_response, "provider", "claude") == "codex":
                    if claude_response.error_type != "token_budget_exceeded":
                        detail = "❌ <b>Codex run failed</b>\n\n" + escape_html(
                            redact_secrets(claude_response.error_type or "Run failed")
                        )
                    if claude_response.content:
                        detail += "\n\n<b>Partial response:</b>\n" + escape_html(
                            redact_secrets(claude_response.content)[:2500]
                        )
                logger.warning(
                    "Agent run failed",
                    request_id=request_id,
                    provider=getattr(claude_response, "provider", "claude"),
                    error_type=claude_response.error_type,
                )
                return [
                    FormattedMessage(
                        self._error_with_ref(
                            detail,
                            request_id,
                        ),
                        parse_mode="HTML",
                    )
                ], False

            # Settle here rather than only in the finally: the near-limit warning
            # is derived from the post-settlement total, and the reply is composed
            # just below. The finally still runs — settling an already-settled id
            # is a documented no-op.
            budget_notice: Optional[str] = None
            if rate_limiter and reservation_id:
                budget_notice = await rate_limiter.settle_reservation(
                    reservation_id, actual_cost
                )
                reservation_id = None

            formatter = ResponseFormatter(self.settings)
            # Redact secrets from the response body before it leaves the bot —
            # tool OUTPUT (e.g. a printenv dump) can land here.
            response_content = redact_secrets(claude_response.content or "")
            if claude_response.interrupted:
                response_content = response_content + "\n\n_(Interrupted by user)_"
            if budget_notice:
                response_content = f"{response_content}\n\n⚠️ {budget_notice}"
            messages = formatter.format_claude_response(response_content)
            add_answer_file(context, update, messages, response_content)
            return messages, True

        except Exception as e:
            logger.error(
                "Claude integration failed",
                error=str(e),
                user_id=user_id,
            )
            # A dead CLI process leaves the resumed session in an unknown state;
            # resuming it on the next message just reproduces the failure. Drop
            # the stored id so the next message starts a fresh session without
            # the user having to run /new.
            if isinstance(e, ClaudeProcessError):
                context.user_data["claude_session_id"] = None
            # A timeout keeps the session: the CLI saved the conversation up to
            # it, and a follow-up ("continue", "why no answer?") needs that
            # context (owner's call, 2026-10-20). A forked id from the run wins.
            remember_run_timeout(context, e)
            # What Claude wrote before the timeout reaches the user, as a Stop's
            # partial text does, instead of being replaced by the error alone.
            partial = e.partial_content if isinstance(e, ClaudeTimeoutError) else ""
            if partial:
                notice = (
                    f"_(Timed out after {self.settings.claude_timeout_seconds}s — "
                    "the answer may be incomplete)_"
                )
                return (
                    ResponseFormatter(self.settings).format_claude_response(
                        f"{redact_secrets(partial)}\n\n{notice}"
                    ),
                    False,
                )
            return [
                FormattedMessage(
                    self._error_with_ref(_format_error_message(e), request_id),
                    parse_mode="HTML",
                )
            ], False
        finally:
            # Always release the hold, so a failed run cannot leave budget
            # blocked until the sweeper runs.
            if rate_limiter and reservation_id:
                await rate_limiter.settle_reservation(reservation_id, actual_cost)

    def _drafts_supported(self, chat: Any, message_thread_id: Optional[int]) -> bool:
        """Return True when draft streaming may be attempted for this chat.

        Private chats plus forum topics (the multi-project layout, where the
        user spends most of their time). A draft rejected by Telegram disables
        the streamer, and ``_make_stream_callback`` then falls back to verbose
        progress edits, so attempting it costs nothing.
        """
        if not self.settings.enable_stream_drafts:
            return False
        if chat.type == "private":
            return True
        return message_thread_id is not None and bool(getattr(chat, "is_forum", False))

    async def agentic_text(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Direct Claude passthrough. Simple progress. No suggestions."""
        # Correlation id tying this message through the Claude run, storage and
        # reply together in the logs. Bound so every downstream log carries it;
        # unbound in the finally below.
        request_id = uuid4().hex
        bind_contextvars(request_id=request_id)
        try:
            user_id = update.effective_user.id
            message_text = update.message.text

            logger.info(
                "Agentic text message",
                user_id=user_id,
                message_length=len(message_text),
            )

            chat = update.message.chat
            await chat.send_action("typing")

            # Stop button lives on the progress message; the run lifecycle
            # (interrupt event, lock, ActiveRequest, heartbeat) is owned by the
            # _claude_run context manager.
            stop_kb = self._build_stop_kb(user_id)
            progress_msg = await update.message.reply_text(
                "Working...", reply_markup=stop_kb
            )

            success = True
            draft_streamer: Optional[DraftStreamer] = None
            mcp_images: List[ImageAttachment] = []
            formatted_messages: List["FormattedMessage"] = []
            try:
                async with self._claude_run(
                    user_id=user_id,
                    chat=chat,
                    progress_msg=progress_msg,
                    stop_kb=stop_kb,
                ) as interrupt_event:
                    # Drafts in private chats and in forum topics (the
                    # multi-project layout). A topic that rejects drafts falls
                    # back to verbose progress edits on its own.
                    if self._get_verbose_level(context) and self._drafts_supported(
                        chat, update.message.message_thread_id
                    ):
                        draft_streamer = DraftStreamer(
                            bot=context.bot,
                            chat_id=chat.id,
                            draft_id=generate_draft_id(),
                            message_thread_id=update.message.message_thread_id,
                            throttle_interval=self.settings.stream_draft_interval,
                        )

                    formatted_messages, success = await self._run_and_format(
                        update=update,
                        context=context,
                        prompt=message_text,
                        user_id=user_id,
                        progress_msg=progress_msg,
                        request_id=request_id,
                        interrupt_event=interrupt_event,
                        mcp_images=mcp_images,
                        stop_kb=stop_kb,
                        draft_streamer=draft_streamer,
                    )
                    if not formatted_messages:
                        # Outcome already reported in place on the progress
                        # message (integration missing, budget refused).
                        return
            finally:
                if draft_streamer:
                    try:
                        await draft_streamer.flush()
                    except Exception:
                        logger.debug(
                            "Draft flush failed in finally block", user_id=user_id
                        )

            try:
                await progress_msg.delete()
            except Exception:
                logger.debug("Failed to delete progress message, ignoring")

            # Use MCP-collected images (from send_image_to_user tool calls)
            await self._deliver_response(update, formatted_messages, mcp_images)

            # Audit log
            audit_logger = context.bot_data.get("audit_logger")
            if audit_logger:
                await audit_logger.log_command(
                    user_id=user_id,
                    command="text_message",
                    args=[message_text[:100]],
                    success=success,
                )
        finally:
            unbind_contextvars("request_id")

    async def agentic_document(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Process file upload -> Claude, minimal chrome."""
        user_id = update.effective_user.id
        document = update.message.document

        logger.info(
            "Agentic document upload",
            user_id=user_id,
            filename=document.file_name,
        )

        # Security validation
        security_validator = context.bot_data.get("security_validator")
        if security_validator:
            # ``file_name`` is optional in Telegram and may be None for nameless
            # uploads — fall back to a placeholder so the typed validator never
            # receives None (matches the classic path in handlers/message.py).
            valid, error = security_validator.validate_filename(
                document.file_name or "document"
            )
            if not valid:
                await update.message.reply_text(f"File rejected: {error}")
                return

        # Size check against the declared metadata size. ``file_size`` is
        # Optional — Telegram may omit it — so an unknown size is treated as
        # "not yet verified" rather than 0, and the real byte length is
        # re-checked after download below.
        max_size = self.settings.max_file_upload_size_bytes
        max_mb = self.settings.max_file_upload_size_mb
        if exceeds_upload_limit(document.file_size, max_size):
            await update.message.reply_text(
                f"File too large ({document.file_size / 1024 / 1024:.1f}MB). "
                f"Max: {max_mb}MB."
            )
            return

        chat = update.message.chat
        await chat.send_action("typing")
        progress_msg = await update.message.reply_text("Working...")

        # Try enhanced file handler, fall back to basic
        features = context.bot_data.get("features")
        file_handler = features.get_file_handler() if features else None
        prompt: Optional[str] = None

        if file_handler:
            try:
                processed_file = await file_handler.handle_document_upload(
                    document,
                    user_id,
                    update.message.caption or "Please review this file:",
                )
                prompt = processed_file.prompt
            except FileTooLargeError as e:
                # Falling back would download the same over-limit file again.
                await progress_msg.edit_text(str(e))
                return
            except Exception as e:
                logger.warning(
                    "Enhanced file handler failed, falling back to basic",
                    error=str(e),
                    user_id=user_id,
                )
                file_handler = None

        if not file_handler:
            try:
                file = await document.get_file()
            except Exception:
                logger.exception("Could not retrieve Telegram document")
                await progress_msg.edit_text("Could not retrieve the document.")
                return
            # Re-check the resolved Telegram File metadata: the Document's
            # declared size may be absent or understated.
            if exceeds_upload_limit(getattr(file, "file_size", None), max_size):
                await progress_msg.edit_text(
                    f"File too large "
                    f"({getattr(file, 'file_size') / 1024 / 1024:.1f}MB). "
                    f"Max: {max_mb}MB."
                )
                return
            try:
                file_bytes = await file.download_as_bytearray()
            except Exception:
                logger.exception("Could not download Telegram document")
                await progress_msg.edit_text("Could not download the document.")
                return
            # Final hard cap on the bytes actually received, so a metadata size
            # that lied (or was missing) cannot push an over-limit payload
            # through to Claude.
            if exceeds_upload_limit(len(file_bytes), max_size):
                await progress_msg.edit_text(
                    f"File too large ({len(file_bytes) / 1024 / 1024:.1f}MB). "
                    f"Max: {max_mb}MB."
                )
                return
            try:
                content = file_bytes.decode("utf-8")
                if len(content) > 50000:
                    content = content[:50000] + "\n... (truncated)"
                caption = update.message.caption or "Please review this file:"
                # Pick a fence longer than any backtick run in the content so
                # embedded triple-backticks can't close the block early and
                # corrupt the prompt.
                display_name = " ".join((document.file_name or "document").splitlines())
                longest_run = max(
                    (len(m) for m in re.findall(r"`+", content + display_name)),
                    default=0,
                )
                fence = "`" * max(3, longest_run + 1)
                prompt = (
                    # ``file_name`` is optional in Telegram; without the fallback
                    # a nameless upload put a literal "None" in Claude's prompt.
                    f"{caption}\n\n**File:** {fence} {display_name} {fence}\n\n"
                    f"{fence}\n{content}\n{fence}"
                )
            except UnicodeDecodeError:
                await progress_msg.edit_text(
                    "Unsupported file format. Must be text-based (UTF-8)."
                )
                return

        # Process with Claude
        claude_integration = context.bot_data.get("claude_integration")
        if not claude_integration:
            await progress_msg.edit_text(
                "Claude integration not available. Check configuration."
            )
            return

        # Route through the shared media handler: it owns the Stop keyboard,
        # ActiveRequest registration, interrupt event, secret redaction, and
        # is_error handling (so the document path inherits them, and a failed
        # run can no longer leave a dead "Working..." message behind).
        try:
            await self._handle_agentic_media_message(
                update=update,
                context=context,
                prompt=prompt,
                progress_msg=progress_msg,
                user_id=user_id,
                chat=chat,
            )
        except Exception as e:
            from .handlers.message import _format_error_message

            # progress_msg may already be deleted at this point — reply fresh
            # instead of editing a deleted message (which would mask the error).
            await update.effective_message.reply_text(
                _format_error_message(e), parse_mode="HTML"
            )
            logger.error("Claude file processing failed", error=str(e), user_id=user_id)

    async def agentic_photo(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Process photo -> Claude, minimal chrome."""
        user_id = update.effective_user.id

        features = context.bot_data.get("features")
        image_handler = features.get_image_handler() if features else None

        if not image_handler:
            await update.message.reply_text("Photo processing is not available.")
            return

        chat = update.message.chat
        await chat.send_action("typing")
        progress_msg = await update.message.reply_text("Working...")

        handed_off = False
        try:
            prompt, images = await photo_prompt(image_handler, update.message)
            handed_off = True
            await self._handle_agentic_media_message(
                update=update,
                context=context,
                prompt=prompt,
                progress_msg=progress_msg,
                user_id=user_id,
                chat=chat,
                images=images,
            )

        except Exception as e:
            from .handlers.message import _format_error_message

            if handed_off:
                await update.effective_message.reply_text(
                    _format_error_message(e), parse_mode="HTML"
                )
            else:
                await progress_msg.edit_text(
                    _format_error_message(e), parse_mode="HTML"
                )
            logger.error(
                "Claude photo processing failed", error=str(e), user_id=user_id
            )

    async def agentic_voice(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Transcribe voice message -> Claude, minimal chrome."""
        user_id = update.effective_user.id

        features = context.bot_data.get("features")
        voice_handler = features.get_voice_handler() if features else None

        if not voice_handler:
            await update.message.reply_text(self._voice_unavailable_message())
            return

        chat = update.message.chat
        await chat.send_action("typing")
        progress_msg = await update.message.reply_text("Transcribing...")

        handed_off = False
        try:
            voice = update.message.voice
            processed_voice = await voice_handler.process_voice_message(
                voice, update.message.caption
            )
            prompt = await reviewed_voice_prompt(
                processed_voice,
                update.message.caption,
                self.settings.voice_review_transcription,
            )
            if prompt is None:
                await progress_msg.edit_text("Voice request cancelled or expired.")
                return

            await progress_msg.edit_text("Working...")
            handed_off = True
            await self._handle_agentic_media_message(
                update=update,
                context=context,
                prompt=prompt,
                progress_msg=progress_msg,
                user_id=user_id,
                chat=chat,
            )

        except Exception as e:
            from .handlers.message import _format_error_message

            if handed_off:
                await update.effective_message.reply_text(
                    _format_error_message(e), parse_mode="HTML"
                )
            else:
                await progress_msg.edit_text(
                    _format_error_message(e), parse_mode="HTML"
                )
            logger.error(
                "Claude voice processing failed", error=str(e), user_id=user_id
            )

    async def _handle_agentic_media_message(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        prompt: str,
        progress_msg: Any,
        user_id: int,
        chat: Any,
        images: Optional[List[Dict[str, str]]] = None,
    ) -> None:
        """Run a media-derived prompt through Claude and send responses."""
        # Correlation id tying this media message through the Claude run,
        # storage and reply together in the logs. Unbound in the finally below.
        request_id = uuid4().hex
        bind_contextvars(request_id=request_id)
        try:
            # Stop button on the existing progress message; the run lifecycle
            # (interrupt event, lock, ActiveRequest, heartbeat) is owned by the
            # _claude_run context manager (same mechanism as agentic_text).
            stop_kb = self._build_stop_kb(user_id)
            try:
                await progress_msg.edit_reply_markup(reply_markup=stop_kb)
            except Exception:
                pass

            mcp_images_media: List[ImageAttachment] = []
            formatted_messages: List["FormattedMessage"] = []

            async with self._claude_run(
                user_id=user_id,
                chat=chat,
                progress_msg=progress_msg,
                stop_kb=stop_kb,
            ) as interrupt_event:
                # Same single implementation as the text path: reservation,
                # is_error handling, cost settlement, persistence and formatting.
                formatted_messages, _success = await self._run_and_format(
                    update=update,
                    context=context,
                    prompt=prompt,
                    user_id=user_id,
                    progress_msg=progress_msg,
                    request_id=request_id,
                    interrupt_event=interrupt_event,
                    mcp_images=mcp_images_media,
                    stop_kb=stop_kb,
                    images=images,
                )
                if not formatted_messages:
                    # Outcome already reported in place on the progress message.
                    return

            # Always clear the "Working..." message (with its Stop button)
            # before replying — a stale progress message next to an error
            # response is worse than no progress message at all.
            try:
                await progress_msg.delete()
            except Exception:
                logger.debug("Failed to delete progress message, ignoring")

            # Use MCP-collected images (from send_image_to_user tool calls).
            await self._deliver_response(update, formatted_messages, mcp_images_media)
        finally:
            unbind_contextvars("request_id")

    async def _handle_stop_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle stop: callbacks — interrupt a running Claude request."""
        query = update.callback_query
        # callback_data is client-supplied and the ``^stop:`` pattern accepts any
        # payload, so "stop:abc" would raise before the query is answered and
        # leave the user with a spinning button.
        try:
            target_user_id = int(query.data.split(":", 1)[1])
        except (IndexError, ValueError):
            await query.answer("Invalid stop request.", show_alert=False)
            return

        # Only the requesting user can stop their own request
        if query.from_user.id != target_user_id:
            await query.answer(
                "Only the requesting user can stop this.", show_alert=True
            )
            return

        active = self._active_requests.get(target_user_id)
        if not active:
            await query.answer("Already completed.", show_alert=False)
            return
        if active.interrupted:
            await query.answer("Already stopping...", show_alert=False)
            return

        active.interrupt_event.set()
        active.interrupted = True
        await query.answer("Stopping...", show_alert=False)

        try:
            await active.progress_msg.edit_text("Stopping...", reply_markup=None)
        except Exception:
            pass

    async def _handle_unknown_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Forward unknown slash commands to Claude in agentic mode.

        Registered commands are handled earlier in the same PTB group.
        """
        msg = update.effective_message
        if not msg or not msg.text:
            return
        cmd = msg.text.split()[0].lstrip("/").split("@")[0].lower()
        if cmd in self._known_commands:
            return  # let the registered CommandHandler take care of it
        # Forward unrecognised /commands to Claude as natural language
        await self.agentic_text(update, context)

    def _voice_unavailable_message(self) -> str:
        """Return provider-aware guidance when voice feature is unavailable."""
        return (
            "Voice processing is not available. "
            f"Set {self.settings.voice_provider_api_key_env} "
            f"for {self.settings.voice_provider_display_name} and install "
            'voice extras with: pip install "claude-code-telegram[voice]"'
        )

    def _navigation_root(self, context: ContextTypes.DEFAULT_TYPE) -> Path:
        """Root that /repo and ``cd:`` navigation is confined to.

        In project-thread mode each topic is pinned to its project root, and
        ``_persist_thread_state`` clamps any wider move back to it — so confine
        navigation to that root instead of the global approved directory. Using
        the approved root there would accept a switch that is then silently
        reverted, leaving the user with a misleading "Switched to X".
        """
        thread_context = context.user_data.get("_thread_context")
        if thread_context:
            return Path(thread_context["project_root"])
        return self.settings.approved_directory

    def _resolve_within_approved(
        self, name: str, base: Optional[Path] = None
    ) -> Optional[Path]:
        """Resolve *name* under *base* (the approved root by default), or
        ``None`` if it escapes it.

        Guards /repo and ``cd:`` navigation against ``..`` traversal, absolute
        paths (on Windows ``base / "C:/x"`` discards ``base`` entirely) and
        symlinks that resolve outside the root — any of which would otherwise
        move the working directory past the boundary. Returns the resolved path
        only when it is an existing directory inside the root.
        """
        base = base or self.settings.approved_directory
        candidate = (base / name).resolve()
        try:
            candidate.relative_to(base.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_dir() else None

    async def agentic_repo(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """List repos in workspace or switch to one.

        /repo          — list subdirectories with git indicators
        /repo <name>   — switch to that directory, resume session if available
        """
        target_name = command_tail(update.message.text).strip()
        base = self._navigation_root(context)
        current_dir = context.user_data.get("current_directory", base)

        if target_name:
            # Switch to named repo
            # resolve() + is_dir() stat the FS: keep them off the event loop.
            target_path = await asyncio.to_thread(
                self._resolve_within_approved, target_name, base
            )
            if target_path is None:
                await update.message.reply_text(
                    f"Directory not found: <code>{escape_html(target_name)}</code>",
                    parse_mode="HTML",
                )
                return

            # Try to find a resumable session
            claude_integration = context.bot_data.get("claude_integration")
            session_id = None
            if claude_integration:
                existing = await claude_integration.find_resumable_session(
                    update.effective_user.id, target_path
                )
                if existing:
                    session_id = existing.session_id
            # Off the event loop, like the listing below (slow/networked FS).
            is_git = await asyncio.to_thread((target_path / ".git").is_dir)
            context.user_data.update(
                current_directory=target_path, claude_session_id=session_id
            )
            git_badge = " (git)" if is_git else ""
            session_badge = " · session resumed" if session_id else ""

            await update.message.reply_text(
                f"Switched to <code>{escape_html(target_name)}/</code>"
                f"{git_badge}{session_badge}",
                parse_mode="HTML",
            )

            audit_logger = context.bot_data.get("audit_logger")
            if audit_logger:
                await audit_logger.log_command(
                    user_id=update.effective_user.id,
                    command="repo",
                    args=[target_name],
                    success=True,
                )
            return

        # No args — list repos. The scan (iterdir + one stat per entry for the
        # git badge) runs off the event loop like the equivalent listings in
        # callback.py and file_handler.py: on a slow or networked filesystem it
        # would otherwise stall update processing for every user.
        def _scan_repos() -> List[Tuple[str, bool]]:
            return [
                (d.name, (d / ".git").is_dir())
                for d in sorted(base.iterdir(), key=lambda d: d.name)
                if d.is_dir() and not d.name.startswith(".")
            ]

        try:
            entries = await asyncio.to_thread(_scan_repos)
        except OSError as e:
            # The OSError text carries absolute host paths — log it only.
            logger.error("Error reading workspace", error=str(e))
            await update.message.reply_text(
                "Error reading workspace. The details have been logged."
            )
            return

        if not entries:
            await update.message.reply_text(
                f"No repos in <code>{escape_html(str(base))}</code>.\n"
                'Clone one by telling me, e.g. <i>"clone org/repo"</i>.',
                parse_mode="HTML",
            )
            return

        rows: list[tuple[str, InlineKeyboardButton | None]] = []
        current_name = current_dir.name if current_dir != base else None

        for name, is_git in entries:
            icon = "\U0001f4e6" if is_git else "\U0001f4c1"
            marker = " \u25c0" if name == current_name else ""
            rows.append(
                (
                    f"{icon} <code>{escape_html(name)}/</code>{marker}",
                    directory_button(name),
                )
            )
        controls = (
            [InlineKeyboardButton("Workspace root", callback_data="cd:/")]
            if current_dir != base
            else None
        )
        for text, markup in listing_pages(
            "<b>Repos</b>", rows, columns=2, controls=controls
        ):
            await update.message.reply_text(
                text, parse_mode="HTML", reply_markup=markup
            )

    async def cmd_schedule(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Manage scheduled jobs (admin only).

        /schedule list                       — list active jobs
        /schedule add <cron(5 fields)> <prompt...>  — add a cron job
        /schedule remove <job_id>            — remove a job
        """
        user_id = update.effective_user.id

        # Admin gate — scheduling is a privileged automation lever.
        if not self.settings.is_admin(user_id):
            await update.message.reply_text(
                "🔒 <b>Admin only</b>\n\nThis command is restricted to "
                "administrators.",
                parse_mode="HTML",
            )
            audit_logger = context.bot_data.get("audit_logger")
            if audit_logger:
                await audit_logger.log_security_violation(
                    user_id=user_id,
                    violation_type="unauthorized_admin_command",
                    details="/schedule denied (not an admin)",
                    severity="medium",
                )
            logger.warning("Unauthorized /schedule attempt", user_id=user_id)
            return

        scheduler = context.bot_data.get("scheduler")
        if scheduler is None:
            await update.message.reply_text(
                "Scheduler is disabled (set <code>ENABLE_SCHEDULER=true</code>).",
                parse_mode="HTML",
            )
            return

        usage = (
            "<b>Usage</b>\n"
            "<code>/schedule list</code>\n"
            "<code>/schedule add &lt;cron 5 fields&gt; &lt;prompt&gt;</code>\n"
            "<code>/schedule remove &lt;job_id&gt;</code>"
        )

        text = update.message.text or ""
        args = text.split()[1:]
        sub = args[0].lower() if args else ""

        if sub == "list":
            jobs = await scheduler.list_jobs()
            if not jobs:
                await update.message.reply_text("No scheduled jobs.")
            else:
                lines: List[str] = []
                for job in jobs:
                    job_id = job.get("job_id", "?")
                    job_name = _truncate(str(job.get("job_name", "?")), 120)
                    cron_expr = _truncate(str(job.get("cron_expression", "?")), 100)
                    next_run = self._scheduler_next_run(scheduler, job_id)
                    next_str = f" · next {next_run}" if next_run else " · no future run"
                    lines.append(
                        f"<code>{escape_html(str(job_id))}</code> · "
                        f"<b>{escape_html(str(job_name))}</b> · "
                        f"<code>{escape_html(str(cron_expr))}</code>{next_str}"
                    )
                for chunk, _ in listing_pages(
                    "<b>Scheduled jobs</b>", [(line, None) for line in lines]
                ):
                    await update.message.reply_text(chunk, parse_mode="HTML")

        elif sub == "add":
            # /schedule add <m> <h> <dom> <mon> <dow> <prompt...>
            if len(args) < 7:
                await update.message.reply_text(usage, parse_mode="HTML")
                return
            cron_expression = " ".join(args[1:6])
            prompt = command_tail(text, fields=7)
            if not prompt.strip():
                await update.message.reply_text(usage, parse_mode="HTML")
                return
            job_name = prompt.split()[0][:40] or "job"
            try:
                job_id = await scheduler.add_job(
                    job_name=job_name,
                    cron_expression=cron_expression,
                    prompt=prompt,
                    target_chat_ids=[update.effective_chat.id],
                    created_by=user_id,
                )
            except ValueError as e:
                # CronTrigger.from_crontab's message names the bad field.
                await update.message.reply_text(
                    f"Failed to add job: {escape_html(str(e))}",
                    parse_mode="HTML",
                )
                return
            except Exception as e:
                # Anything else (storage, scheduler) stays in the log.
                logger.error("Failed to add scheduled job", error=str(e))
                await update.message.reply_text(
                    "Failed to add job. The details have been logged."
                )
                return
            await update.message.reply_text(
                f"Added job <code>{escape_html(str(job_id))}</code> "
                f"(<code>{escape_html(cron_expression)}</code>).",
                parse_mode="HTML",
            )

        elif sub == "remove":
            if len(args) < 2:
                await update.message.reply_text(usage, parse_mode="HTML")
                return
            job_id = args[1]
            # remove_job reports whether an active job actually existed, so a
            # typo'd id no longer gets a confident "Removed".
            try:
                removed = await scheduler.remove_job(job_id)
            except Exception:
                logger.exception("Failed to remove scheduled job", job_id=job_id)
                await update.message.reply_text(
                    "Failed to remove job. The details have been logged."
                )
                return
            if removed:
                await update.message.reply_text(
                    f"Removed job <code>{escape_html(str(job_id))}</code>.",
                    parse_mode="HTML",
                )
            else:
                await update.message.reply_text(
                    f"No active job <code>{escape_html(str(job_id))}</code>.",
                    parse_mode="HTML",
                )

        else:
            await update.message.reply_text(usage, parse_mode="HTML")

        # Audit log
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=user_id,
                command="schedule",
                args=[sub or "(none)"],
                success=True,
            )

    @staticmethod
    def _scheduler_next_run(scheduler: Any, job_id: str) -> Optional[str]:
        """Return the next run time of a live APScheduler job, if available."""
        try:
            job = scheduler._scheduler.get_job(job_id)
        except Exception:
            return None
        next_run_time = getattr(job, "next_run_time", None) if job else None
        if next_run_time is None:
            return None
        return next_run_time.strftime("%Y-%m-%d %H:%M %Z").strip()

    async def cmd_events(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show recent failed / retrying / dead-letter webhook deliveries (admin)."""
        user_id = update.effective_user.id

        if not self.settings.is_admin(user_id):
            await update.message.reply_text(
                "🔒 <b>Admin only</b>\n\nThis command is restricted to "
                "administrators.",
                parse_mode="HTML",
            )
            audit_logger = context.bot_data.get("audit_logger")
            if audit_logger:
                await audit_logger.log_security_violation(
                    user_id=user_id,
                    violation_type="unauthorized_admin_command",
                    details="/events denied (not an admin)",
                    severity="medium",
                )
            logger.warning("Unauthorized /events attempt", user_id=user_id)
            return

        storage = context.bot_data.get("storage")
        if storage is None:
            await update.message.reply_text("Storage is unavailable.")
            return

        try:
            async with storage.db_manager.get_connection() as conn:
                cursor = await conn.execute(
                    "SELECT provider, event_type, delivery_id, processed, "
                    "attempts, last_error FROM webhook_events "
                    "WHERE processed IN (0, 2) OR attempts > 0 "
                    "ORDER BY CASE WHEN processed = 1 THEN 1 ELSE 0 END, "
                    "COALESCE(last_attempt_at, received_at) DESC LIMIT 15"
                )
                rows = [dict(r) for r in await cursor.fetchall()]
                cursor = await conn.execute(
                    "SELECT processed, COUNT(*) FROM webhook_events "
                    "WHERE processed IN (0, 2) GROUP BY processed"
                )
                counts = dict(await cursor.fetchall())
        except Exception:
            logger.exception("Failed to load webhook events for /events")
            await update.message.reply_text("Failed to load webhook events.")
            return

        if not rows and not counts:
            await update.message.reply_text("No failed or retrying webhook events.")
            return

        state_icon = {0: "⏳ retry", 1: "✅ recovered", 2: "💀 dead"}
        lines: List[str] = []
        for r in rows:
            icon = state_icon.get(int(r.get("processed") or 0), "?")
            delivery = _truncate(str(r.get("delivery_id") or "?"), 200)
            etype = _truncate(str(r.get("event_type") or "?"), 110)
            attempts = r.get("attempts") or 0
            err = str(r.get("last_error") or "")
            if len(err) > 120:
                err = err[:120] + "…"
            err_line = f"\n   {escape_html(err)}" if err else ""
            lines.append(
                f"{icon} · <b>{escape_html(etype)}</b> · "
                f"<code>{escape_html(delivery)}</code> · {attempts} att.{err_line}"
            )

        header = (
            f"<b>Webhook events</b>\nPending {counts.get(0, 0)} · "
            f"Exhausted {counts.get(2, 0)}"
        )
        for chunk, _ in listing_pages(
            header, [(line, None) for line in lines] or [("No retries recorded.", None)]
        ):
            await update.message.reply_text(chunk, parse_mode="HTML")

        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=user_id, command="events", args=[], success=True
            )

    async def _agentic_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle cd: callbacks — switch directory and resume session if available."""
        query = update.callback_query
        await query.answer()

        data = query.data
        action, project_name = data.split(":", 1)
        root = self._navigation_root(context)
        if action == "cdh":
            found = await asyncio.to_thread(find_directory_name, root, project_name)
            if found is None:
                await query.edit_message_text("Directory no longer available.")
                return
            project_name = found

        # resolve() + is_dir() stat the FS: keep them off the event loop.
        new_path = await asyncio.to_thread(
            self._resolve_within_approved,
            "." if project_name == "/" else project_name,
            root,
        )

        if new_path is None:
            await query.edit_message_text(
                f"Directory not found: <code>{escape_html(project_name)}</code>",
                parse_mode="HTML",
            )
            return

        # Look for a resumable session instead of always clearing
        claude_integration = context.bot_data.get("claude_integration")
        session_id = None
        if claude_integration:
            existing = await claude_integration.find_resumable_session(
                query.from_user.id, new_path
            )
            if existing:
                session_id = existing.session_id
        # Off the event loop, like the /repo listing (slow/networked FS).
        is_git = await asyncio.to_thread((new_path / ".git").is_dir)
        context.user_data.update(
            current_directory=new_path, claude_session_id=session_id
        )
        git_badge = " (git)" if is_git else ""
        session_badge = " · session resumed" if session_id else ""

        shown = "/" if project_name == "/" else f"{project_name}/"
        await query.edit_message_text(
            f"Switched to <code>{escape_html(shown)}</code>"
            f"{git_badge}{session_badge}",
            parse_mode="HTML",
            reply_markup=(
                InlineKeyboardMarkup(
                    [[InlineKeyboardButton("Workspace root", callback_data="cd:/")]]
                )
                if new_path != root
                else None
            ),
        )

        # Audit log
        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=query.from_user.id,
                command="cd",
                args=[project_name],
                success=True,
            )

    async def agentic_sessions(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """List resumable sessions with resume buttons.

        A regular user only sees sessions the bot recorded against *their*
        Telegram ID. Sessions discovered on disk under ``~/.claude/projects``
        (CLI, VS Code, another operator's runs) carry no Telegram owner, so they
        are listed for admins only.
        """
        from ..claude.local_sessions import (
            _is_within,
            list_all_local_sessions,
            load_session_previews,
        )

        user_id = update.effective_user.id
        current_session_id = context.user_data.get("claude_session_id")

        # Scope to the root the caller is currently pinned to — the project
        # topic's root in thread mode, otherwise the approved directory. Every
        # row here is one tap away from becoming current_directory, so listing
        # anything outside that root would let a tap cross the boundary.
        root = self._navigation_root(context)
        limit = 15
        now = datetime.now(UTC)
        valid_since = now - timedelta(hours=self.settings.session_timeout_hours)

        entries: List[_SessionEntry] = []
        by_id: Dict[str, _SessionEntry] = {}

        storage = context.bot_data.get("storage")
        if storage is not None:
            own = await storage.sessions.get_user_sessions(user_id, active_only=False)
            for sess in own:
                if len(entries) >= limit:
                    break
                if not sess.project_path or not _is_within(
                    Path(sess.project_path), root
                ):
                    continue
                when = sess.last_used
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                entry = _SessionEntry(
                    session_id=sess.session_id,
                    cwd=sess.project_path,
                    when=when,
                    available=sess.is_active and when >= valid_since,
                )
                by_id[sess.session_id] = entry
                entries.append(entry)

        if self.settings.is_admin(user_id):
            # Synchronous JSONL filesystem scan — offload to a thread so it does
            # not block the event loop.
            local_sessions = await asyncio.to_thread(
                list_all_local_sessions,
                limit=limit,
                within=root,
            )
            for local in local_sessions:
                known = by_id.get(local.session_id)
                if known is not None:
                    # Same session from both sources: keep the owned entry but
                    # borrow the JSONL previews, which storage does not record.
                    if not known.preview:
                        known.preview = local.first_message
                    if not known.last_preview:
                        known.last_preview = local.last_message
                    continue
                entries.append(
                    _SessionEntry(
                        session_id=local.session_id,
                        cwd=local.cwd,
                        when=datetime.fromtimestamp(local.mtime, tz=UTC),
                        preview=local.first_message,
                        last_preview=local.last_message,
                        is_local=True,
                    )
                )

        entries.sort(key=lambda e: e.when, reverse=True)
        entries = entries[:limit]

        if not entries:
            await update.message.reply_text("No sessions found.")
            return

        # Rows that came from storage carry no preview at all — an 8-hex id and
        # a path do not tell two sessions in the same project apart. The JSONL
        # for a known session is at a computable path, so filling them in is a
        # couple of bounded reads per row rather than a directory walk.
        needs_preview = [
            e
            for e in entries
            if not e.preview
            and not e.last_preview
            and session_provider(e.session_id) == "claude"
        ]
        if needs_preview:
            previews = await asyncio.to_thread(
                lambda rows=needs_preview: [
                    load_session_previews(Path(e.cwd), e.session_id) for e in rows
                ]
            )
            for entry, (first_msg, last_msg) in zip(needs_preview, previews):
                entry.preview = first_msg
                entry.last_preview = last_msg
        codex_ids = [
            entry.session_id
            for entry in entries
            if session_provider(entry.session_id) == "codex"
        ]
        if storage is not None and codex_ids:
            previews_by_id = await storage.messages.get_session_previews(
                user_id, codex_ids
            )
            for entry in entries:
                if entry.session_id in previews_by_id:
                    entry.preview, entry.last_preview = previews_by_id[entry.session_id]

        # Which session the *next* message in the current directory would
        # actually resume. Not necessarily the id in user_data: after a timeout
        # reset, or for a directory last used from another client, the resolver
        # can land on a different session (or none).
        current_dir = context.user_data.get(
            "current_directory", self.settings.approved_directory
        )
        resumable_id: Optional[str] = None
        claude_integration = context.bot_data.get("claude_integration")
        if claude_integration is not None and not context.user_data.get(
            "force_new_session"
        ):
            try:
                provider = (
                    await claude_integration.get_provider(user_id, Path(current_dir))
                    if isinstance(claude_integration, AgentRouter)
                    else "claude"
                )
                resumable_id = next(
                    (
                        entry.session_id
                        for entry in entries
                        if entry.session_id == current_session_id
                        and entry.available
                        and session_provider(entry.session_id) == provider
                        and Path(entry.cwd).resolve() == Path(current_dir).resolve()
                    ),
                    None,
                )
                if resumable_id is None:
                    resumable = await claude_integration.find_resumable_session(
                        user_id, Path(current_dir)
                    )
                    resumable_id = resumable.session_id if resumable else None
            except Exception:
                logger.debug("Resumable-session lookup failed for /sessions")

        rows: list[tuple[str, InlineKeyboardButton | None]] = []

        for i, sess in enumerate(entries, 1):
            # Show relative path from the scoping root if possible
            try:
                display_path = str(Path(sess.cwd).relative_to(root))
            except ValueError:
                display_path = Path(sess.cwd).name or sess.cwd

            short_id = sess.session_id.removeprefix(CODEX_PREFIX)[:8]
            age_s = max(0, int((now - sess.when).total_seconds()))
            if age_s >= 86400:
                age_str = f"{age_s // 86400}d ago"
            elif age_s >= 3600:
                age_str = f"{age_s // 3600}h ago"
            else:
                age_str = f"{age_s // 60}m ago"

            # "active" is the session the next message in the current
            # directory actually resumes. The plain marker means "stored as
            # current" without being the one the resolver picked.
            if resumable_id and sess.session_id == resumable_id:
                marker = " ● active"
            elif sess.session_id == current_session_id:
                marker = " ◀"
            else:
                marker = ""
            origin = " · local" if sess.is_local else ""
            if session_provider(sess.session_id) == "codex":
                origin += " · Codex"
            if not sess.available:
                origin += " · archived"
            preview = ""
            if sess.preview:
                first_line = escape_html(_truncate(redact_secrets(sess.preview), 40))
                preview += _PREVIEW_INDENT + f"<i>{first_line}</i>"
            if sess.last_preview and sess.last_preview != sess.preview:
                # The latest prompt is what identifies a long-running session;
                # its opening line usually does not.
                last_line = escape_html(
                    _truncate(redact_secrets(sess.last_preview), 40)
                )
                preview += _PREVIEW_INDENT + f"↳ <i>{last_line}</i>"
            path_text = display_path
            if len(path_text) > 160:
                path_text = "…" + path_text[-159:]
            line = (
                f"{i}. <code>{escape_html(path_text)}/</code>"
                f" · <code>{short_id}</code> · {age_str}{origin}{marker}{preview}"
            )

            # Provider-prefixed and externally stored IDs may exceed Telegram's
            # callback limit; retain the row but omit an unusable button.
            callback_data = f"resume:{sess.session_id}"
            if not sess.available or len(callback_data.encode("utf-8")) > 64:
                rows.append((line, None))
                continue
            # Button text: show first words of the conversation
            btn_label = f"{short_id}"
            if sess.preview:
                btn_msg = _truncate(redact_secrets(sess.preview), 30)
                btn_label = f"{short_id} {btn_msg}"
            rows.append(
                (line, InlineKeyboardButton(btn_label, callback_data=callback_data))
            )
        for text, markup in listing_pages("<b>Sessions</b>", rows):
            await update.message.reply_text(
                text, parse_mode="HTML", reply_markup=markup
            )

    async def _agentic_resume_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle resume: callbacks — switch to a session from /sessions list.

        callback_data is attacker-controlled (any allowed user can craft a
        ``resume:<uuid>``), so every check here re-derives authority from
        ``query.from_user.id`` server-side rather than trusting the payload.
        """
        query = update.callback_query
        if query is None or not query.data:
            return
        await query.answer()

        _, session_id = query.data.split(":", 1)
        user_id = query.from_user.id
        root = self._navigation_root(context)

        from ..claude.local_sessions import (
            _SESSION_ID_RE,
            _claude_projects_dir,
            _encode_path,
            _is_within,
            _parse_session_head,
        )

        cwd: Optional[str] = None

        # 1. Sessions the bot recorded: resumable only by the user who owns them.
        storage = context.bot_data.get("storage")
        if storage is not None:
            record = await storage.sessions.get_session(session_id)
            if record is not None:
                if record.user_id != user_id:
                    logger.warning(
                        "Rejected cross-user session resume",
                        user_id=user_id,
                        owner_id=record.user_id,
                        session_id=session_id,
                    )
                    await query.edit_message_text(
                        "❌ That session belongs to another user "
                        "and cannot be resumed."
                    )
                    return
                last_used = record.last_used
                if last_used.tzinfo is None:
                    last_used = last_used.replace(tzinfo=UTC)
                if not record.is_active or (
                    datetime.now(UTC) - last_used
                    > timedelta(hours=self.settings.session_timeout_hours)
                ):
                    await query.edit_message_text(
                        "This session is archived and cannot be resumed."
                    )
                    return
                cwd = record.project_path

        # 2. Sessions found on disk have no Telegram owner (CLI, VS Code,
        #    another operator), so only admins may reach into them.
        if cwd is None:
            if not self.settings.is_admin(user_id) or not _SESSION_ID_RE.fullmatch(
                session_id
            ):
                logger.warning(
                    "Rejected local session resume for non-admin",
                    user_id=user_id,
                    session_id=session_id,
                )
                await query.edit_message_text(
                    "❌ That session is not available to you."
                )
                return

            # Encoded prefix for the scoping root — Claude encodes a cwd by
            # replacing non-alphanumerics with "-", so any project dir inside
            # the root has an encoded name starting with this prefix.
            root_prefix = _encode_path(root.resolve())

            def _find_session_cwd() -> Optional[str]:
                projects_dir = _claude_projects_dir()
                if not projects_dir.is_dir():
                    return None
                for project_dir in projects_dir.iterdir():
                    if not project_dir.is_dir():
                        continue
                    # Scope to project dirs encoded under the scoping root.
                    if not project_dir.name.startswith(root_prefix):
                        continue
                    jsonl = project_dir / f"{session_id}.jsonl"
                    if jsonl.is_file():
                        first = _parse_session_head(jsonl)
                        # A broken or cwd-less head here must not hide a
                        # readable copy in a later project directory.
                        if first and first.get("cwd"):
                            return str(first["cwd"])
                return None

            # Synchronous directory iteration + JSONL parse — offload to a
            # thread so it does not block the event loop.
            cwd = await asyncio.to_thread(_find_session_cwd)

        # 3. Fail closed: the cwd must resolve inside the root the caller is
        #    currently pinned to (the project topic's root in thread mode,
        #    otherwise the approved directory). Without this a user could jump
        #    a topic to another project's session and bind the thread state to
        #    a session ID that does not belong to it.
        if (
            not cwd
            or not _is_within(Path(cwd), root)
            or not await asyncio.to_thread(Path(cwd).is_dir)
        ):
            await query.edit_message_text(
                "❌ That session's working directory could not be confirmed "
                "inside the current project root and cannot be resumed.",
            )
            return

        router = context.bot_data.get("claude_integration")
        if isinstance(router, AgentRouter):
            try:
                await router.set_provider(
                    user_id, Path(cwd), session_provider(session_id)
                )
            except (ValueError, ClaudeProcessError) as exc:
                await query.edit_message_text(escape_html(str(exc)), parse_mode="HTML")
                return

        context.user_data.update(
            current_directory=Path(cwd), claude_session_id=session_id
        )
        context.user_data.pop("force_new_session", None)

        short_id = session_id.removeprefix(CODEX_PREFIX)[:8]
        dir_display = f" in <code>{escape_html(cwd)}</code>"

        await query.edit_message_text(
            f"Resumed session <code>{short_id}…</code>{dir_display}",
            parse_mode="HTML",
        )

        audit_logger = context.bot_data.get("audit_logger")
        if audit_logger:
            await audit_logger.log_command(
                user_id=query.from_user.id,
                command="resume",
                args=[short_id],
                success=True,
            )

"""Command handlers for bot operations."""

import asyncio
import logging
import os
import re
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import structlog
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ...agents.storage import session_provider
from ...claude.facade import ClaudeIntegration
from ...config.settings import Settings
from ...exceptions import SecurityError
from ...projects import PrivateTopicsUnavailableError, load_project_registry
from ...security.audit import AuditLogger
from ...security.secret_patterns import redact_secrets
from ...security.validators import SecurityValidator
from ...storage.models import SessionModel
from ..features.git_integration import GitError
from ..middleware.rate_limit import estimate_message_cost
from ..utils.claude_run import run_claude_for_user
from ..utils.html_format import escape_html, split_telegram_html
from ..utils.navigation import directory_button, listing_pages
from ..utils.session_control import (
    export_keyboard,
    remember_run_session,
    session_button_key,
    short_session_id,
    terminate_user_session,
)
from ..utils.upload_limits import format_file_size

logger = structlog.get_logger()


def command_tail(text: str | None, fields: int = 1) -> str:
    """Return the raw text after the command and any fixed arguments."""
    if not isinstance(text, str):
        return ""
    prefix = re.match(rf"\s*\S+(?:\s+\S+){{{fields - 1}}}(?:\r\n|\s)", text)
    return text[prefix.end() :] if prefix else ""


def _display_relative_path(current_dir: Path, settings: Settings) -> str:
    """Render *current_dir* relative to the approved root, for display only.

    ``Path.relative_to`` raises when the two are unrelated, which happens with
    a ``current_directory`` left in ``user_data`` from before APPROVED_DIRECTORY
    was changed. Every command that prints the path used to die on that
    ValueError with no reply at all, so fall back to the absolute path instead.

    HTML-escaped: every caller puts it into an HTML message, where a raw ``&``
    or ``<`` from a directory name is not valid markup.
    """
    try:
        return escape_html(str(current_dir.relative_to(settings.approved_directory)))
    except ValueError:
        return escape_html(str(current_dir))


def _is_within_root(path: Path, root: Path) -> bool:
    """Check whether path is within root directory."""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _get_thread_project_root(
    settings: Settings, context: ContextTypes.DEFAULT_TYPE
) -> Optional[Path]:
    """Get thread project root when strict thread mode is active."""
    if not settings.enable_project_threads:
        return None
    thread_context = context.user_data.get("_thread_context")
    if not thread_context:
        return None
    return Path(thread_context["project_root"]).resolve()


def _is_private_chat(update: Update) -> bool:
    """Return True when update is from a private chat."""
    chat = update.effective_chat
    return bool(chat and getattr(chat, "type", "") == "private")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start command."""
    user = update.effective_user
    settings: Settings = context.bot_data["settings"]
    audit_logger: AuditLogger = context.bot_data.get("audit_logger")
    manager = context.bot_data.get("project_threads_manager")
    sync_section = ""

    if settings.enable_project_threads and settings.project_threads_mode == "private":
        if not _is_private_chat(update):
            await update.message.reply_text(
                "🚫 <b>Private Topics Mode</b>\n\n"
                "Use this bot in a private chat and run <code>/start</code> there.",
                parse_mode="HTML",
            )
            return

    if (
        settings.enable_project_threads
        and settings.project_threads_mode == "private"
        and _is_private_chat(update)
    ):
        if manager is None:
            await update.message.reply_text(
                "❌ <b>Project thread mode is misconfigured</b>\n\n"
                "Thread manager is not initialized.",
                parse_mode="HTML",
            )
            return

        try:
            sync_result = await manager.sync_topics(
                context.bot,
                chat_id=update.effective_chat.id,
            )
            sync_section = (
                "\n\n🧵 <b>Project Topics Synced</b>\n"
                f"• Created: <b>{sync_result.created}</b>\n"
                f"• Reused: <b>{sync_result.reused}</b>\n"
                f"• Renamed: <b>{sync_result.renamed}</b>\n"
                f"• Failed: <b>{sync_result.failed}</b>\n\n"
                "Use a project topic thread to start coding."
            )
        except PrivateTopicsUnavailableError:
            await update.message.reply_text(
                manager.private_topics_unavailable_message(),
                parse_mode="HTML",
            )
            if audit_logger:
                await audit_logger.log_command(
                    user_id=user.id,
                    command="start",
                    args=[],
                    success=False,
                )
            return
        except Exception as e:
            sync_section = (
                "\n\n⚠️ <b>Topic Sync Warning</b>\n"
                f"{escape_html(str(e))}\n\n"
                "Run <code>/sync_threads</code> to retry."
            )

    welcome_message = (
        f"👋 Welcome to Claude Code Telegram Bot, {escape_html(user.first_name)}!\n\n"
        f"🤖 I help you access Claude Code remotely through Telegram.\n\n"
        f"<b>Available Commands:</b>\n"
        f"• <code>/help</code> - Show detailed help\n"
        f"• <code>/new</code> - Start a new Claude session\n"
        f"• <code>/ls</code> - List files in current directory\n"
        f"• <code>/cd &lt;dir&gt;</code> - Change directory\n"
        f"• <code>/projects</code> - Show available projects\n"
        f"• <code>/status</code> - Show session status\n"
        f"• <code>/actions</code> - Show quick actions\n"
        f"• <code>/git</code> - Git repository commands\n\n"
        f"<b>Quick Start:</b>\n"
        f"1. Use <code>/projects</code> to see available projects\n"
        f"2. Use <code>/cd &lt;project&gt;</code> to navigate to a project\n"
        f"3. Send any message to start coding with Claude!\n\n"
        f"🔒 Your access is secured and all actions are logged.\n"
        f"📊 Use <code>/status</code> to check your usage limits."
        f"{sync_section}"
    )

    # Add quick action buttons
    keyboard = [
        [
            InlineKeyboardButton(
                "📁 Show Projects", callback_data="action:show_projects"
            ),
            InlineKeyboardButton("❓ Get Help", callback_data="action:help"),
        ],
        [
            InlineKeyboardButton("🆕 New Session", callback_data="action:new_session"),
            InlineKeyboardButton("📊 Check Status", callback_data="action:status"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        welcome_message, parse_mode="HTML", reply_markup=reply_markup
    )

    # Log command
    if audit_logger:
        await audit_logger.log_command(
            user_id=user.id, command="start", args=[], success=True
        )


FULL_HELP_TEXT = (
    "🤖 <b>Claude Code Telegram Bot Help</b>\n\n"
    "<b>Navigation Commands:</b>\n"
    "• <code>/ls</code> - List files and directories\n"
    "• <code>/cd &lt;directory&gt;</code> - Change to directory\n"
    "• <code>/pwd</code> - Show current directory\n"
    "• <code>/projects</code> - Show available projects\n\n"
    "<b>Session Commands:</b>\n"
    "• <code>/new</code> - Clear context and start a fresh session\n"
    "• <code>/continue [message]</code> - Explicitly continue last session\n"
    "• <code>/end</code> - End current session and clear context\n"
    "• <code>/status</code> - Show session and usage status\n"
    "• <code>/export</code> - Export session history\n"
    "• <code>/actions</code> - Show context-aware quick actions\n"
    "• <code>/git</code> - Git repository information\n\n"
    "<b>Session Behavior:</b>\n"
    "• Sessions are automatically maintained per project directory\n"
    "• Switching directories with <code>/cd</code> resumes the session for that project\n"
    "• Use <code>/new</code> or <code>/end</code> to explicitly clear session context\n"
    "• Sessions persist across bot restarts\n\n"
    "<b>Usage Examples:</b>\n"
    "• <code>/cd myproject</code> - Enter project directory\n"
    "• <code>/ls</code> - See what's in current directory\n"
    "• <code>Create a simple Python script</code> - Ask Claude to code\n"
    "• Send a file to have Claude review it\n\n"
    "<b>File Operations:</b>\n"
    "• Send text files (.py, .js, .md, etc.) for review\n"
    "• Claude can read, modify, and create files\n"
    "• All file operations are within your approved directory\n\n"
    "<b>Security Features:</b>\n"
    "• 🔒 Path traversal protection\n"
    "• ⏱️ Rate limiting to prevent abuse\n"
    "• 📊 Usage tracking and limits\n"
    "• 🛡️ Input validation and sanitization\n\n"
    "<b>Tips:</b>\n"
    "• Use specific, clear requests for best results\n"
    "• Check <code>/status</code> to monitor your usage\n"
    "• Use quick action buttons when available\n"
    "• File uploads are automatically processed by Claude\n\n"
    "Need more help? Contact your administrator."
)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /help command."""
    await update.message.reply_text(FULL_HELP_TEXT, parse_mode="HTML")


async def sync_threads(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Synchronize project topics in the configured forum chat."""
    if update.message is None:
        return
    settings: Settings = context.bot_data["settings"]
    audit_logger: AuditLogger = context.bot_data.get("audit_logger")
    user_id = update.effective_user.id

    if not settings.enable_project_threads:
        await update.message.reply_text(
            "ℹ️ <b>Project thread mode is disabled.</b>", parse_mode="HTML"
        )
        return

    manager = context.bot_data.get("project_threads_manager")
    if not manager:
        await update.message.reply_text(
            "❌ <b>Project thread manager not initialized.</b>", parse_mode="HTML"
        )
        return

    args = command_tail(update.message.text).split()
    preview = args == ["preview"]
    if args and not preview:
        await update.message.reply_text("Usage: /sync_threads [preview]")
        return
    status_msg = await update.message.reply_text(
        (
            "🔄 <b>Preparing topic preview...</b>"
            if preview
            else "🔄 <b>Syncing project topics...</b>"
        ),
        parse_mode="HTML",
    )

    if settings.project_threads_mode == "private":
        if not _is_private_chat(update):
            await status_msg.edit_text(
                "❌ <b>Private Thread Mode</b>\n\n"
                "Run <code>/sync_threads</code> in your private chat with the bot.",
                parse_mode="HTML",
            )
            return
        target_chat_id = update.effective_chat.id
    else:
        if settings.project_threads_chat_id is None:
            await status_msg.edit_text(
                "❌ <b>Group Thread Mode Misconfigured</b>\n\n"
                "Set <code>PROJECT_THREADS_CHAT_ID</code> first.",
                parse_mode="HTML",
            )
            return
        if (
            not update.effective_chat
            or update.effective_chat.id != settings.project_threads_chat_id
        ):
            await status_msg.edit_text(
                "❌ <b>Group Thread Mode</b>\n\n"
                "Run <code>/sync_threads</code> in the configured project threads group.",
                parse_mode="HTML",
            )
            return
        target_chat_id = settings.project_threads_chat_id

    try:
        if not settings.projects_config_path:
            await status_msg.edit_text(
                "❌ <b>Project thread mode is misconfigured</b>\n\n"
                "Set <code>PROJECTS_CONFIG_PATH</code> to a valid YAML file.",
                parse_mode="HTML",
            )
            if audit_logger:
                await audit_logger.log_command(user_id, "sync_threads", [], False)
            return

        registry = load_project_registry(
            config_path=settings.projects_config_path,
            approved_directory=settings.approved_directory,
        )
        if preview:
            plan = await manager.preview_topics(target_chat_id, registry)
            lines = "\n".join(f"• {escape_html(line)}" for line in plan)
            chunks = split_telegram_html(
                "<b>Project topic preview</b>\n\n"
                + (lines or "No topic changes planned.")
                + "\n\n/sync_threads recalculates the plan using the latest registry."
            )
            await status_msg.edit_text(chunks[0], parse_mode="HTML")
            for chunk in chunks[1:]:
                await update.message.reply_text(chunk, parse_mode="HTML")
            if audit_logger:
                await audit_logger.log_command(
                    user_id, "sync_threads", ["preview"], True
                )
            return
        manager.registry = registry
        context.bot_data["project_registry"] = registry

        result = await manager.sync_topics(context.bot, chat_id=target_chat_id)
        await status_msg.edit_text(
            "✅ <b>Project topic sync complete</b>\n\n"
            f"• Created: <b>{result.created}</b>\n"
            f"• Reused: <b>{result.reused}</b>\n"
            f"• Renamed: <b>{result.renamed}</b>\n"
            f"• Reopened: <b>{result.reopened}</b>\n"
            f"• Closed: <b>{result.closed}</b>\n"
            f"• Deactivated: <b>{result.deactivated}</b>\n"
            f"• Failed: <b>{result.failed}</b>",
            parse_mode="HTML",
        )
        if audit_logger:
            await audit_logger.log_command(user_id, "sync_threads", [], True)
    except PrivateTopicsUnavailableError:
        await status_msg.edit_text(
            manager.private_topics_unavailable_message(),
            parse_mode="HTML",
        )
        if audit_logger:
            await audit_logger.log_command(user_id, "sync_threads", [], False)
    except Exception as e:
        await status_msg.edit_text(
            f"❌ <b>Project topic sync failed</b>\n\n{escape_html(str(e))}",
            parse_mode="HTML",
        )
        if audit_logger:
            await audit_logger.log_command(user_id, "sync_threads", [], False)


async def new_session(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /new command - explicitly starts a fresh session, clearing previous context."""
    settings: Settings = context.bot_data["settings"]

    # Get current directory (default to approved directory)
    current_dir = context.user_data.get(
        "current_directory", settings.approved_directory
    )
    relative_path = _display_relative_path(current_dir, settings)

    # Track what was cleared for user feedback
    old_session_id = context.user_data.get("claude_session_id")

    # Clear existing session data - this is the explicit way to reset context
    context.user_data["claude_session_id"] = None
    context.user_data["session_started"] = True
    context.user_data["force_new_session"] = True

    cleared_info = ""
    if old_session_id:
        cleared_info = (
            f"\n🗑️ Previous session <code>{old_session_id[:8]}...</code> cleared."
        )

    keyboard = [
        [
            InlineKeyboardButton(
                "📝 Start Coding", callback_data="action:start_coding"
            ),
            InlineKeyboardButton(
                "📁 Change Project", callback_data="action:show_projects"
            ),
        ],
        [
            InlineKeyboardButton(
                "📋 Quick Actions", callback_data="action:quick_actions"
            ),
            InlineKeyboardButton("❓ Help", callback_data="action:help"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        f"🆕 <b>New Claude Code Session</b>\n\n"
        f"📂 Working directory: <code>{relative_path}/</code>{cleared_info}\n\n"
        f"Context has been cleared. Send a message to start fresh, "
        f"or use the buttons below:",
        parse_mode="HTML",
        reply_markup=reply_markup,
    )


async def continue_session(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /continue command with optional prompt."""
    if update.message is None or context.user_data is None:
        return
    user_id = update.effective_user.id
    settings: Settings = context.bot_data["settings"]
    claude_integration: ClaudeIntegration = context.bot_data.get("claude_integration")
    audit_logger: AuditLogger = context.bot_data.get("audit_logger")
    rate_limiter = context.bot_data.get("rate_limiter")
    storage = context.bot_data.get("storage")

    # Parse optional prompt from command arguments
    # If no prompt provided, use a default to continue the conversation
    raw_prompt = command_tail(update.message.text)
    prompt = raw_prompt if raw_prompt.strip() else None
    default_prompt = "Please continue where we left off"

    current_dir = context.user_data.get(
        "current_directory", settings.approved_directory
    )

    try:
        if not claude_integration:
            await update.message.reply_text(
                "❌ <b>Claude Integration Not Available</b>\n\n"
                "Claude integration is not properly configured.",
                parse_mode="HTML",
            )
            return

        # Check if there's an existing session in user context
        claude_session_id = context.user_data.get("claude_session_id")
        effective_prompt = prompt or default_prompt

        if claude_session_id:
            # We have a session in context, continue it directly
            status_msg = await update.message.reply_text(
                f"🔄 <b>Continuing Session</b>\n\n"
                f"Session ID: <code>{claude_session_id[:8]}...</code>\n"
                f"Directory: <code>{_display_relative_path(current_dir, settings)}/</code>\n\n"
                f"{'Processing your message...' if prompt else 'Continuing where you left off...'}",
                parse_mode="HTML",
            )

            # Continue with the existing session
            # Use default prompt if none provided (Claude CLI requires a prompt)
            async def _run():
                return await claude_integration.run_command(
                    prompt=effective_prompt,
                    working_directory=current_dir,
                    user_id=user_id,
                    session_id=claude_session_id,
                )

        else:
            # No session in context, try to find the most recent session
            status_msg = await update.message.reply_text(
                "🔍 <b>Looking for Recent Session</b>\n\n"
                "Searching for your most recent session in this directory...",
                parse_mode="HTML",
            )

            # Use default prompt if none provided
            async def _run():
                return await claude_integration.continue_session(
                    user_id=user_id,
                    working_directory=current_dir,
                    prompt=effective_prompt,
                )

        # Route through the shared runner so this entry point holds budget and
        # persists the interaction like the plain-message path does.
        claude_response, budget_error = await run_claude_for_user(
            run=_run,
            prompt=effective_prompt,
            user_id=user_id,
            rate_limiter=rate_limiter,
            storage=storage,
            estimated_cost=estimate_message_cost(update),
        )
        if budget_error:
            await status_msg.edit_text(
                f"⏱️ {escape_html(budget_error)}", parse_mode="HTML"
            )
            return

        if claude_response:
            remember_run_session(
                context,
                claude_response,
                context.user_data.get("force_new_session", False),
            )

            # Delete status message and send response
            await status_msg.delete()

            # Format and send Claude's response
            from ..utils.formatting import FormattedMessage, ResponseFormatter

            if claude_response.is_error:
                # The run did not raise but the SDK flagged an error; show the
                # same explicit message the plain-message path does.
                from .message import _format_error_message

                formatted_messages = [
                    FormattedMessage(
                        _format_error_message(
                            claude_response.error_type or "Claude returned an error."
                        ),
                        parse_mode="HTML",
                    )
                ]
            else:
                formatter = ResponseFormatter(settings)
                # Redact secrets before the response leaves the bot — tool
                # OUTPUT (e.g. a printenv dump) can land here.
                formatted_messages = formatter.format_claude_response(
                    redact_secrets(claude_response.content or "")
                )

            # The shared sender: plain-text retry on a malformed-HTML 400 and a
            # pause between chunks, as on every other reply path.
            from .message import _send_formatted_messages

            await _send_formatted_messages(update, formatted_messages)

            # Log successful continue
            if audit_logger:
                await audit_logger.log_command(
                    user_id=user_id,
                    command="continue",
                    args=context.args or [],
                    success=not claude_response.is_error
                    and not claude_response.interrupted,
                )

        else:
            # No session found to continue
            await status_msg.edit_text(
                "❌ <b>No Session Found</b>\n\n"
                f"No recent Claude session found in this directory.\n"
                f"Directory: <code>{_display_relative_path(current_dir, settings)}/</code>\n\n"
                f"<b>What you can do:</b>\n"
                f"• Use <code>/new</code> to start a fresh session\n"
                f"• Use <code>/status</code> to check your sessions\n"
                f"• Navigate to a different directory with <code>/cd</code>",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🆕 New Session", callback_data="action:new_session"
                            ),
                            InlineKeyboardButton(
                                "📊 Status", callback_data="action:status"
                            ),
                        ]
                    ]
                ),
            )

    except Exception as e:
        error_msg = str(e)
        logger.error("Error in continue command", error=error_msg, user_id=user_id)

        # Delete status message if it exists
        try:
            if "status_msg" in locals():
                await status_msg.delete()
        except Exception:
            pass

        # Same formatter as the plain-message path: known Claude errors get an
        # actionable message, anything else a generic one — the raw exception
        # (host paths, config) stays in the log above.
        from .message import _format_error_message

        await update.message.reply_text(_format_error_message(e), parse_mode="HTML")

        # Log failed continue
        if audit_logger:
            await audit_logger.log_command(
                user_id=user_id,
                command="continue",
                args=context.args or [],
                success=False,
            )


async def list_files(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /ls command."""
    user_id = update.effective_user.id
    settings: Settings = context.bot_data["settings"]
    audit_logger: AuditLogger = context.bot_data.get("audit_logger")

    # Get current directory
    current_dir = context.user_data.get(
        "current_directory", settings.approved_directory
    )

    try:
        # List directory contents. The blocking iterdir/stat walk runs off the
        # event loop so a slow/large directory doesn't stall other updates.
        def _walk_directory() -> list[str]:
            directories: list[str] = []
            files: list[str] = []
            for item in sorted(current_dir.iterdir()):
                # Skip hidden files (starting with .)
                if item.name.startswith("."):
                    continue

                # Escape HTML special characters in filenames
                safe_name = _escape_markdown(item.name)

                if item.is_dir():
                    directories.append(f"📁 {safe_name}/")
                else:
                    # Get file size
                    try:
                        size = item.stat().st_size
                        size_str = format_file_size(size)
                        files.append(f"📄 {safe_name} ({size_str})")
                    except OSError:
                        files.append(f"📄 {safe_name}")

            # Combine directories first, then files
            return directories + files

        items = await asyncio.to_thread(_walk_directory)

        # Format response
        relative_path = _display_relative_path(current_dir, settings)
        if not items:
            items = ["<i>(empty directory)</i>"]

        # Add navigation buttons if not at root
        keyboard = []
        directory_root = (
            _get_thread_project_root(settings, context) or settings.approved_directory
        )
        if current_dir != directory_root:
            keyboard.append(
                [
                    InlineKeyboardButton("⬆️ Go Up", callback_data="cd:.."),
                    InlineKeyboardButton("🏠 Go to Root", callback_data="cd:/"),
                ]
            )

        keyboard.append(
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="action:refresh_ls"),
                InlineKeyboardButton(
                    "📁 Projects", callback_data="action:show_projects"
                ),
            ]
        )

        for page, _ in listing_pages(
            f"📂 <code>{relative_path}/</code>", [(item, None) for item in items]
        ):
            await update.message.reply_text(
                page, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(keyboard)
            )

        # Log successful command
        if audit_logger:
            await audit_logger.log_command(user_id, "ls", [], True)

    except Exception as e:
        # Details (absolute host paths in an OSError) go to the log below only.
        await update.message.reply_text(
            "❌ Error listing directory. The details have been logged."
        )

        # Log failed command
        if audit_logger:
            await audit_logger.log_command(user_id, "ls", [], False)

        logger.error("Error in list_files command", error=str(e), user_id=user_id)


async def change_directory(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /cd command."""
    user_id = update.effective_user.id
    settings: Settings = context.bot_data["settings"]
    security_validator: SecurityValidator = context.bot_data.get("security_validator")
    audit_logger: AuditLogger = context.bot_data.get("audit_logger")

    # Parse arguments
    if not context.args:
        await update.message.reply_text(
            "<b>Usage:</b> <code>/cd &lt;directory&gt;</code>\n\n"
            "<b>Examples:</b>\n"
            "• <code>/cd myproject</code> - Enter subdirectory\n"
            "• <code>/cd ..</code> - Go up one level\n"
            "• <code>/cd /</code> - Go to root of approved directory\n\n"
            "<b>Tips:</b>\n"
            "• Use <code>/ls</code> to see available directories\n"
            "• Use <code>/projects</code> to see all projects",
            parse_mode="HTML",
        )
        return

    target_path = " ".join(context.args)
    current_dir = context.user_data.get(
        "current_directory", settings.approved_directory
    )
    project_root = _get_thread_project_root(settings, context)
    directory_root = project_root or settings.approved_directory

    try:
        # Handle known navigation shortcuts first
        if target_path == "/":
            resolved_path = directory_root
        elif target_path == "..":
            resolved_path = current_dir.parent
            if not _is_within_root(resolved_path, directory_root):
                resolved_path = directory_root
        else:
            # Validate path using security validator
            if security_validator:
                valid, resolved_path, error = security_validator.validate_path(
                    target_path, current_dir
                )

                if not valid:
                    await update.message.reply_text(
                        f"❌ <b>Access Denied</b>\n\n{escape_html(error)}",
                        parse_mode="HTML",
                    )

                    # Log security violation
                    if audit_logger:
                        await audit_logger.log_security_violation(
                            user_id=user_id,
                            violation_type="path_traversal_attempt",
                            details=f"Attempted path: {target_path}",
                            severity="medium",
                        )
                    return
            else:
                # DI is expected to always supply the validator; if it ever does
                # not, fall back to an explicit boundary check rather than
                # silently allowing an unchecked path out of the approved root.
                resolved_path = (current_dir / target_path).resolve()
                if not _is_within_root(resolved_path, directory_root):
                    await update.message.reply_text(
                        "❌ <b>Access Denied</b>\n\n"
                        "Path is outside the approved directory.",
                        parse_mode="HTML",
                    )
                    if audit_logger:
                        await audit_logger.log_security_violation(
                            user_id=user_id,
                            violation_type="path_traversal_attempt",
                            details=f"Attempted path: {target_path}",
                            severity="medium",
                        )
                    return

        if project_root and not _is_within_root(resolved_path, project_root):
            await update.message.reply_text(
                "❌ <b>Access Denied</b>\n\n"
                "In thread mode, navigation is limited to the current project root.",
                parse_mode="HTML",
            )
            return

        # Check if directory exists and is actually a directory. The stats run
        # off the event loop (slow/networked FS), like the /ls walk.
        path_exists, path_is_dir = await asyncio.to_thread(
            lambda: (resolved_path.exists(), resolved_path.is_dir())
        )
        if not path_exists:
            await update.message.reply_text(
                f"❌ <b>Directory Not Found</b>\n\n"
                f"<code>{escape_html(target_path)}</code> does not exist.",
                parse_mode="HTML",
            )
            return

        if not path_is_dir:
            await update.message.reply_text(
                f"❌ <b>Not a Directory</b>\n\n"
                f"<code>{escape_html(target_path)}</code> is not a directory.",
                parse_mode="HTML",
            )
            return

        # Look up existing session for the new directory instead of clearing
        claude_integration: ClaudeIntegration = context.bot_data.get(
            "claude_integration"
        )
        resumed_session_info = ""
        session_id = None
        if claude_integration:
            existing_session = await claude_integration.find_resumable_session(
                user_id, resolved_path
            )
            if existing_session:
                session_id = existing_session.session_id
                resumed_session_info = (
                    f"\n🔄 Resumed session <code>{existing_session.session_id[:8]}...</code> "
                    f"({existing_session.message_count} messages)"
                )
            else:
                # No session for this directory - clear the current one
                resumed_session_info = (
                    "\n🆕 No existing session. Send a message to start a new one."
                )

        context.user_data.update(
            current_directory=resolved_path, claude_session_id=session_id
        )
        # Send confirmation
        # The directory is already switched above, so a display failure must
        # not turn into an error reply: ``..`` keeps an unresolved
        # ``current_dir`` that can pass the resolved boundary check yet not be
        # lexically under the root. Fall back to the absolute path, as
        # ``_display_relative_path`` does.
        relative_base = project_root or settings.approved_directory
        try:
            relative_path = resolved_path.relative_to(relative_base)
            relative_display = "/" if str(relative_path) == "." else f"{relative_path}/"
        except ValueError:
            relative_display = f"{resolved_path}/"
        await update.message.reply_text(
            f"✅ <b>Directory Changed</b>\n\n"
            f"📂 Current directory: <code>{escape_html(relative_display)}</code>"
            f"{resumed_session_info}",
            parse_mode="HTML",
        )

        # Log successful command
        if audit_logger:
            await audit_logger.log_command(user_id, "cd", [target_path], True)

    except Exception as e:
        # Details (absolute host paths in an OSError) go to the log below only.
        await update.message.reply_text(
            "❌ <b>Error changing directory</b>\n\n"
            "An error occurred while changing directory. "
            "The details have been logged.",
            parse_mode="HTML",
        )

        # Log failed command
        if audit_logger:
            await audit_logger.log_command(user_id, "cd", [target_path], False)

        logger.error("Error in change_directory command", error=str(e), user_id=user_id)


async def print_working_directory(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle /pwd command."""
    settings: Settings = context.bot_data["settings"]
    current_dir = context.user_data.get(
        "current_directory", settings.approved_directory
    )

    relative_path = _display_relative_path(current_dir, settings)
    absolute_path = escape_html(str(current_dir))

    # Add quick navigation buttons
    keyboard = [
        [
            InlineKeyboardButton("📁 List Files", callback_data="action:ls"),
            InlineKeyboardButton("📋 Projects", callback_data="action:show_projects"),
        ]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        f"📍 <b>Current Directory</b>\n\n"
        f"Relative: <code>{relative_path}/</code>\n"
        f"Absolute: <code>{absolute_path}</code>",
        parse_mode="HTML",
        reply_markup=reply_markup,
    )


async def show_projects(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /projects command."""
    settings: Settings = context.bot_data["settings"]

    try:
        if settings.enable_project_threads:
            registry = context.bot_data.get("project_registry")
            manager = context.bot_data.get("project_threads_manager")
            if manager and getattr(manager, "registry", None):
                registry = manager.registry
            if not registry:
                await update.message.reply_text(
                    "❌ <b>Project registry is not initialized.</b>",
                    parse_mode="HTML",
                )
                return

            projects = registry.list_enabled()
            if not projects:
                await update.message.reply_text(
                    "📁 <b>No Projects Found</b>\n\n"
                    "No enabled projects found in projects config.",
                    parse_mode="HTML",
                )
                return

            project_list = "\n".join(
                [
                    f"• <b>{escape_html(p.name)}</b> "
                    f"(<code>{escape_html(p.slug)}</code>) "
                    f"→ <code>{escape_html(str(p.relative_path))}</code>"
                    for p in projects
                ]
            )

            for page in split_telegram_html(
                f"📁 <b>Configured Projects</b>\n\n{project_list}"
            ):
                await update.message.reply_text(page, parse_mode="HTML")
            return

        # Get directories in approved directory (these are "projects"). The
        # blocking iterdir walk runs off the event loop.
        def _list_projects() -> list[str]:
            return [
                item.name
                for item in sorted(settings.approved_directory.iterdir())
                if item.is_dir() and not item.name.startswith(".")
            ]

        projects = await asyncio.to_thread(_list_projects)

        if not projects:
            await update.message.reply_text(
                "📁 <b>No Projects Found</b>\n\n"
                "No subdirectories found in your approved directory.\n"
                "Create some directories to organize your projects!",
                parse_mode="HTML",
            )
            return

        rows = [
            (
                f"• <code>{escape_html(project)}/</code>",
                directory_button(project, f"📁 {project}"),
            )
            for project in projects
        ]
        controls = [
            InlineKeyboardButton("🏠 Go to Root", callback_data="cd:/"),
            InlineKeyboardButton("🔄 Refresh", callback_data="action:show_projects"),
        ]
        for page, markup in listing_pages(
            "📁 <b>Available Projects</b>", rows, columns=2, controls=controls
        ):
            await update.message.reply_text(
                page, parse_mode="HTML", reply_markup=markup
            )

    except Exception as e:
        await update.message.reply_text(
            "❌ Error loading projects. The details have been logged."
        )
        logger.error("Error in show_projects command", error=str(e))


async def session_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /status command."""
    user_id = update.effective_user.id
    settings: Settings = context.bot_data["settings"]

    # Get session info
    claude_session_id = context.user_data.get("claude_session_id")
    current_dir = context.user_data.get(
        "current_directory", settings.approved_directory
    )
    relative_path = _display_relative_path(current_dir, settings)

    # Get rate limiter info if available
    rate_limiter = context.bot_data.get("rate_limiter")
    usage_info = ""
    if rate_limiter:
        try:
            user_status = rate_limiter.get_user_status(user_id)
            cost_usage = user_status.get("cost_usage", {})
            current_cost = cost_usage.get("current", 0.0)
            cost_limit = cost_usage.get("limit", settings.claude_max_cost_per_user)
            cost_percentage = (current_cost / cost_limit) * 100 if cost_limit > 0 else 0

            usage_info = f"💰 Usage: ${current_cost:.2f} / ${cost_limit:.2f} ({cost_percentage:.0f}%)\n"
        except Exception:
            usage_info = "💰 Usage: <i>Unable to retrieve</i>\n"

    # Check if there's a resumable session from the database
    resumable_info = ""
    if not claude_session_id:
        claude_integration: ClaudeIntegration = context.bot_data.get(
            "claude_integration"
        )
        if claude_integration:
            existing = await claude_integration.find_resumable_session(
                user_id, current_dir
            )
            if existing:
                resumable_info = (
                    f"🔄 Resumable: <code>{escape_html(short_session_id(existing.session_id))}...</code> "
                    f"({existing.message_count} msgs)"
                )

    # Format status message
    status_lines = [
        "📊 <b>Session Status</b>",
        "",
        f"📂 Directory: <code>{relative_path}/</code>",
        f"🤖 {session_provider(claude_session_id or '').title()} Session: "
        f"{'✅ Active' if claude_session_id else '❌ None'}",
        usage_info.rstrip(),
        f"🕐 Last Update: {update.message.date.strftime('%H:%M:%S UTC')}",
    ]

    if claude_session_id:
        status_lines.append(
            f"🆔 Session ID: <code>{escape_html(short_session_id(claude_session_id))}...</code>"
        )
    elif resumable_info:
        status_lines.append(resumable_info)
        status_lines.append("💡 Session will auto-resume on your next message")

    # Add action buttons
    keyboard = []
    if claude_session_id:
        keyboard.append(
            [
                InlineKeyboardButton("🔄 Continue", callback_data="action:continue"),
                InlineKeyboardButton(
                    "🆕 New Session", callback_data="action:new_session"
                ),
            ]
        )
    else:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "🆕 Start Session", callback_data="action:new_session"
                )
            ]
        )

    controls = [
        InlineKeyboardButton("🔄 Refresh", callback_data="action:refresh_status")
    ]
    if claude_session_id:
        controls.insert(
            0,
            InlineKeyboardButton(
                "📤 Export",
                callback_data=f"action:export:{session_button_key(claude_session_id)}",
            ),
        )
    keyboard.append(controls)

    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        "\n".join(status_lines), parse_mode="HTML", reply_markup=reply_markup
    )


async def export_session(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /export command."""
    features = context.bot_data.get("features")

    # Check if session export is available
    session_exporter = features.get_session_export() if features else None

    if not session_exporter:
        await update.message.reply_text(
            "📤 <b>Export Session</b>\n\n"
            "Session export functionality is not available.\n\n"
            "<b>Planned features:</b>\n"
            "• Export conversation history\n"
            "• Save session state\n"
            "• Share conversations\n"
            "• Create session backups",
            parse_mode="HTML",
        )
        return

    # Get current session
    claude_session_id = context.user_data.get("claude_session_id")

    if not claude_session_id:
        await update.message.reply_text(
            "❌ <b>No Active Session</b>\n\n"
            "There's no active Claude session to export.\n\n"
            "<b>What you can do:</b>\n"
            "• Start a new session with <code>/new</code>\n"
            "• Continue an existing session with <code>/continue</code>\n"
            "• Check your status with <code>/status</code>",
            parse_mode="HTML",
        )
        return

    # Create export format selection keyboard
    await update.message.reply_text(
        "📤 <b>Export Session</b>\n\n"
        f"Ready to export session: <code>{escape_html(short_session_id(claude_session_id))}...</code>\n\n"
        "<b>Choose export format:</b>",
        parse_mode="HTML",
        reply_markup=export_keyboard(claude_session_id),
    )


async def end_session(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /end command to terminate the current session."""
    user_id = update.effective_user.id
    settings: Settings = context.bot_data["settings"]

    # Check if there's an active session
    claude_session_id = context.user_data.get("claude_session_id")

    if not claude_session_id:
        await update.message.reply_text(
            "ℹ️ <b>No Active Session</b>\n\n"
            "There's no active Claude session to end.\n\n"
            "<b>What you can do:</b>\n"
            "• Use <code>/new</code> to start a new session\n"
            "• Use <code>/status</code> to check your session status\n"
            "• Send any message to start a conversation",
            parse_mode="HTML",
        )
        return

    # Get current directory for display
    current_dir = context.user_data.get(
        "current_directory", settings.approved_directory
    )
    relative_path = _display_relative_path(current_dir, settings)

    # Deactivate the persisted session and clear the Telegram context, so the
    # next message does not auto-resume the just-ended session and /sessions
    # stops listing it as active.
    await terminate_user_session(context, user_id)

    # Create quick action buttons
    keyboard = [
        [
            InlineKeyboardButton("🆕 New Session", callback_data="action:new_session"),
            InlineKeyboardButton(
                "📁 Change Project", callback_data="action:show_projects"
            ),
        ],
        [
            InlineKeyboardButton("📊 Status", callback_data="action:status"),
            InlineKeyboardButton("❓ Help", callback_data="action:help"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        "✅ <b>Session Ended</b>\n\n"
        f"Your Claude session has been terminated.\n\n"
        f"<b>Current Status:</b>\n"
        f"• Directory: <code>{relative_path}/</code>\n"
        f"• Session: None\n"
        f"• Ready for new commands\n\n"
        f"<b>Next Steps:</b>\n"
        f"• Start a new session with <code>/new</code>\n"
        f"• Check status with <code>/status</code>\n"
        f"• Send any message to begin a new conversation",
        parse_mode="HTML",
        reply_markup=reply_markup,
    )

    logger.info("Session ended by user", user_id=user_id, session_id=claude_session_id)


async def quick_actions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /actions command to show quick actions."""
    if context.user_data is None:
        return
    user_id = update.effective_user.id
    settings: Settings = context.bot_data["settings"]
    features = context.bot_data.get("features")

    if not features or not features.is_enabled("quick_actions"):
        await update.message.reply_text(
            "❌ <b>Quick Actions Disabled</b>\n\n"
            "Quick actions feature is not enabled.\n"
            "Contact your administrator to enable this feature.",
            parse_mode="HTML",
        )
        return

    # Get current directory
    current_dir = context.user_data.get(
        "current_directory", settings.approved_directory
    )

    try:
        quick_action_manager = features.get_quick_actions()
        if not quick_action_manager:
            await update.message.reply_text(
                "❌ <b>Quick Actions Unavailable</b>\n\n"
                "Quick actions service is not available.",
                parse_mode="HTML",
            )
            return

        # Get context-aware actions
        now = datetime.now(timezone.utc)
        session_id = context.user_data.get("claude_session_id")
        storage = context.bot_data.get("storage")
        history = []
        if session_id and storage:
            session = await storage.sessions.get_session(session_id)
            if session and session.user_id == user_id:
                messages = await storage.messages.get_session_messages(
                    session_id, limit=10
                )
                history = [
                    {"content": text}
                    for row in reversed(messages)
                    for text in (row.prompt, row.response)
                    if text
                ]
        actions = await quick_action_manager.get_suggestions(
            session=SessionModel(
                session_id="",  # ephemeral session for quick actions context
                user_id=user_id,
                project_path=str(current_dir),
                created_at=now,
                last_used=now,
            ),
            recent_messages=history,
        )

        if not actions:
            await update.message.reply_text(
                "🤖 <b>No Actions Available</b>\n\n"
                "No quick actions are available for the current context.\n\n"
                "<b>Try:</b>\n"
                "• Navigating to a project directory with <code>/cd</code>\n"
                "• Creating some code files\n"
                "• Starting a Claude session with <code>/new</code>",
                parse_mode="HTML",
            )
            return

        # Create inline keyboard
        keyboard = quick_action_manager.create_inline_keyboard(actions, columns=2)

        relative_path = _display_relative_path(current_dir, settings)
        await update.message.reply_text(
            f"⚡ <b>Quick Actions</b>\n\n"
            f"📂 Context: <code>{relative_path}/</code>\n\n"
            f"Select an action to execute:",
            parse_mode="HTML",
            reply_markup=keyboard,
        )

    except Exception as e:
        await update.message.reply_text(
            "❌ <b>Error Loading Actions</b>\n\n"
            "An error occurred while loading quick actions. "
            "The details have been logged.",
            parse_mode="HTML",
        )
        logger.error("Error in quick_actions command", error=str(e), user_id=user_id)


async def git_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /git command to show git repository information."""
    user_id = update.effective_user.id
    settings: Settings = context.bot_data["settings"]
    features = context.bot_data.get("features")

    if not features or not features.is_enabled("git"):
        await update.message.reply_text(
            "❌ <b>Git Integration Disabled</b>\n\n"
            "Git integration feature is not enabled.\n"
            "Contact your administrator to enable this feature.",
            parse_mode="HTML",
        )
        return

    # Get current directory
    current_dir = context.user_data.get(
        "current_directory", settings.approved_directory
    )

    try:
        git_integration = features.get_git_integration()
        if not git_integration:
            await update.message.reply_text(
                "❌ <b>Git Integration Unavailable</b>\n\n"
                "Git integration service is not available.",
                parse_mode="HTML",
            )
            return

        # Git also recognizes subdirectories, worktrees and submodules.
        try:
            root, _ = await git_integration.execute_git_command(
                ["git", "rev-parse", "--show-toplevel"], current_dir
            )
            is_git_repo = bool(root.strip()) and Path(
                root.strip()
            ).resolve().is_relative_to(settings.approved_directory.resolve())
        except GitError:
            is_git_repo = False
        if not is_git_repo:
            await update.message.reply_text(
                f"📂 <b>Not a Git Repository</b>\n\n"
                f"Current directory <code>{_display_relative_path(current_dir, settings)}/</code> is not a git repository.\n\n"
                f"<b>Options:</b>\n"
                f"• Navigate to a git repository with <code>/cd</code>\n"
                f"• Initialize a new repository (ask Claude to help)\n"
                f"• Clone an existing repository (ask Claude to help)",
                parse_mode="HTML",
            )
            return

        # Get git status
        git_status = await git_integration.get_status(current_dir)

        # Format status message
        relative_path = _display_relative_path(current_dir, settings)
        status_message = "🔗 <b>Git Repository Status</b>\n\n"
        status_message += f"📂 Directory: <code>{relative_path}/</code>\n"
        status_message += f"🌿 Branch: <code>{escape_html(git_status.branch)}</code>\n"

        if git_status.ahead > 0:
            status_message += f"⬆️ Ahead: {git_status.ahead} commits\n"
        if git_status.behind > 0:
            status_message += f"⬇️ Behind: {git_status.behind} commits\n"

        # Show file changes
        if not git_status.is_clean:
            status_message += "\n<b>Changes:</b>\n"
            if git_status.modified:
                status_message += f"📝 Modified: {len(git_status.modified)} files\n"
            if git_status.added:
                status_message += f"➕ Added: {len(git_status.added)} files\n"
            if git_status.deleted:
                status_message += f"➖ Deleted: {len(git_status.deleted)} files\n"
            if git_status.untracked:
                status_message += f"❓ Untracked: {len(git_status.untracked)} files\n"
        else:
            status_message += "\n✅ Working directory clean\n"

        # Create action buttons
        keyboard = [
            [
                InlineKeyboardButton("📊 Show Diff", callback_data="git:diff"),
                InlineKeyboardButton("📜 Show Log", callback_data="git:log"),
            ],
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="git:status"),
                InlineKeyboardButton("📁 Files", callback_data="action:ls"),
            ],
        ]

        reply_markup = InlineKeyboardMarkup(keyboard)

        await update.message.reply_text(
            status_message, parse_mode="HTML", reply_markup=reply_markup
        )

    except Exception as e:
        # GitError/SecurityError carry git_integration's own messages (git's
        # stderr, the reason a command was refused); anything else stays in
        # the log.
        if isinstance(e, (GitError, SecurityError)):
            detail = escape_html(str(e))
        else:
            detail = "An error occurred while reading the repository."
        await update.message.reply_text(
            f"❌ <b>Git Error</b>\n\n{detail}",
            parse_mode="HTML",
        )
        logger.error("Error in git_command", error=str(e), user_id=user_id)


async def restart_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /restart command - gracefully restart the bot process.

    Sends a confirmation message then triggers SIGTERM so systemd
    (or any process manager with restart-on-exit) brings the bot back up.

    Auth: the auth middleware (group -2) gates authentication, but restart is
    a privileged DoS lever, so it is additionally restricted to admins
    (ADMIN_USERS, falling back to ALLOWED_USERS) via ``Settings.is_admin``.
    """
    settings: Settings = context.bot_data["settings"]
    audit_logger: AuditLogger = context.bot_data.get("audit_logger")
    user_id = update.effective_user.id

    if not settings.is_admin(user_id):
        await update.message.reply_text(
            "🔒 <b>Admin only</b>\n\nThis command is restricted to administrators.",
            parse_mode="HTML",
        )
        if audit_logger:
            await audit_logger.log_security_violation(
                user_id=user_id,
                violation_type="unauthorized_admin_command",
                details="/restart denied (not an admin)",
                severity="medium",
            )
        logger.warning("Unauthorized /restart attempt", user_id=user_id)
        return

    await update.message.reply_text(
        "🔄 <b>Restarting bot…</b>\n\nBack shortly.",
        parse_mode="HTML",
    )

    if audit_logger:
        await audit_logger.log_command(user_id, "restart", [], True)

    logger.info("Restart requested via /restart command", user_id=user_id)

    # Flag the intent explicitly. main.py reads this flag to exit NON-ZERO so
    # the process manager relaunches the bot: on the documented Windows
    # deployment that is the Scheduled Task's restart-on-failure, on Linux any
    # restart-on-exit manager. Deriving the intent from the signal number does
    # not work portably -- SIGBREAK exists only on Windows, so on Linux the
    # SIGTERM below is indistinguishable from a clean stop and the bot would
    # exit 0 and stay down.
    context.bot_data["restart_requested"] = True

    # The signal triggers main.py's graceful-shutdown handler.
    #
    # On Windows, Python only honours SIGTERM as an alias for ``terminate()``
    # and does not invoke the Python-level signal handler installed via
    # signal.signal(). To still get the same graceful path, we use SIGBREAK
    # (CTRL_BREAK_EVENT) on Windows, which is handled by main.py's handler chain.
    try:
        if sys.platform == "win32":
            sig = getattr(signal, "SIGBREAK", signal.SIGTERM)
        else:
            sig = signal.SIGTERM
        os.kill(os.getpid(), sig)
    except Exception as kill_err:  # pragma: no cover - best-effort fallback
        logger.warning(
            "Graceful shutdown signal failed; exiting hard for relaunch",
            error=str(kill_err),
        )
        # Non-zero so restart-on-failure relaunches rather than treating the
        # /restart as a clean stop.
        try:
            logging.shutdown()
            for stream in (sys.stdout, sys.stderr):
                if stream is not None:
                    stream.flush()
        finally:
            os._exit(1)


def _escape_markdown(text: str) -> str:
    """Escape HTML-special characters in text for Telegram.

    Legacy name kept for compatibility with callers; actually escapes HTML.
    """
    return escape_html(text)

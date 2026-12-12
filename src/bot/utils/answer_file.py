"""Short-lived downloads of answers already generated for a user."""

import time
from io import BytesIO
from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ...security.secret_patterns import redact_secrets
from .formatting import FormattedMessage


def answer_file_markup(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    thread_id: int | None,
    content: str,
    min_chars: int = 2800,
) -> InlineKeyboardMarkup | None:
    if len(content) < min_chars or context.user_data is None:
        return None
    content = redact_secrets(content)
    if len(content.encode("utf-8")) > 2 * 1024 * 1024:
        return None
    files = context.user_data.setdefault("answer_files", {})
    while len(files) >= 4:
        files.pop(next(iter(files)))
    token = uuid4().hex[:20]
    files[token] = (time.monotonic() + 1800, chat_id, thread_id, content)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Download full answer", callback_data=f"answer_file:{token}"
                )
            ]
        ]
    )


def add_answer_file(
    context: ContextTypes.DEFAULT_TYPE,
    update: Update,
    messages: list[FormattedMessage],
    content: str,
) -> None:
    if messages and update.message:
        messages[-1].file_markup = answer_file_markup(
            context, update.message.chat_id, update.message.message_thread_id, content
        )


async def send_answer_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data or context.user_data is None:
        return
    token = query.data.partition(":")[2]
    answer = context.user_data.get("answer_files", {}).get(token)
    message = update.effective_message
    if not answer or not message:
        await query.answer("This download has expired.", show_alert=True)
        return
    expires, chat_id, thread_id, content = answer
    if (
        expires < time.monotonic()
        or message.chat_id != chat_id
        or getattr(message, "message_thread_id", None) != thread_id
    ):
        await query.answer("This download has expired.", show_alert=True)
        return
    await query.answer()
    await message.reply_document(
        document=BytesIO(content.encode("utf-8")), filename="answer.md"
    )

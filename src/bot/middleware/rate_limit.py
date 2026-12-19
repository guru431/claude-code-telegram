"""Rate limiting middleware for Telegram bot."""

import re
from typing import Any, Callable, Dict

import structlog

logger = structlog.get_logger()

# Words that mark a prompt as a heavier run. Anchored at the start of a word
# only: "tests" and "created" still count, but "latest", "protest" and
# "recreate" no longer raise the estimate of an ordinary message.
_COMPLEX_KEYWORDS = re.compile(
    r"\b(?:analyze|generate|create|build|compile|test|debug|refactor|optimize|explain)"
)


async def rate_limit_middleware(
    handler: Callable, event: Any, data: Dict[str, Any]
) -> Any:
    """Throttle requests before processing messages.

    This middleware handles **request throttling only** — it consumes one
    token from the user's bucket per update. Commands, callbacks and prompts
    share that bucket.

    The cost budget is spent by the Claude run itself, which takes an explicit
    hold via ``RateLimiter.reserve_cost`` and must release it in a ``finally``
    via ``RateLimiter.settle_reservation``.

    This middleware:
    1. Checks request rate limits
    2. Checks (without charging) that the projected cost still fits the budget
    3. Logs rate limit violations
    4. Provides helpful error messages
    """
    # Stop button callbacks must pass through without consuming tokens/cost so
    # an in-progress run can always be interrupted (auth is already applied
    # upstream at group -2).
    if (
        event.callback_query
        and event.callback_query.data
        and event.callback_query.data.startswith(("stop:", "agent_decision:"))
    ):
        return await handler(event, data)

    processor = data.get("update_processor")
    message = event.effective_message
    reply = getattr(message, "reply_to_message", None) if message else None
    if (
        processor is not None
        and reply
        and event.effective_user
        and processor.priority_replies.get((message.chat_id, reply.message_id))
        == event.effective_user.id
    ):
        return await handler(event, data)

    user_id = event.effective_user.id if event.effective_user else None
    username = (
        getattr(event.effective_user, "username", None)
        if event.effective_user
        else None
    )

    if not user_id:
        # Same fail-closed policy as security and auth middleware.
        logger.warning("No user information in update")
        return

    # Get dependencies from context
    rate_limiter = data.get("rate_limiter")
    audit_logger = data.get("audit_logger")

    if not rate_limiter:
        logger.error("Rate limiter not available in middleware context")
        # Don't block on missing rate limiter - this could be a config issue
        return await handler(event, data)

    allowed, message = await rate_limiter.check_rate_limit(user_id=user_id, tokens=1)

    if not allowed:
        logger.warning(
            "Rate limit exceeded",
            user_id=user_id,
            username=username,
            message=message,
        )

        if audit_logger:
            status = rate_limiter.get_user_status(user_id)
            limit_type = "request"
            bucket = status["request_bucket"]
            current_usage = float(bucket["capacity"]) - float(bucket["tokens"])
            limit_value = float(bucket["capacity"])
            await audit_logger.log_rate_limit_exceeded(
                user_id=user_id,
                limit_type=limit_type,
                current_usage=current_usage,
                limit_value=limit_value,
            )

        # Send user-friendly rate limit message
        if event.effective_message:
            await event.effective_message.reply_text(f"⏱️ {message}")
        return  # Stop processing

    # Rate limit check passed
    logger.debug(
        "Rate limit check passed",
        user_id=user_id,
        username=username,
    )

    # Continue to handler
    return await handler(event, data)


def estimate_message_cost(event: Any) -> float:
    """Estimate the cost of processing a message.

    Used as a *projected* spend for the budget headroom check and as the
    initial hold amount when a Claude run reserves budget. It is never
    charged on its own.

    This is a simple heuristic - in practice, you'd want more
    sophisticated cost estimation based on:
    - Message type (text, file, command)
    - Content complexity
    - Expected Claude usage
    """
    # A callback's effective_message is the bot's own message (often a long
    # Claude reply), not user input; sizing from it could refuse a free button
    # on a low budget. Callbacks that run Claude size their own hold from the
    # prompt via estimate_prompt_cost.
    if getattr(event, "callback_query", None):
        return estimate_prompt_cost("")

    message = event.effective_message
    message_text = (message.text or "") if message else ""

    if message and message.document:
        # Telegram may omit the file size. Reserve the base amount in that case.
        return 0.005 + (message.document.file_size or 0) / 1024 * 0.0001

    if message and message.photo:
        return 0.01 + len(message_text) * 0.0001 + 0.05

    return estimate_prompt_cost(message_text)


def estimate_prompt_cost(prompt: str) -> float:
    """Estimate the cost of one Claude run over *prompt*.

    Split out of ``estimate_message_cost`` so entry points that have a prompt
    but no Update (inline-button callbacks: continue, quick action, follow-up)
    size their budget hold the same way a typed message does.
    """
    # Base cost for any message
    base_cost = 0.01

    # Additional cost based on message length
    length_cost = len(prompt) * 0.0001

    if prompt.startswith("/"):
        # Commands cost more
        return base_cost + length_cost + 0.02

    # Check for complex operations keywords
    if _COMPLEX_KEYWORDS.search(prompt.lower()):
        return base_cost + length_cost + 0.03

    return base_cost + length_cost

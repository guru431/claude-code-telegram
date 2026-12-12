"""Concrete event types for the event bus."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from weakref import WeakKeyDictionary

from .bus import Event, EventBus

MAX_WEBHOOK_ATTEMPTS = 3
_webhook_inflight: WeakKeyDictionary[EventBus, set[str]] = WeakKeyDictionary()


def webhook_inflight(bus: EventBus) -> set[str]:
    """Deliveries currently queued or executing on this process's event bus."""
    return _webhook_inflight.setdefault(bus, set())


@dataclass
class WebhookEvent(Event):
    """An external webhook delivery (GitHub, Notion, etc.)."""

    provider: str = ""
    event_type_name: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    delivery_id: str = ""
    # Replay claims reserve an attempt before publishing, including crashes
    # that never reach the handler's failure checkpoint.
    attempt_recorded: bool = False
    attempt_stamp: Optional[str] = None
    source: str = "webhook"


@dataclass
class ScheduledEvent(Event):
    """A cron/scheduled trigger."""

    job_id: str = ""
    job_name: str = ""
    prompt: str = ""
    working_directory: Path = field(default_factory=lambda: Path("."))
    target_chat_ids: List[int] = field(default_factory=list)
    skill_name: Optional[str] = None
    source: str = "scheduler"


@dataclass
class AgentResponseEvent(Event):
    """An agent has produced a response to deliver."""

    chat_id: int = 0
    text: str = ""
    # Always HTML: AgentHandler converts Claude's markdown to Telegram HTML
    # before publishing, so the split logic can always rebalance HTML tags.
    parse_mode: str = "HTML"
    reply_to_message_id: Optional[int] = None
    source: str = "agent"
    originating_event_id: Optional[str] = None

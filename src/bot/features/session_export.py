"""Session export functionality for exporting chat history in various formats."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from src.agents.storage import CODEX_PREFIX, session_provider
from src.storage.facade import Storage
from src.utils.constants import MAX_SESSION_LENGTH


def _iso(value: Any) -> str | None:
    """Best-effort ISO-8601 string for a datetime or pre-formatted value."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    # Already a string (or other primitive) — return as-is.
    return str(value)


class ExportFormat(Enum):
    """Supported export formats."""

    MARKDOWN = "markdown"
    JSON = "json"
    HTML = "html"


@dataclass
class ExportedSession:
    """Exported session data."""

    format: ExportFormat
    content: str
    filename: str
    mime_type: str
    size_bytes: int
    created_at: datetime
    truncated: bool = False


class SessionExporter:
    """Handles exporting chat sessions in various formats."""

    def __init__(self, storage: Storage):
        """Initialize exporter with storage dependency.

        Args:
            storage: Storage facade for session data access
        """
        self.storage = storage

    async def export_session(
        self,
        user_id: int,
        session_id: str,
        format: ExportFormat = ExportFormat.MARKDOWN,
    ) -> ExportedSession:
        """Export a session in the specified format.

        Args:
            user_id: User ID
            session_id: Session ID to export
            format: Export format (markdown, json, html)

        Returns:
            ExportedSession with exported content

        Raises:
            ValueError: If session not found or invalid format
        """
        # Get session data. The storage facade exposes repositories; the
        # session lookup is keyed by session_id only, so we verify ownership
        # explicitly afterwards.
        session_model = await self.storage.sessions.get_session(session_id)
        if not session_model:
            raise ValueError(f"Session {session_id} not found")
        if session_model.user_id != user_id:
            raise ValueError(f"Session {session_id} not found")

        # Get session messages (each row holds a user prompt + Claude response).
        message_models = await self.storage.messages.get_session_messages(
            session_id, limit=MAX_SESSION_LENGTH + 1
        )
        truncated = len(message_models) > MAX_SESSION_LENGTH
        message_models = message_models[:MAX_SESSION_LENGTH]

        # Normalise storage models into the dict shape the formatters expect.
        # Messages are stored newest-first; reverse to chronological order and
        # expand each row into a user turn followed by a Claude turn.
        session = {
            "id": session_model.session_id,
            "user_id": session_model.user_id,
            "created_at": session_model.created_at,
            "updated_at": session_model.last_used,
            "turn_count": len(message_models),
            "truncated": truncated,
            "provider": session_provider(session_id),
        }
        messages: list[dict[str, Any]] = []
        for msg in reversed(message_models):
            messages.append(
                {
                    "id": msg.message_id,
                    "role": "user",
                    "content": msg.prompt or "",
                    "created_at": msg.timestamp,
                }
            )
            if msg.response:
                messages.append(
                    {
                        "id": msg.message_id,
                        "role": "assistant",
                        "content": msg.response,
                        "created_at": msg.timestamp,
                        "provider": getattr(msg, "provider", None)
                        or session_provider(session_id),
                    }
                )
        session["message_count"] = len(messages)

        # Export based on format
        if format == ExportFormat.MARKDOWN:
            content = await self._export_markdown(session, messages)
            mime_type = "text/markdown"
            extension = "md"
        elif format == ExportFormat.JSON:
            content = await self._export_json(session, messages)
            mime_type = "application/json"
            extension = "json"
        elif format == ExportFormat.HTML:
            content = await self._export_html(session, messages)
            mime_type = "text/html"
            extension = "html"
        else:
            raise ValueError(f"Unsupported export format: {format}")

        # Create filename. Like the HTML title, the id may hold arbitrary
        # characters (legacy data, manual edits): keep only filename-safe ones.
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        safe_id = (
            re.sub(r"[^A-Za-z0-9_-]", "", session_id.removeprefix(CODEX_PREFIX)[:8])
            or "unknown"
        )
        filename = f"session_{safe_id}_{timestamp}.{extension}"

        return ExportedSession(
            format=format,
            content=content,
            filename=filename,
            mime_type=mime_type,
            size_bytes=len(content.encode()),
            created_at=datetime.now(UTC),
            truncated=truncated,
        )

    async def _export_markdown(self, session: dict, messages: list) -> str:
        """Export session as Markdown.

        Args:
            session: Session metadata
            messages: List of messages

        Returns:
            Markdown formatted content
        """
        lines = []

        # Header
        lines.append(
            f"# {'Codex' if session.get('provider') == 'codex' else 'Claude Code'} Session Export"
        )
        lines.append(f"\n**Session ID:** `{session['id']}`")
        lines.append(f"**Created:** {_iso(session.get('created_at'))}")
        if session.get("updated_at"):
            lines.append(f"**Last Updated:** {_iso(session['updated_at'])}")
        lines.append(f"**Message Count:** {session['message_count']}")
        lines.append(f"**Turn Count:** {session['turn_count']}")
        if session.get("truncated"):
            lines.append(
                f"**History range:** Latest {MAX_SESSION_LENGTH} turns. Earlier history omitted."
            )
        lines.append("\n---\n")

        # Messages
        for msg in messages:
            lines.append(self._message_heading(msg))
            lines.append(f"\n{msg['content']}\n")
            lines.append("---\n")

        return "\n".join(lines)

    @staticmethod
    def _message_heading(msg: dict) -> str:
        role = "You"
        if msg["role"] == "assistant":
            role = "Codex" if msg["provider"] == "codex" else "Claude"
        return f"### {role} - {_iso(msg.get('created_at'))}"

    async def _export_json(self, session: dict, messages: list) -> str:
        """Export session as JSON.

        Args:
            session: Session metadata
            messages: List of messages

        Returns:
            JSON formatted content
        """
        export_data = {
            "session": {
                "id": session["id"],
                "user_id": session["user_id"],
                # Storage may return either ``datetime`` objects or
                # already-formatted ISO strings depending on adapter
                # configuration; ``_iso`` accepts both.
                "created_at": _iso(session.get("created_at")),
                "updated_at": _iso(session.get("updated_at")),
                "message_count": session["message_count"],
                "turn_count": session["turn_count"],
                "truncated": session.get("truncated", False),
                "provider": session.get("provider", "claude"),
            },
            "messages": [
                {
                    "id": msg["id"],
                    "role": msg["role"],
                    **(
                        {
                            "provider": msg.get(
                                "provider", session.get("provider", "claude")
                            )
                        }
                        if msg["role"] == "assistant"
                        else {}
                    ),
                    "content": msg["content"],
                    "created_at": _iso(msg.get("created_at")),
                }
                for msg in messages
            ],
        }

        return json.dumps(export_data, indent=2, ensure_ascii=False)

    async def _export_html(self, session: dict, messages: list) -> str:
        """Export session as HTML.

        Args:
            session: Session metadata
            messages: List of messages

        Returns:
            HTML formatted content
        """
        # Only the exporter's own headings and separators define the outline.
        blocks = [self._markdown_to_html(await self._export_markdown(session, []))]
        for msg in messages:
            blocks.append(self._markdown_to_html(self._message_heading(msg)))
            blocks.append(self._markdown_to_html(msg["content"], structure=False))
            blocks.append("<hr>")
        html_content = "\n".join(blocks)

        # HTML template. The session id is escaped just in case it ever
        # contains chars outside of [0-9a-f-] (legacy data, manual edits).
        from html import escape as html_escape

        safe_session_id = html_escape(
            str(session["id"]).removeprefix(CODEX_PREFIX)[:8], quote=True
        )
        provider_name = "Codex" if session.get("provider") == "codex" else "Claude Code"
        template = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{provider_name} Session - {safe_session_id}</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            line-height: 1.6;
            color: #333;
            max-width: 800px;
            margin: 0 auto;
            padding: 20px;
            background-color: #f5f5f5;
        }}
        .container {{
            background-color: white;
            padding: 30px;
            border-radius: 10px;
            box-shadow: 0 2px 10px rgba(0,0,0,0.1);
        }}
        h1 {{
            color: #2c3e50;
            border-bottom: 3px solid #3498db;
            padding-bottom: 10px;
        }}
        h3 {{
            color: #34495e;
            margin-top: 20px;
        }}
        code {{
            background-color: #f8f8f8;
            padding: 2px 6px;
            border-radius: 3px;
            font-family: 'Courier New', monospace;
        }}
        pre {{
            background-color: #f8f8f8;
            padding: 15px;
            border-radius: 5px;
            overflow-x: auto;
            border: 1px solid #e1e4e8;
        }}
        .metadata {{
            background-color: #f0f7ff;
            padding: 15px;
            border-radius: 5px;
            margin-bottom: 20px;
        }}
        .message {{
            margin: 20px 0;
            padding: 15px;
            border-left: 4px solid #3498db;
            background-color: #f9f9f9;
        }}
        .message.claude {{
            border-left-color: #2ecc71;
        }}
        .timestamp {{
            color: #7f8c8d;
            font-size: 0.9em;
        }}
        hr {{
            border: none;
            border-top: 1px solid #e1e4e8;
            margin: 30px 0;
        }}
    </style>
</head>
<body>
    <div class="container">
        {html_content}
    </div>
</body>
</html>"""

        return template

    def _markdown_to_html(self, markdown: str, *, structure: bool = True) -> str:
        """Convert markdown to HTML.

        Simple conversion for basic markdown elements. We HTML-escape the
        source first so that user-supplied content (prompts, Claude
        responses, file paths) cannot inject ``<script>`` tags or other
        active markup when the exported file is opened in a browser.

        Args:
            markdown: Markdown content

        Returns:
            HTML content
        """
        import re
        from html import escape as html_escape

        def inline(text: str) -> str:
            escaped = html_escape(text, quote=False)

            def format_span(match: re.Match[str]) -> str:
                if match[1] is not None:
                    return f"<code>{match[1]}</code>"
                bold = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", match[2])
                return f"<strong>{bold}</strong>"

            return re.sub(r"`([^`\n]+)`|\*\*([^*]+)\*\*", format_span, escaped)

        blocks = []
        paragraph: list[str] = []
        for line in markdown.splitlines():
            heading = re.fullmatch(r"(#{1,3}) (.*)", line) if structure else None
            rule = structure and line.strip() == "---"
            if line.strip() and heading is None and not rule:
                paragraph.append(line)
                continue
            if paragraph:
                blocks.append("<p>" + inline("\n".join(paragraph)) + "</p>")
                paragraph.clear()
            if heading is not None:
                level = len(heading[1])
                blocks.append(f"<h{level}>{inline(heading[2])}</h{level}>")
            elif rule:
                blocks.append("<hr>")
        if paragraph:
            blocks.append("<p>" + inline("\n".join(paragraph)) + "</p>")
        return "\n".join(blocks)

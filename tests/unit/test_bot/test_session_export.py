"""Tests for SessionExporter."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.features.session_export import ExportFormat, SessionExporter


def _exporter(session_id: str) -> SessionExporter:
    storage = MagicMock()
    storage.sessions.get_session = AsyncMock(
        return_value=SimpleNamespace(
            session_id=session_id,
            user_id=1,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            last_used=None,
        )
    )
    storage.messages.get_session_messages = AsyncMock(return_value=[])
    return SessionExporter(storage)


@pytest.mark.parametrize(
    "session_id,expected_segment",
    [
        ("abcd-123ef", "session_abcd-123_"),
        ("../../x/yy", "session_x_"),
        ("/\\:*?<>|", "session_unknown_"),
    ],
)
async def test_filename_session_segment_is_sanitized(
    session_id: str, expected_segment: str
) -> None:
    exported = await _exporter(session_id).export_session(
        1, session_id, ExportFormat.JSON
    )

    assert exported.filename.startswith(expected_segment)
    assert exported.filename.endswith(".json")
    assert "/" not in exported.filename and "\\" not in exported.filename


def test_html_export_keeps_heading_levels() -> None:
    """``##`` used to come out as <h3>, flattening the document outline."""
    html = SessionExporter(MagicMock())._markdown_to_html(
        "# Title\n## Section\n### Message"
    )

    assert "<h1>Title</h1>" in html
    assert "<h2>Section</h2>" in html
    assert "<h3>Message</h3>" in html


def test_html_export_does_not_wrap_headings_in_paragraphs() -> None:
    """A heading closing a paragraph must not leave ``</hN></p>`` behind."""
    for level in (1, 2, 3):
        marker = "#" * level
        html = SessionExporter(MagicMock())._markdown_to_html(
            f"intro\n\n{marker} Heading\n\nbody"
        )
        assert f"</h{level}></p>" not in html
        assert f"<h{level}>Heading</h{level}>" in html


async def test_html_session_export_keeps_blocks_and_escapes_contents() -> None:
    exporter = _exporter("session-1")
    exporter.storage.messages.get_session_messages.return_value = [
        SimpleNamespace(
            message_id=1,
            prompt="A < B\n\n# note",
            response="**Yes**\n\n---\n### example",
            timestamp=None,
            provider="claude",
        ),
    ]

    exported = await exporter.export_session(1, "session-1", ExportFormat.HTML)

    assert exported.content.count("<hr>") == 3
    assert "<hr>\n<h3>You - " in exported.content
    assert "<hr>\n<h3>Claude - " in exported.content
    assert "<p>A &lt; B</p>" in exported.content
    assert "<p><strong>Yes</strong></p>" in exported.content
    assert "<p># note</p>" in exported.content
    assert "### example" in exported.content
    assert exported.content.count("<h1>") == 1
    assert exported.content.count("<h3>") == 2

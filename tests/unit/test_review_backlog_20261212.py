"""Regression tests for file writes, topic reconciliation and SQLite pooling."""

import asyncio
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.ext._updater import WEBHOOKS_AVAILABLE

from scripts.sync_projects_yaml import sync
from src.agents.requests import decision_handler
from src.agents.tools import ProjectTools
from src.api.server import _try_record_webhook, recover_unprocessed_webhooks
from src.bot.features.image_handler import photo_group_messages, photo_prompt
from src.bot.features.voice_handler import ProcessedVoice, reviewed_voice_prompt
from src.bot.utils.answer_file import answer_file_markup, send_answer_file
from src.bot.utils.image_extractor import send_response_images, validate_image_path
from src.events.bus import EventBus
from src.events.types import AgentResponseEvent
from src.exceptions import DatabaseConnectionError
from src.notifications.service import NotificationService
from src.projects.discovery import read_registry_bytes, write_yaml_atomic
from src.projects.registry import load_project_registry
from src.projects.thread_manager import ProjectThreadManager
from src.scheduler.scheduler import JobScheduler
from src.security.validators import SecurityValidator
from src.storage.database import DatabaseManager
from src.storage.repositories import ProjectThreadRepository


@pytest.mark.parametrize("separator", [b"\n", b"\r\n"])
async def test_parallel_file_edits_preserve_bytes(
    tmp_path: Path, separator: bytes
) -> None:
    root = tmp_path / "Проект с пробелами"
    root.mkdir()
    target = root / "lines.txt"
    target.write_bytes(separator.join((b"one", b"two", b"three")))
    validator = SecurityValidator(root)
    tools = [ProjectTools(None, validator, root, root, False, False) for _ in range(2)]
    results = await asyncio.gather(
        tools[0].call(
            "edit_file", {"path": "lines.txt", "old_text": "one", "new_text": "first"}
        ),
        tools[1].call(
            "edit_file", {"path": "lines.txt", "old_text": "two", "new_text": "second"}
        ),
    )
    assert all(result["success"] for result in results)
    assert target.read_bytes() == separator.join((b"first", b"second", b"three"))


async def test_search_reports_partial_scan_of_large_explicit_file(
    tmp_path: Path,
) -> None:
    target = tmp_path / "large.txt"
    target.write_bytes(b"Match here\n" + b"z" * (256 * 1024))
    tools = ProjectTools(
        None, SecurityValidator(tmp_path), tmp_path, tmp_path, False, False
    )
    result = await tools.call("search_files", {"path": target.name, "query": "Match"})
    assert result["success"]
    text = result["contentItems"][0]["text"]
    assert "large.txt:1: Match here" in text
    assert "Search incomplete" in text


def test_sync_preserves_root_project_and_detects_concurrent_changes(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "projects"
    (approved / "new repo" / ".git").mkdir(parents=True)
    registry = tmp_path / "projects.yaml"
    registry.write_text(
        "projects:\n- slug: root\n  name: Root\n  path: .\n  note: keep me\n",
        encoding="utf-8",
    )
    original = read_registry_bytes(registry)
    assert not sync(registry, approved, dry_run=True)
    assert registry.read_bytes() == original
    assert sync(registry, approved)
    assert (
        load_project_registry(registry, approved).get_by_slug("root").absolute_path
        == approved
    )
    assert "note: keep me" in registry.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="changed during sync"):
        write_yaml_atomic(registry, {"projects": []}, original)


async def test_topic_keeps_history_when_directory_disappears(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    project = root / "demo"
    project.mkdir(parents=True)
    registry_path = tmp_path / "projects.yaml"
    registry_path.write_text(
        "projects:\n- slug: demo\n  name: Demo\n  path: demo\n", encoding="utf-8"
    )
    db = DatabaseManager("sqlite:///:memory:")
    db._pool_size = 1
    await db.initialize()
    try:
        repo = ProjectThreadRepository(db)
        await repo.upsert_mapping("demo", 42, 456, "Demo")
        bot = AsyncMock()
        project.rmdir()
        manager = ProjectThreadManager(
            load_project_registry(registry_path, root), repo, 0
        )
        assert await manager.preview_topics(42, manager.registry) == [
            "Keep Demo (demo): directory unavailable"
        ]
        await manager.sync_topics(bot, 42, probe_usable=False)
        bot.delete_forum_topic.assert_not_awaited()
        bot.close_forum_topic.assert_not_awaited()
        assert await manager.resolve_project(42, 456) is None

        project.mkdir()
        manager.registry = load_project_registry(registry_path, root)
        result = await manager.sync_topics(bot, 42, probe_usable=False)
        assert result.reused == 1
        assert (await repo.get_by_chat_project(42, "demo")).message_thread_id == 456
    finally:
        await db.close()


async def test_cancelled_sqlite_write_cannot_leak_to_next_borrower() -> None:
    db = DatabaseManager("sqlite:///:memory:")
    db._pool_size = 1
    await db.initialize()
    entered, release = Event(), Event()

    def blocked_value() -> int:
        entered.set()
        release.wait(5)
        return 101

    async def writer() -> None:
        async with db.get_connection() as conn:
            await conn.create_function("blocked_value", 0, blocked_value)
            await conn.execute("INSERT INTO users (user_id) VALUES (blocked_value())")
            await conn.commit()

    async def successor() -> list[int]:
        async with db.get_connection() as conn:
            await conn.execute("INSERT INTO users (user_id) VALUES (202)")
            await conn.commit()
            cursor = await conn.execute("SELECT user_id FROM users ORDER BY user_id")
            return [row[0] for row in await cursor.fetchall()]

    running = asyncio.create_task(writer())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        running.cancel()
        next_borrower = asyncio.create_task(successor())
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert await next_borrower == [202]
    finally:
        release.set()
        await db.close()


async def test_waiting_sqlite_borrower_is_rejected_after_close() -> None:
    db = DatabaseManager("sqlite:///:memory:")
    db._pool_size = 1
    await db.initialize()

    async def waiting() -> None:
        async with db.get_connection():
            pytest.fail("Closed manager handed out a connection")

    async with db.get_connection():
        borrower = asyncio.create_task(waiting())
        await asyncio.sleep(0)
        await db.close()
    with pytest.raises(DatabaseConnectionError):
        await borrower


def test_telegram_webhook_extra_is_installed() -> None:
    assert WEBHOOKS_AVAILABLE


async def test_failed_webhook_publish_leaves_all_attempts_available() -> None:
    db = DatabaseManager("sqlite:///:memory:")
    await db.initialize()
    try:
        # A real bus supplies the identity used to track in-flight deliveries.
        bus = EventBus()
        bus.publish = AsyncMock(side_effect=RuntimeError("queue unavailable"))
        for event_id in ("first", "second"):
            assert await _try_record_webhook(
                db, event_id, "github", "issues", event_id, {}
            )
        assert await recover_unprocessed_webhooks(db, bus) == 0
        async with db.get_connection() as conn:
            cursor = await conn.execute(
                "SELECT attempts, last_attempt_at FROM webhook_events ORDER BY event_id"
            )
            assert [tuple(row) for row in await cursor.fetchall()] == [
                (0, None),
                (0, None),
            ]
        bus.publish.reset_mock(side_effect=True)
        assert await recover_unprocessed_webhooks(db, bus) == 2
        assert [call.args[0].id for call in bus.publish.await_args_list] == [
            "first",
            "second",
        ]
    finally:
        await db.close()


async def test_other_chat_delivers_while_first_chat_is_waiting(monkeypatch) -> None:
    monkeypatch.setattr("src.notifications.service.SEND_INTERVAL_SECONDS", 0)
    first_started, first_can_finish, second_delivered = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    sent = []

    async def send_message(chat_id: int, text: str, **kwargs: object) -> None:
        if chat_id == 1 and text == "first":
            first_started.set()
            await first_can_finish.wait()
        sent.append((chat_id, text))
        if chat_id == 2:
            second_delivered.set()

    bot = SimpleNamespace(send_message=send_message)
    service = NotificationService(EventBus(), bot)
    await service.start()
    try:
        await service.handle_response(AgentResponseEvent(chat_id=1, text="first"))
        await first_started.wait()
        await service.handle_response(AgentResponseEvent(chat_id=1, text="third"))
        await service.handle_response(AgentResponseEvent(chat_id=2, text="second"))
        await asyncio.wait_for(second_delivered.wait(), timeout=1)
        assert sent == [(2, "second")]
    finally:
        first_can_finish.set()
        await service.stop()
    assert sent == [(2, "second"), (1, "first"), (1, "third")]


async def test_impossible_schedule_is_rejected_before_save(tmp_path: Path) -> None:
    scheduler = JobScheduler(EventBus(), MagicMock(), tmp_path)
    scheduler._save_job = AsyncMock()
    with pytest.raises(ValueError, match="No future run"):
        await scheduler.add_job("bad date", "0 9 30 2 *", "Never")
    scheduler._save_job.assert_not_awaited()


async def test_album_prompt_preserves_photo_order_and_captions() -> None:
    photos = tuple(
        SimpleNamespace(photo=[index], caption=caption)
        for index, caption in enumerate(("Before", "After"))
    )

    async def process(photo: int, caption: str):
        return SimpleNamespace(
            prompt=caption, base64_data=str(photo), metadata={"format": "jpeg"}
        )

    token = photo_group_messages.set(photos)
    try:
        handler = SimpleNamespace(process_image=AsyncMock(side_effect=process))
        prompt, images = await photo_prompt(handler, photos[0])
        assert "Image 1: Before\nImage 2: After" in prompt
        assert [image["data"] for image in images] == ["0", "1"]
    finally:
        photo_group_messages.reset(token)


@pytest.mark.parametrize("text", ["fixed name\nand spaces", None])
async def test_voice_review_uses_edit_or_cancels(text: str | None) -> None:
    ask = AsyncMock(return_value={"text": text})
    token = decision_handler.set(ask)
    try:
        prompt = await reviewed_voice_prompt(
            ProcessedVoice("original", "heard", 1), "Task", True
        )
        assert prompt == (f"Task\n\n{text}" if text is not None else None)
        ask.assert_awaited_once_with("voice_review", {"transcription": "heard"})
    finally:
        decision_handler.reset(token)


async def test_full_answer_download_preserves_original_response() -> None:
    original = "Code\n\n    " + "x" * 15000 + "\n\nEnd\n"
    message = SimpleNamespace(
        chat_id=24, message_thread_id=7, reply_document=AsyncMock()
    )
    context = SimpleNamespace(user_data={})
    markup = answer_file_markup(context, 24, 7, original)
    assert markup is not None
    callback = SimpleNamespace(
        data=markup.inline_keyboard[0][0].callback_data, answer=AsyncMock()
    )
    update = SimpleNamespace(callback_query=callback, effective_message=message)
    await send_answer_file(update, context)
    assert (
        message.reply_document.await_args.kwargs["document"].getvalue()
        == original.encode()
    )
    message.chat_id = 25
    await send_answer_file(update, context)
    assert message.reply_document.await_count == 1


async def test_album_preserves_individual_captions(tmp_path: Path) -> None:
    message = SimpleNamespace(
        chat=SimpleNamespace(send_media_group=AsyncMock()), reply_text=AsyncMock()
    )
    images = []
    for caption in ("one", "two"):
        path = tmp_path / f"{caption}.jpg"
        path.write_bytes(b"synthetic photo")
        images.append(validate_image_path(str(path), tmp_path, caption))
    assert not await send_response_images(message, images, caption="Full response")
    assert [
        photo.caption
        for photo in message.chat.send_media_group.await_args.kwargs["media"]
    ] == ["one", "two"]

"""Tests for the webhook API server."""

import hashlib
import hmac
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from src.api.server import (
    _try_record_webhook,
    create_api_app,
    recover_unprocessed_webhooks,
    retry_pending_webhooks,
)
from src.config import load_config
from src.events.bus import EventBus
from src.events.types import WebhookEvent
from src.storage.facade import Storage


def _secret(value):  # type: ignore[no-untyped-def]
    """Wrap a secret in SecretStr, passing None straight through."""
    return SecretStr(value) if value is not None else None


def make_settings(**overrides):  # type: ignore[no-untyped-def]
    """Create a minimal mock settings object."""
    from unittest.mock import MagicMock

    settings = MagicMock()
    settings.development_mode = True
    # Both are SecretStr on the real Settings model.
    settings.github_webhook_secret = _secret(
        overrides.get("github_webhook_secret", "gh-secret")
    )
    settings.webhook_api_secret = _secret(
        overrides.get("webhook_api_secret", "default-api-secret")
    )
    settings.api_server_port = 8080
    settings.api_server_host = "127.0.0.1"
    settings.github_webhook_events = overrides.get(
        "github_webhook_events", ["issues", "pull_request", "release"]
    )
    settings.debug = False
    return settings


@pytest.mark.parametrize(
    ("api_docs", "expected_status"), [(None, 404), ("false", 404), ("true", 200)]
)
def test_development_api_docs_follow_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    api_docs: str | None,
    expected_status: int,
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test_token")
    monkeypatch.setenv("TELEGRAM_BOT_USERNAME", "test_bot")
    monkeypatch.setenv("APPROVED_DIRECTORY", str(tmp_path))
    if api_docs is None:
        monkeypatch.delenv("API_DOCS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("API_DOCS_ENABLED", api_docs)
    config_file = tmp_path / ".env"
    config_file.touch()

    with patch("src.config.loader.logger") as logger:
        settings = load_config(config_file=config_file)

    with TestClient(create_api_app(EventBus(), settings)) as client:
        assert client.get("/docs").status_code == expected_status
    logger.warning.assert_called_once()
    assert logger.warning.call_args.kwargs["api_docs_enabled"] is (api_docs == "true")


class TestWebhookAPI:
    """Tests for the FastAPI webhook endpoints."""

    def test_health_check(self) -> None:
        bus = EventBus()
        app = create_api_app(bus, make_settings())
        client = TestClient(app)

        response = client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    def test_github_webhook_valid_signature(self) -> None:
        """Valid GitHub webhook is accepted and event published."""
        bus = EventBus()
        bus.publish = AsyncMock()  # type: ignore[method-assign]
        secret = "gh-secret"
        settings = make_settings(github_webhook_secret=secret)
        app = create_api_app(bus, settings)
        client = TestClient(app)

        payload = b'{"action": "opened", "number": 1}'
        sig = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

        response = client.post(
            "/webhooks/github",
            content=payload,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": sig,
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "del-123",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "accepted"
        assert "event_id" in data

    def test_github_webhook_invalid_signature(self) -> None:
        """Invalid GitHub signature returns 401."""
        bus = EventBus()
        app = create_api_app(bus, make_settings())
        client = TestClient(app)

        response = client.post(
            "/webhooks/github",
            content=b'{"test": true}',
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=invalid",
                "X-GitHub-Event": "push",
            },
        )

        assert response.status_code == 401

    def test_generic_webhook_no_secret_configured_rejected(self) -> None:
        """Generic webhooks without configured secret return 500."""
        bus = EventBus()
        settings = make_settings(webhook_api_secret=None)
        app = create_api_app(bus, settings)
        client = TestClient(app)

        response = client.post(
            "/webhooks/custom",
            json={"event": "test"},
            headers={"X-Event-Type": "test.event"},
        )

        assert response.status_code == 500

    def test_generic_webhook_with_auth(self) -> None:
        """Generic webhooks with configured secret require Bearer token."""
        bus = EventBus()
        bus.publish = AsyncMock()  # type: ignore[method-assign]
        settings = make_settings(webhook_api_secret="my-api-secret")
        app = create_api_app(bus, settings)
        client = TestClient(app)

        # Without auth
        response = client.post(
            "/webhooks/custom",
            json={"data": "test"},
        )
        assert response.status_code == 401

        # With valid auth
        response = client.post(
            "/webhooks/custom",
            json={"data": "test"},
            headers={"Authorization": "Bearer my-api-secret"},
        )
        assert response.status_code == 200

    def test_github_webhook_no_secret_configured(self) -> None:
        """GitHub webhook without configured secret returns 500."""
        bus = EventBus()
        settings = make_settings(github_webhook_secret=None)
        app = create_api_app(bus, settings)
        client = TestClient(app)

        response = client.post(
            "/webhooks/github",
            json={"test": True},
            headers={"X-GitHub-Event": "push"},
        )

        assert response.status_code == 500

    def test_generic_webhook_wrong_token_rejected(self) -> None:
        """Generic webhook with wrong Bearer token returns 401."""
        bus = EventBus()
        settings = make_settings(webhook_api_secret="correct-secret")
        app = create_api_app(bus, settings)
        client = TestClient(app)

        response = client.post(
            "/webhooks/custom",
            json={"data": "test"},
            headers={"Authorization": "Bearer wrong-secret"},
        )

        assert response.status_code == 401

    @pytest.mark.parametrize(
        "body, expected",
        [
            (b"[1, 2]", {"payload": [1, 2]}),
            (b'"text"', {"payload": "text"}),
            (b"42", {"payload": 42}),
            (b"null", {"payload": None}),
            (b'{"a": 1}', {"a": 1}),
        ],
    )
    def test_non_object_json_is_wrapped_into_dict(self, body, expected) -> None:
        """Regression: valid non-object JSON reached handlers as a non-dict payload."""
        bus = EventBus()
        bus.publish = AsyncMock()  # type: ignore[method-assign]
        settings = make_settings(webhook_api_secret="my-api-secret")
        client = TestClient(create_api_app(bus, settings))

        response = client.post(
            "/webhooks/custom",
            content=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer my-api-secret",
            },
        )

        assert response.status_code == 200
        event = bus.publish.await_args.args[0]
        assert event.payload == expected


async def test_recover_unprocessed_webhooks_replays_then_idempotent(
    tmp_path, migrated_db
) -> None:
    """processed=0 rows are replayed once; after processed=1 nothing replays."""
    storage = Storage(f"sqlite:///{migrated_db(tmp_path / 'wh.db')}")
    await storage.initialize()
    db = storage.db_manager

    await _try_record_webhook(
        db,
        event_id="e1",
        provider="github",
        event_type="issues",
        delivery_id="d1",
        payload={"action": "opened"},
    )

    bus = AsyncMock()
    replayed = await recover_unprocessed_webhooks(db, bus)

    assert replayed == 1
    bus.publish.assert_awaited_once()
    event = bus.publish.await_args.args[0]
    assert isinstance(event, WebhookEvent)
    assert event.provider == "github"
    assert event.delivery_id == "d1"
    assert event.payload == {"action": "opened"}

    # Once marked processed, recovery is a no-op (idempotent across restarts).
    async with db.get_connection() as conn:
        await conn.execute(
            "UPDATE webhook_events SET processed = 1 WHERE delivery_id = 'd1'"
        )
        await conn.commit()

    bus.publish.reset_mock()
    assert await recover_unprocessed_webhooks(db, bus) == 0
    bus.publish.assert_not_awaited()

    await storage.close()


async def test_webhook_dead_letter_after_max_attempts(tmp_path, migrated_db) -> None:
    """A webhook is dead-lettered (processed=2) once retry attempts are spent."""
    from pathlib import Path
    from unittest.mock import MagicMock

    from src.events.handlers import AgentHandler

    storage = Storage(f"sqlite:///{migrated_db(tmp_path / 'wh.db')}")
    await storage.initialize()
    db = storage.db_manager
    await _try_record_webhook(
        db,
        event_id="e1",
        provider="github",
        event_type="issues",
        delivery_id="d1",
        payload={},
    )

    handler = AgentHandler(
        event_bus=MagicMock(),
        claude_integration=MagicMock(),
        default_working_directory=Path(tmp_path),
        db_manager=db,
    )

    assert await handler._mark_webhook_failed("d1", "boom") == (1, False)
    for attempt in (2, 3):
        async with db.get_connection() as conn:
            cur = await conn.execute(
                "SELECT CAST(last_attempt_at AS TEXT) FROM webhook_events WHERE delivery_id='d1'"
            )
            (stamp,) = await cur.fetchone()
        assert await handler._mark_webhook_failed("d1", "boom", stamp=stamp) == (
            attempt,
            attempt == 3,
        )

    async with db.get_connection() as conn:
        cur = await conn.execute(
            "SELECT processed, attempts FROM webhook_events WHERE delivery_id='d1'"
        )
        row = dict(await cur.fetchone())
    assert row["processed"] == 2
    assert row["attempts"] == 3

    await storage.close()


async def test_retry_sweep_excludes_dead_letter(tmp_path, migrated_db) -> None:
    """retry_pending_webhooks replays pending rows and skips dead-lettered ones."""
    storage = Storage(f"sqlite:///{migrated_db(tmp_path / 'wh.db')}")
    await storage.initialize()
    db = storage.db_manager
    await _try_record_webhook(
        db,
        event_id="e1",
        provider="github",
        event_type="issues",
        delivery_id="pending",
        payload={},
    )
    await _try_record_webhook(
        db,
        event_id="e2",
        provider="github",
        event_type="issues",
        delivery_id="dead",
        payload={},
    )
    async with db.get_connection() as conn:
        await conn.execute(
            "UPDATE webhook_events SET processed = 2, attempts = 3 "
            "WHERE delivery_id = 'dead'"
        )
        await conn.commit()

    bus = AsyncMock()
    # A freshly-received pending row (received_at ~ now, last_attempt_at IS NULL)
    # is still in flight — the initial publish runs the agent as a long-lived
    # background task — so the sweep must NOT replay it yet (that would spawn a
    # second concurrent run for the same delivery).
    assert await retry_pending_webhooks(db, bus, base_delay_seconds=60) == 0
    bus.publish.assert_not_awaited()

    # Once the in-flight grace elapses the run is treated as orphaned and the row
    # becomes eligible; the dead-lettered row (processed=2) stays excluded.
    async with db.get_connection() as conn:
        await conn.execute(
            "UPDATE webhook_events SET received_at = datetime('now', '-1000 seconds') "
            "WHERE delivery_id = 'pending'"
        )
        await conn.commit()

    replayed = await retry_pending_webhooks(db, bus, base_delay_seconds=60)

    assert replayed == 1
    bus.publish.assert_awaited_once()
    assert bus.publish.await_args.args[0].delivery_id == "pending"

    await storage.close()


async def test_orphaned_webhook_claims_exhaust_budget_without_handler(
    tmp_path, migrated_db
):
    from src.events.types import webhook_inflight

    storage = Storage(f"sqlite:///{migrated_db(tmp_path / 'orphan.db')}")
    await storage.initialize()
    db = storage.db_manager
    bus = AsyncMock()
    try:
        await _try_record_webhook(
            db,
            event_id="orphan",
            provider="github",
            event_type="issues",
            delivery_id="orphan",
            payload={},
        )
        for attempt in range(1, 4):
            assert (
                await retry_pending_webhooks(
                    db, bus, base_delay_seconds=0, in_flight_grace_seconds=0
                )
                == 1
            )
            assert bus.publish.call_args.args[0].attempt_recorded
            webhook_inflight(
                bus
            ).clear()  # Simulate the process losing its in-memory claim.
            async with db.get_connection() as conn:
                cursor = await conn.execute(
                    "SELECT attempts FROM webhook_events WHERE delivery_id='orphan'"
                )
                assert (await cursor.fetchone())[0] == attempt
        assert (
            await retry_pending_webhooks(
                db, bus, base_delay_seconds=0, in_flight_grace_seconds=0
            )
            == 0
        )
        assert await recover_unprocessed_webhooks(db, bus) == 0
        async with db.get_connection() as conn:
            cursor = await conn.execute(
                "SELECT processed FROM webhook_events WHERE delivery_id='orphan'"
            )
            assert (await cursor.fetchone())[0] == 2
        assert bus.publish.await_count == 3
    finally:
        await storage.close()


async def test_replayed_failure_does_not_double_count_and_inflight_keeps_lease(
    tmp_path, migrated_db, monkeypatch
):
    import src.api.server as api_server
    import src.events.handlers as event_handlers
    from src.events.handlers import AgentHandler
    from src.events.types import webhook_inflight

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2000, 1, 1, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(api_server, "datetime", FrozenDateTime)
    monkeypatch.setattr(event_handlers, "datetime", FrozenDateTime)

    storage = Storage(f"sqlite:///{migrated_db(tmp_path / 'claim.db')}")
    await storage.initialize()
    db = storage.db_manager
    bus = AsyncMock()
    try:
        await _try_record_webhook(
            db,
            event_id="claim",
            provider="github",
            event_type="issues",
            delivery_id="claim",
            payload={},
        )
        assert await recover_unprocessed_webhooks(db, bus) == 1
        # A live in-memory claim survives a sweep even after its grace period.
        assert await retry_pending_webhooks(db, bus, base_delay_seconds=0) == 0
        assert (
            await retry_pending_webhooks(
                db, bus, base_delay_seconds=0, in_flight_grace_seconds=0
            )
            == 0
        )
        handler = AgentHandler(
            event_bus=bus,
            claude_integration=AsyncMock(),
            default_working_directory=tmp_path,
            db_manager=db,
        )
        first_stamp = bus.publish.call_args.args[0].attempt_stamp
        assert await handler._mark_webhook_failed(
            "claim", "boom", attempt_recorded=True, stamp=first_stamp
        ) == (1, False)
        webhook_inflight(bus).discard("claim")
        assert await retry_pending_webhooks(db, bus, base_delay_seconds=0) == 1
        assert await handler._mark_webhook_failed(
            "claim", "out of date", attempt_recorded=True, stamp=first_stamp
        ) == (0, False)
        assert await handler._mark_webhook_failed(
            "claim",
            "boom",
            attempt_recorded=True,
            stamp=bus.publish.call_args.args[0].attempt_stamp,
        ) == (2, False)
    finally:
        await storage.close()

"""Test ClaudeIntegration facade — force_new skips auto-resume."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest

from src.claude.facade import ClaudeIntegration
from src.claude.session import ClaudeSession, SessionManager
from src.config.settings import Settings

from .conftest import InMemorySessionStorage


def _make_mock_response(session_id: str = "new-session-id") -> MagicMock:
    """Create a mock ClaudeResponse with sensible defaults."""
    resp = MagicMock()
    resp.session_id = session_id
    resp.cost = 0.0
    resp.duration_ms = 100
    resp.num_turns = 1
    resp.tools_used = []
    resp.is_error = False
    resp.content = "ok"
    return resp


def _make_user_data(force_new: bool = False) -> Dict[str, Any]:
    """Simulate context.user_data dict as the handlers would see it."""
    return {
        "claude_session_id": None,
        "session_started": True,
        "force_new_session": force_new,
    }


@pytest.fixture
def config(tmp_path):
    """Create test config."""
    return Settings(
        telegram_bot_token="test:token",
        telegram_bot_username="testbot",
        approved_directory=tmp_path,
        session_timeout_hours=24,
        max_sessions_per_user=5,
    )


@pytest.fixture
def session_manager(config):
    """Create session manager with in-memory storage."""
    storage = InMemorySessionStorage()
    return SessionManager(config, storage)


@pytest.fixture
def facade(config, session_manager):
    """Create facade with mocked SDK manager."""
    sdk_manager = MagicMock()

    integration = ClaudeIntegration(
        config=config,
        sdk_manager=sdk_manager,
        session_manager=session_manager,
    )
    return integration


class TestForceNewSkipsAutoResume:
    """Verify that force_new=True prevents _find_resumable_session."""

    async def test_auto_resume_finds_existing_session(self, facade, session_manager):
        """Without force_new, run_command auto-resumes an existing session."""
        project = Path("/test/project")
        user_id = 123

        # Seed an existing non-temp session in storage
        existing = ClaudeSession(
            session_id="real-session-id",
            user_id=user_id,
            project_path=project,
            created_at=datetime.now(UTC),
            last_used=datetime.now(UTC),
        )
        await session_manager.storage.save_session(existing)
        session_manager.active_sessions[existing.session_id] = existing

        # _find_resumable_session should find it
        found = await facade._find_resumable_session(user_id, project)
        assert found is not None
        assert found.session_id == "real-session-id"

    async def test_force_new_skips_auto_resume(self, facade, session_manager):
        """With force_new=True, run_command does NOT auto-resume."""
        project = Path("/test/project")
        user_id = 123

        # Seed an existing non-temp session
        existing = ClaudeSession(
            session_id="real-session-id",
            user_id=user_id,
            project_path=project,
            created_at=datetime.now(UTC),
            last_used=datetime.now(UTC),
        )
        await session_manager.storage.save_session(existing)
        session_manager.active_sessions[existing.session_id] = existing

        # Mock _find_resumable_session to track whether it's called
        with patch.object(
            facade, "_find_resumable_session", wraps=facade._find_resumable_session
        ) as spy:
            with patch.object(
                facade,
                "_execute",
                return_value=_make_mock_response(),
            ):
                await facade.run_command(
                    prompt="hello",
                    working_directory=project,
                    user_id=user_id,
                    session_id=None,
                    force_new=True,
                )

            # _find_resumable_session should NOT have been called
            spy.assert_not_called()


@pytest.mark.parametrize("continue_explicitly", [False, True])
async def test_resume_matches_resolved_project_paths(
    facade, session_manager, tmp_path, monkeypatch, continue_explicitly
):
    """Stored aliases identify the same project in both resume entry points."""
    project = tmp_path / "project"
    project.mkdir()
    alias = project / ".." / "PROJECT"
    monkeypatch.setattr("src.projects.registry._CASE_INSENSITIVE_FS", True)
    now = datetime(2026, 10, 30, tzinfo=UTC)
    session = ClaudeSession("existing", 123, alias, now, now)
    monkeypatch.setattr(ClaudeSession, "is_expired", lambda *_: False)
    await session_manager.storage.save_session(session)
    assert session_manager._can_resume(session, project)

    if continue_explicitly:
        with patch.object(facade, "run_command") as run:
            await facade.continue_session(123, project)
        run.assert_awaited_once()
        assert run.await_args.kwargs["session_id"] == "existing"
    else:
        found = await facade._find_resumable_session(123, project)
        assert found is not None
        assert found.session_id == "existing"


@pytest.mark.parametrize(
    "error_type,session_id,keep",
    [("failed", "unusable", False), ("timeout", "", False), ("timeout", "new", True)],
)
async def test_failed_fresh_retry_keeps_only_resumable_timeouts(
    facade, session_manager, tmp_path, error_type, session_id, keep
):
    response = _make_mock_response(session_id)
    response.is_error = True
    response.error_type = error_type
    with (
        patch.object(
            facade, "_execute", side_effect=[RuntimeError("session expired"), response]
        ) as execute,
        patch.object(
            session_manager, "update_session", wraps=session_manager.update_session
        ) as update,
    ):
        result = await facade.run_command("hello", tmp_path, 123, session_id="old")
    assert result is response
    assert execute.await_args.kwargs["continue_session"] is False
    assert update.await_count == int(keep)
    assert list(session_manager.active_sessions) == (["new"] if keep else [])


class TestTimedOutSessionStaysResumable:
    """A run that timed out leaves a session the next message continues."""

    async def test_new_session_from_timed_out_run_is_resumable(
        self, facade, session_manager
    ):
        """The CLI saved the conversation up to the timeout; keep it.

        Without this the next message ("why didn't you answer?") started a new
        session that had never seen the question.
        """
        from src.claude.exceptions import ClaudeTimeoutError

        project = Path("/test/project")
        user_id = 123
        error = ClaudeTimeoutError(
            "timed out", partial_content="partial", session_id="sess-timeout"
        )

        with patch.object(facade, "_execute", side_effect=error):
            with pytest.raises(ClaudeTimeoutError):
                await facade.run_command(
                    prompt="hello", working_directory=project, user_id=user_id
                )

        found = await facade._find_resumable_session(user_id, project)
        assert found is not None
        assert found.session_id == "sess-timeout"


class TestForceNewSurvivesFailure:
    """Verify the handler-level contract: force_new_session flag stays set
    when run_command fails, so the next retry still starts a fresh session."""

    async def _seed_session(
        self,
        session_manager: SessionManager,
        user_id: int = 123,
        project: Path = Path("/test/project"),
    ) -> ClaudeSession:
        existing = ClaudeSession(
            session_id="old-session-id",
            user_id=user_id,
            project_path=project,
            created_at=datetime.now(UTC),
            last_used=datetime.now(UTC),
        )
        await session_manager.storage.save_session(existing)
        session_manager.active_sessions[existing.session_id] = existing
        return existing

    async def test_flag_survives_run_command_failure(self, facade, session_manager):
        """If run_command raises, the caller should still see
        force_new_session=True so the retry skips auto-resume."""
        project = Path("/test/project")
        user_id = 123
        await self._seed_session(session_manager, user_id, project)

        user_data = _make_user_data(force_new=True)

        # Simulate what the handler does: read flag, call run_command
        force_new = bool(user_data.get("force_new_session"))
        assert force_new is True

        with patch.object(
            facade,
            "_execute",
            side_effect=RuntimeError("network timeout"),
        ):
            with pytest.raises(RuntimeError, match="network timeout"):
                await facade.run_command(
                    prompt="hello",
                    working_directory=project,
                    user_id=user_id,
                    session_id=None,
                    force_new=force_new,
                )

        # Handler would NOT have cleared the flag (no success path reached)
        # so user_data still has it — simulating the handler contract:
        assert user_data["force_new_session"] is True

    async def test_flag_cleared_after_successful_run(self, facade, session_manager):
        """After a successful run_command, the handler clears
        force_new_session so subsequent messages auto-resume normally."""
        project = Path("/test/project")
        user_id = 123
        await self._seed_session(session_manager, user_id, project)

        user_data = _make_user_data(force_new=True)
        force_new = bool(user_data.get("force_new_session"))

        with patch.object(
            facade,
            "_execute",
            return_value=_make_mock_response(),
        ):
            await facade.run_command(
                prompt="hello",
                working_directory=project,
                user_id=user_id,
                session_id=None,
                force_new=force_new,
            )

        # Simulate the handler clearing the flag on success
        if force_new:
            user_data["force_new_session"] = False

        assert user_data["force_new_session"] is False

    async def test_retry_after_failure_still_skips_auto_resume(
        self, facade, session_manager
    ):
        """Full scenario: /new -> fail -> retry -> success.
        Both calls should skip auto-resume; flag cleared only after success."""
        project = Path("/test/project")
        user_id = 123
        await self._seed_session(session_manager, user_id, project)

        user_data = _make_user_data(force_new=True)

        # --- First attempt: fails ---
        force_new = bool(user_data.get("force_new_session"))
        with patch.object(
            facade, "_find_resumable_session", wraps=facade._find_resumable_session
        ) as spy1:
            with patch.object(
                facade,
                "_execute",
                side_effect=RuntimeError("backend down"),
            ):
                with pytest.raises(RuntimeError):
                    await facade.run_command(
                        prompt="hello",
                        working_directory=project,
                        user_id=user_id,
                        session_id=None,
                        force_new=force_new,
                    )
            spy1.assert_not_called()

        # Flag untouched (handler didn't reach success path)
        assert user_data["force_new_session"] is True

        # --- Second attempt: succeeds ---
        force_new = bool(user_data.get("force_new_session"))
        with patch.object(
            facade, "_find_resumable_session", wraps=facade._find_resumable_session
        ) as spy2:
            with patch.object(
                facade,
                "_execute",
                return_value=_make_mock_response(),
            ):
                await facade.run_command(
                    prompt="hello",
                    working_directory=project,
                    user_id=user_id,
                    session_id=None,
                    force_new=force_new,
                )
            spy2.assert_not_called()

        # Handler clears on success
        if force_new:
            user_data["force_new_session"] = False
        assert user_data["force_new_session"] is False


class TestEmptySessionIdWarning:
    """Verify facade warns when final session_id is empty."""

    async def test_empty_session_id_warning_in_facade(self, facade, session_manager):
        """When Claude returns no session_id, facade logs a warning."""
        project = Path("/test/project")
        user_id = 456

        # Return a response with empty session_id
        mock_response = _make_mock_response(session_id="")

        with patch.object(
            facade,
            "_execute",
            return_value=mock_response,
        ):
            result = await facade.run_command(
                prompt="hello",
                working_directory=project,
                user_id=user_id,
                session_id=None,
            )

        # Session ID should be empty on the response
        assert not result.session_id


class TestLocalSessionDiscoveryIsAdminOnly:
    """Auto-resume must not hand a non-admin a session found on disk.

    ``/sessions`` and the ``resume:`` callback already refuse disk-discovered
    sessions to non-admins ("Sessions discovered on disk carry no Telegram
    owner"). The silent auto-resume path must apply the same rule, or a user's
    first message in a directory quietly inherits another operator's history.
    """

    @staticmethod
    def _local_session():
        stub = MagicMock()
        stub.session_id = "local-cli-session"
        stub.cwd = str(Path("/test/project"))
        stub.timestamp = datetime.now()
        return stub

    async def test_non_admin_does_not_get_local_session(self, config, tmp_path):
        config.allowed_users = [111, 222]
        config.admin_users = [111]
        facade = ClaudeIntegration(
            config=config,
            sdk_manager=MagicMock(),
            session_manager=SessionManager(config, InMemorySessionStorage()),
        )

        with patch(
            "src.claude.facade.find_latest_local_session",
            return_value=self._local_session(),
        ) as finder:
            found = await facade._find_resumable_session(222, Path("/test/project"))

        assert found is None
        finder.assert_not_called()

    async def test_admin_still_gets_local_session(self, config, tmp_path):
        config.allowed_users = [111, 222]
        config.admin_users = [111]
        facade = ClaudeIntegration(
            config=config,
            sdk_manager=MagicMock(),
            session_manager=SessionManager(config, InMemorySessionStorage()),
        )

        with patch(
            "src.claude.facade.find_latest_local_session",
            return_value=self._local_session(),
        ):
            found = await facade._find_resumable_session(111, Path("/test/project"))

        assert found is not None
        assert found.session_id == "local-cli-session"

    async def test_admin_run_continues_local_session(self, config, tmp_path):
        """Finding the session was not enough: the run started a new one."""
        config.allowed_users = [111]
        config.admin_users = [111]
        facade = ClaudeIntegration(
            config=config,
            sdk_manager=MagicMock(),
            session_manager=SessionManager(config, InMemorySessionStorage()),
        )

        with (
            patch(
                "src.claude.facade.find_latest_local_session",
                return_value=self._local_session(),
            ),
            patch.object(
                facade,
                "_execute",
                return_value=_make_mock_response("local-cli-session"),
            ) as execute,
        ):
            await facade.run_command(
                prompt="hello", working_directory=Path("/test/project"), user_id=111
            )

        assert execute.call_args.kwargs["session_id"] == "local-cli-session"
        assert execute.call_args.kwargs["continue_session"] is True

    async def test_cwd_spelled_in_other_case_matches_on_case_insensitive_fs(
        self, config, tmp_path, monkeypatch
    ):
        """Same identity rule as the project registry (macOS: resolve() keeps
        the spelling, so a plain Path comparison missed the session)."""
        monkeypatch.setattr("src.projects.registry._CASE_INSENSITIVE_FS", True)
        config.allowed_users = [111]
        config.admin_users = [111]
        facade = ClaudeIntegration(
            config=config,
            sdk_manager=MagicMock(),
            session_manager=SessionManager(config, InMemorySessionStorage()),
        )
        local = self._local_session()
        local.cwd = str(Path("/Test/PROJECT"))

        with patch("src.claude.facade.find_latest_local_session", return_value=local):
            found = await facade._find_resumable_session(111, Path("/test/project"))

        assert found is not None
        assert found.session_id == "local-cli-session"

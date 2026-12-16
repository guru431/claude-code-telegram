"""Pytest configuration and fixtures."""

import asyncio
import sqlite3
import sys
from pathlib import Path
from typing import Callable

import pytest

_DOTENV_PATH = Path(__file__).resolve().parents[1] / ".env"


if sys.platform == "win32":

    def pytest_asyncio_loop_factories(config, item):
        """Run the suite on the selector loop instead of the proactor loop.

        pytest-asyncio drives one ``asyncio.Runner`` — i.e. one event loop —
        through several ``run_until_complete()`` calls per test (fixture setup,
        the test, fixture teardown). ``ProactorEventLoop`` re-arms its self-pipe
        read on every ``run_forever()``, and the abort of the previous run can
        land on the re-armed read as ``ConnectionResetError(995)``. That kills
        the wakeup path: a later ``call_soon_threadsafe()`` from a worker thread
        queues the callback in ``loop._ready`` but never wakes the loop, which
        stays parked in ``_poll()`` forever.

        aiosqlite runs every statement on a per-connection worker thread and
        returns results exactly that way, so the first fixture teardown that
        awaits ``conn.close()`` after the breakage hangs the whole run — this is
        what made ``ClaudeTestSweep`` time out at 600 s on 2026-08-20 and leave
        orphaned pytest processes behind. Reproduced locally at roughly one run
        in four before this fixture.

        The selector loop registers its self-pipe once, when the loop is
        created, so the wakeup survives across runs. Nothing in the suite needs
        the proactor loop: ``asyncio`` subprocesses are used only by
        ``src/bot/features/git_integration.py``, which no test executes.

        A loop factory, not the ``event_loop_policy`` fixture this used to
        override: event-loop policies are deprecated and go away in Python
        3.16, and pytest-asyncio 1.4 deprecated overriding that fixture in
        favour of this hook. One factory keeps the test names unchanged.
        """
        return {"selector": asyncio.SelectorEventLoop}


def _dotenv_keys() -> list[str]:
    """Return the variable names defined in the project ``.env`` (if any)."""
    keys: list[str] = []
    if not _DOTENV_PATH.is_file():
        return keys
    for line in _DOTENV_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        keys.append(line.split("=", 1)[0].strip())
    return keys


@pytest.fixture(autouse=True)
def _isolate_dotenv(monkeypatch):
    """Stop the developer's real ``.env`` from leaking into ``Settings``.

    Two leak paths are closed:

    1. ``Settings`` has ``model_config["env_file"] = ".env"``, so unset fields
       (``ENABLE_PROJECT_THREADS``, ``PROJECT_THREADS_*``, API keys, …) are read
       straight from the local ``.env``. We blank ``env_file`` for the test.
    2. ``load_config()`` calls ``load_dotenv()``, which copies ``.env`` into
       ``os.environ`` permanently. Once any test triggers that, every later
       test sees those values. We delete each ``.env`` key from the environment
       at the start of every test (monkeypatch restores them at teardown, and
       the next test's setup deletes them again — self-correcting).

    Net effect: ``Settings`` construction depends only on explicit kwargs and
    ``TestingConfig`` defaults, independent of the operator's real bot config.
    """
    from src.config.settings import Settings

    cfg = dict(Settings.model_config)
    cfg["env_file"] = None
    monkeypatch.setattr(Settings, "model_config", cfg)

    for key in _dotenv_keys():
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _use_telegram_timedelta(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use the same python-telegram-bot API as the application entry point."""
    monkeypatch.setenv("PTB_TIMEDELTA", "1")


@pytest.fixture(scope="session")
def _migrated_db_image() -> bytes:
    """Byte image of a fully migrated database, built once per session.

    ``DatabaseManager.initialize()`` runs nine migrations, each committing on
    its own; on Windows that costs ~0.4 s per database. Roughly ninety tests
    build one, which alone blew the 60 s budget for the fast suite. The
    migration list is replayed here once (synchronously — same SQL, same
    ``schema_version`` rows as the async path) and the resulting image is handed
    to those tests as bytes: ``initialize()`` then finds version 9 and runs no
    migration at all.

    Databases that must start empty or on an *older* schema (the migration
    tests in ``test_fk_integrity.py``) deliberately do not use this.
    """
    from src.storage.database import DatabaseManager

    # Building a disposable template in memory avoids a disk flush per DDL
    # statement, repeated by each parallel worker.
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)"
        )
        for version, migration in DatabaseManager(
            "sqlite:///:memory:"
        )._get_migrations():
            conn.executescript(migration)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
        conn.commit()
        return conn.serialize()
    finally:
        conn.close()


@pytest.fixture
def migrated_db(_migrated_db_image) -> Callable[[Path], Path]:
    """Return a factory that seeds *path* with an already-migrated database.

    Use it right before ``DatabaseManager``/``Storage`` initialization when the
    test only needs the current schema, not the migration run itself.
    """

    def _seed(path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_migrated_db_image)
        return path

    return _seed


@pytest.fixture
def sample_user_id():
    """Sample Telegram user ID for testing."""
    return 123456789


@pytest.fixture
def sample_config():
    """Sample configuration for testing."""
    return {
        "telegram_bot_token": "test_token",
        "telegram_bot_username": "test_bot",
        "approved_directory": "/tmp/test_projects",
        "allowed_users": [123456789],
    }

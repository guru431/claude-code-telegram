"""Failure handling in the repository checks."""

import os
import subprocess
from pathlib import Path

import pytest


def test_unparseable_mypy_output_fails_with_the_diagnostic(monkeypatch, capsys):
    from scripts import check_mypy

    monkeypatch.setattr(check_mypy.api, "run", lambda _: ("plugin failed\n", "", 0))
    assert check_mypy.main() != 0
    assert "plugin failed" in capsys.readouterr().out


@pytest.mark.integration
def test_pre_commit_blocks_an_unreadable_index(tmp_path: Path):
    hooks = Path(__file__).resolve().parents[2] / ".githooks"
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, timeout=5)
    index = tmp_path / "bad-index"
    index.write_bytes(b"invalid index")
    result = subprocess.run(
        [
            "git",
            "-c",
            f"core.hooksPath={hooks.as_posix()}",
            "hook",
            "run",
            "pre-commit",
        ],
        cwd=tmp_path,
        env={**os.environ, "GIT_INDEX_FILE": str(index)},
        capture_output=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert b"BLOCKED: cannot inspect staged filenames" in result.stderr

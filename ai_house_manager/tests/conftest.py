"""Global pytest fixtures ensuring every test runs against an isolated DB in tmp_path."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_test_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Default DB_PATH to an isolated per-test file in tmp_path so tests never touch production Live DB."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "isolated_test.db"))

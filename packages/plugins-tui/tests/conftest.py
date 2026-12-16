"""Shared pytest fixtures for ``imednet-tui`` test modules."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def reset_high_contrast_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Prevent IMEDNET_HIGH_CONTRAST and session/profile state leaks across tests."""
    monkeypatch.delenv("IMEDNET_HIGH_CONTRAST", raising=False)
    monkeypatch.setenv("IMEDNET_SESSION_FILE", str(tmp_path / "imednet-session.json"))
    monkeypatch.setenv("IMEDNET_PROFILES_FILE", str(tmp_path / "imednet-profiles.toml"))
    monkeypatch.setenv("IMEDNET_CONFIG_FILE", str(tmp_path / "imednet-config.toml"))


async def _settle(pilot: Any) -> None:
    """Drain queued Textual messages and await all active background workers."""
    await pilot.pause()
    for _ in range(5):
        active = [worker for worker in pilot.app.workers if not worker.is_finished]
        if not active:
            break
        await pilot.app.workers.wait_for_complete(active)
        await pilot.pause()


@pytest.fixture
def settle_pilot() -> Callable[[Any], Awaitable[None]]:
    """Return an async helper that drains Textual messages and background workers."""
    return _settle

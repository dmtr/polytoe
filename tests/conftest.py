"""Shared service fixtures: fake clocks, temp data dirs, small configs."""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable

import pytest

from polytoe.clock import FakeClock
from polytoe.service import PolytoeService

T0 = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.UTC)


def small_config(**overrides) -> dict:
    """A small 3-seat 5x5/3-in-a-row config for fast deterministic games."""
    base = {
        "board_width": 5,
        "board_height": 5,
        "max_players": 3,
        "win_length": 3,
        "max_moves": 25,
        "turn_timeout_seconds": 120,
        "max_consecutive_timeouts": 2,
        "chat_max_length": 500,
        "chat_messages_per_round": 3,
    }
    base.update(overrides)
    return base


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


@pytest.fixture
def service(tmp_path, clock) -> PolytoeService:
    """One service over a fresh temp data dir; deterministic fake clock."""
    svc = PolytoeService.open(tmp_path / "data", clock=clock)
    yield svc
    svc.shutdown()


def start_game(service: PolytoeService, **overrides) -> tuple[str, dict[str, str]]:
    """Create a waiting game and join every seat; return (id, tokens)."""
    out = service.create_game(config=small_config(**overrides))
    game_id = out["game"]["game_id"]
    tokens = {inv["letter"]: inv["token"] for inv in out["invitations"]}
    return game_id, tokens


def started(service: PolytoeService, **overrides) -> tuple[str, dict[str, str]]:
    """Create and fully join a game: active play, turn 1, seat A."""
    game_id, tokens = start_game(service, **overrides)
    for token in tokens.values():
        service.join(token)
    return game_id, tokens


def wait_until(predicate: Callable[[], object], timeout: float = 5.0) -> bool:
    """Deterministic-friendly real-time poll for background scheduler work."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())

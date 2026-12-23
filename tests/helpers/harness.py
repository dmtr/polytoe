"""Test harness: owns the listeners, the fake clock and the admin token file.

Only the harness reads the ``admin_token`` file and advances the fake clock.
Players (``Bot``) use the documented public endpoints exclusively.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

import httpx

from polytoe.clock import Clock
from polytoe.server import listeners

from .bot import Bot

T0 = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.UTC)


def match_config(**overrides: int) -> dict[str, int]:
    """Baseline match config: 3 seats on 5x5, win_length 3, max_moves 7.

    Exactly the nine documented public settings (DESIGN.md); scenario tests
    override individual fields.
    """
    base = {
        "board_width": 5,
        "board_height": 5,
        "max_players": 3,
        "win_length": 3,
        "max_moves": 7,
        "turn_timeout_seconds": 120,
        "max_consecutive_timeouts": 2,
        "chat_max_length": 500,
        "chat_messages_per_round": 3,
    }
    base.update(overrides)
    return base


def wait_until(predicate: Callable[[], object], timeout: float = 5.0) -> bool:
    """Bounded real-time poll for background scheduler work (conftest twin)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


async def wait_async_until(
    predicate: Callable[[], object], timeout: float = 5.0
) -> bool:
    """Async twin of wait_until: yields to the event loop between checks."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return bool(predicate())


class Arena:
    """One data directory served on two ephemeral loopback listeners."""

    def __init__(self, data_dir: str | Path, clock: Clock) -> None:
        self.data_dir = Path(data_dir)
        self.clock = clock
        self.live = None
        self._cm = None

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    async def start(self) -> Arena:
        self._cm = listeners(self.data_dir, clock=self.clock)
        self.live = await self._cm.__aenter__()
        return self

    async def stop(self) -> None:
        if self._cm is not None:
            await self._cm.__aexit__(None, None, None)
            self._cm = None
            self.live = None

    async def restart(self) -> None:
        """Close both listeners and reopen the same data directory."""
        await self.stop()
        await self.start()

    @property
    def public_url(self) -> str:
        assert self.live is not None
        return self.live.public_url

    @property
    def admin_url(self) -> str:
        assert self.live is not None
        return self.live.admin_url

    def ports(self) -> tuple[int, int]:
        """The (public, admin) ephemeral port pair of this instance."""
        return urlsplit(self.public_url).port, urlsplit(self.admin_url).port

    def public_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.public_url, trust_env=False)

    def admin_headers(self) -> dict[str, str]:
        # The admin credential file is read only here, in the harness.
        token = (self.data_dir / "admin_token").read_text(encoding="ascii").strip()
        return {"Authorization": f"Bearer {token}"}

    def admin_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.admin_url, headers=self.admin_headers(), trust_env=False
        )

    async def create_game(
        self, admin: httpx.AsyncClient, **config: int
    ) -> tuple[str, dict[str, str]]:
        """POST /admin/api/game; returns (game_id, {letter: seat token})."""
        response = await admin.post(
            "/admin/api/game", json={"config": match_config(**config)}
        )
        assert response.status_code == 201, response.text
        data = response.json()
        tokens = {item["letter"]: item["token"] for item in data["invitations"]}
        return data["game"]["game_id"], tokens

    def bot(self, token: str) -> Bot:
        return Bot(self.public_url, token)

    async def play(
        self,
        tokens: Mapping[str, str],
        scripts: Mapping[str, Sequence[Sequence[int]]],
        join_order: Sequence[str] = ("C", "B", "A"),
    ) -> dict[str, Bot]:
        """Join the seats in the given order, then run all bots to terminal."""
        bots = {letter: Bot(self.public_url, tokens[letter]) for letter in join_order}
        try:
            for letter in join_order:
                await bots[letter].join()
            await asyncio.gather(
                *(bots[letter].play(scripts.get(letter, [])) for letter in join_order)
            )
        finally:
            await asyncio.gather(
                *(bot.close() for bot in bots.values()), return_exceptions=True
            )
        return bots

    async def history(self, game_id: str) -> list[dict[str, Any]]:
        """Full committed public event history (cursor 0, bounded page)."""
        async with self.public_client() as client:
            response = await client.get(
                f"/api/game/{game_id}/events",
                params={"after": 0, "timeout": 0, "limit": 500},
            )
            assert response.status_code == 200, response.text
            return response.json()["events"]

    async def detail(self, game_id: str) -> dict[str, Any]:
        async with self.public_client() as client:
            response = await client.get(f"/api/game/{game_id}")
            assert response.status_code == 200, response.text
            return response.json()

"""One independent scripted player speaking only the public API (API.md)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from typing import Any

import httpx

POLL_SECONDS = 5
PAGE_LIMIT = 500


class Bot:
    """A deterministic test player.

    The bot never touches service or clock internals: every observation is a
    documented public endpoint, and event consumption follows the documented
    exclusive ``after`` cursor page by page, so no event (including chat) is
    skipped. Mutation response heads are never adopted as cursors (API.md).
    """

    def __init__(self, public_url: str, token: str) -> None:
        self.token = token
        self.letter: str | None = None
        self.game_id: str | None = None
        self.cursor = 0
        self.events: list[dict[str, Any]] = []
        self.turn = 0
        self.current_player: str | None = None
        self.status = "waiting"
        self.finished = False
        self.client = httpx.AsyncClient(
            base_url=public_url, trust_env=False, timeout=15.0
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def rebind(self, public_url: str) -> None:
        """Point the bot at a restarted listener on a new ephemeral port."""
        await self.close()
        self.client = httpx.AsyncClient(
            base_url=public_url, trust_env=False, timeout=15.0
        )

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    @property
    def path(self) -> str:
        assert self.game_id is not None
        return f"/api/game/{self.game_id}"

    async def join(self) -> dict[str, Any]:
        """PUT /api/game/join: the credential resolves the seat and game."""
        response = await self.client.put("/api/game/join", headers=self.headers)
        assert response.status_code == 200, response.text
        state = response.json()
        self.letter = state["letter"]
        self.game_id = state["game_id"]
        self.turn = state["turn"]
        self.current_player = state["current_player"]
        self.status = state["status"]
        return state

    async def me(self) -> dict[str, Any]:
        response = await self.client.get(self.path + "/me", headers=self.headers)
        assert response.status_code == 200, response.text
        return response.json()

    async def move(self, turn: int, x: int, y: int) -> httpx.Response:
        return await self.client.post(
            self.path + "/move",
            headers=self.headers,
            json={"turn": turn, "x": x, "y": y},
        )

    async def chat(self, message: str) -> httpx.Response:
        return await self.client.post(
            self.path + "/chat", headers=self.headers, json={"message": message}
        )

    async def poll(self, *, timeout: int = POLL_SECONDS) -> list[dict[str, Any]]:
        """Drain event pages in cursor order and fold the new events."""
        fresh: list[dict[str, Any]] = []
        while True:
            response = await self.client.get(
                self.path + "/events",
                params={"after": self.cursor, "timeout": timeout, "limit": PAGE_LIMIT},
            )
            assert response.status_code == 200, response.text
            page = response.json()
            fresh.extend(page["events"])
            self.cursor = page["last_event_id"]
            if not page["has_more"]:
                break
            timeout = 0
        for event in fresh:
            self._fold(event)
        self.events.extend(fresh)
        return fresh

    def _fold(self, event: dict[str, Any]) -> None:
        kind = event["type"]
        if kind in ("turn_started", "game_resumed"):
            self.turn = event["turn"]
            self.current_player = event["player"]
            self.status = "active"
        elif kind == "game_started":
            self.status = "active"
        elif kind == "game_paused":
            self.status = "paused"
        elif kind == "game_finished":
            self.status = "finished"
            self.finished = True
        elif kind == "game_terminated":
            self.status = "terminated"
            self.finished = True

    async def play(
        self,
        script: Iterable[Sequence[int]] = (),
        *,
        poll_seconds: int = POLL_SECONDS,
        budget: float = 60.0,
    ) -> list[dict[str, Any]]:
        """Play the scripted moves on this seat's turns until terminal."""
        pending = [tuple(move) for move in script]
        last_moved_turn = 0
        async with asyncio.timeout(budget):
            while not self.finished:
                await self.poll(timeout=poll_seconds)
                if (
                    self.status == "active"
                    and self.current_player == self.letter
                    and self.turn > last_moved_turn
                    and pending
                ):
                    x, y = pending.pop(0)
                    response = await self.move(self.turn, x, y)
                    assert response.status_code == 200, response.text
                    last_moved_turn = self.turn
        return self.events

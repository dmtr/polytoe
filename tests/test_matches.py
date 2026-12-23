"""PLAN.md gate 4: deterministic independent HTTP players and full matches.

Bots are test clients (tests.helpers), never strategic server endpoints.
They use only the documented public endpoints; the harness owns admin calls
and advances the fake clock for timeouts. No fixed gameplay sleeps: bots
long-poll the documented /events endpoint and the harness uses bounded
waits only.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from helpers import Arena, match_config, wait_async_until

pytestmark = pytest.mark.anyio

T0S = "2026-01-01T12:00:00Z"
D120 = "2026-01-01T12:02:00Z"  # T0 + turn_timeout_seconds=120
D60 = "2026-01-01T12:01:00Z"

WIN_SCRIPTS = {
    "A": [(0, 0), (1, 0), (2, 0)],
    "B": [(0, 1), (1, 1)],
    "C": [(0, 2), (1, 2)],
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def arena(tmp_path, clock):
    async with Arena(tmp_path / "data", clock) as arena:
        yield arena


def win_events(game_id: str, max_moves: int, last: dict[str, Any]) -> list[dict]:
    """The exact reproducible win-scenario trace from the fixed fake clock."""
    events: list[dict[str, Any]] = [
        {
            "id": 1,
            "at": T0S,
            "type": "game_created",
            "game_id": game_id,
            "config": match_config(max_moves=max_moves),
        },
        {"id": 2, "at": T0S, "type": "player_joined", "player": "C"},
        {"id": 3, "at": T0S, "type": "player_joined", "player": "B"},
        {"id": 4, "at": T0S, "type": "player_joined", "player": "A"},
        {"id": 5, "at": T0S, "type": "game_started"},
        {
            "id": 6,
            "at": T0S,
            "type": "turn_started",
            "turn": 1,
            "player": "A",
            "turn_started_at": T0S,
            "turn_deadline": D120,
        },
    ]
    full_plan = [
        ("A", 0, 0),
        ("B", 0, 1),
        ("C", 0, 2),
        ("A", 1, 0),
        ("B", 1, 1),
        ("C", 1, 2),
        ("A", 2, 0),
    ]
    plan = full_plan[:max_moves]
    event_id = 7
    for index, (player, x, y) in enumerate(plan):
        turn = index + 1
        events.append(
            {
                "id": event_id,
                "at": T0S,
                "type": "move",
                "turn": turn,
                "move_count": turn,
                "player": player,
                "x": x,
                "y": y,
            }
        )
        event_id += 1
        if index == len(plan) - 1:
            events.append({"id": event_id, "at": T0S, **last, "turn": turn})
        else:
            events.append(
                {
                    "id": event_id,
                    "at": T0S,
                    "type": "turn_started",
                    "turn": turn + 1,
                    "player": full_plan[index + 1][0],
                    "turn_started_at": T0S,
                    "turn_deadline": D120,
                }
            )
        event_id += 1
    return events


async def test_win_round_robin_with_cba_join_order(arena):
    """Join C,B,A; A takes (0,0),(1,0),(2,0) and wins on move 7, not a draw."""
    async with arena.admin_client() as admin:
        game_id, tokens = await arena.create_game(admin)
    bots = await arena.play(tokens, WIN_SCRIPTS, join_order=("C", "B", "A"))
    detail = await arena.detail(game_id)
    history = await arena.history(game_id)
    async with arena.public_client() as public:
        board = (await public.get(f"/api/game/{game_id}/board")).json()
    assert detail["status"] == "finished"
    assert detail["result"] == {
        "reason": "line",
        "winner": "A",
        "lines": [{"start": [0, 0], "end": [2, 0]}],
    }
    assert detail["move_count"] == 7 and detail["turn"] == 7
    assert history == win_events(
        game_id,
        7,
        {
            "type": "game_finished",
            "reason": "line",
            "winner": "A",
            "lines": [{"start": [0, 0], "end": [2, 0]}],
        },
    )
    assert board["board"] == ["AAA..", "BB...", "CC...", ".....", "....."]
    for bot in bots.values():
        assert bot.finished
        assert bot.events == history  # documented cursors; nothing skipped
    players = {p["letter"]: p for p in detail["players"]}
    assert players["A"]["moves"] == 3 and players["A"]["longest_line"] == 3
    assert players["B"]["moves"] == 2 and players["C"]["moves"] == 2
    assert all(p["messages"] == 0 for p in players.values())


async def test_capped_draw_at_max_moves_is_not_a_win(arena):
    """Same script with max_moves=6: move_limit draw on C's sixth move."""
    async with arena.admin_client() as admin:
        game_id, tokens = await arena.create_game(admin, max_moves=6)
    bots = await arena.play(tokens, WIN_SCRIPTS, join_order=("C", "B", "A"))
    detail = await arena.detail(game_id)
    history = await arena.history(game_id)
    assert detail["status"] == "finished"
    assert detail["result"] == {"reason": "move_limit", "winner": None, "lines": []}
    assert detail["move_count"] == 6 and detail["turn"] == 6
    assert history == win_events(
        game_id,
        6,
        {"type": "game_finished", "reason": "move_limit", "winner": None, "lines": []},
    )
    assert history[-1]["type"] == "game_finished" and history[-1]["reason"] != "line"
    for bot in bots.values():
        assert bot.events == history


async def test_timeout_elimination_run(arena, clock):
    """Harness-advanced fake clock eliminates A then B; C wins by elimination."""
    async with arena.admin_client() as admin:
        game_id, tokens = await arena.create_game(
            admin, turn_timeout_seconds=60, max_consecutive_timeouts=1
        )
    bots = {letter: arena.bot(tokens[letter]) for letter in "ABC"}
    try:
        for letter in ("C", "B", "A"):
            await bots[letter].join()
        tasks = [asyncio.create_task(bots[letter].play([])) for letter in "ABC"]
        clock.advance(60)  # turn 1 deadline (12:01:00) settles: A eliminated
        assert await wait_async_until(lambda: all(b.turn == 2 for b in bots.values()))
        clock.advance(60)  # turn 2 deadline (12:02:00): B eliminated, C wins
        assert await wait_async_until(lambda: all(b.finished for b in bots.values()))
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
    finally:
        await asyncio.gather(
            *(bot.close() for bot in bots.values()), return_exceptions=True
        )
    detail = await arena.detail(game_id)
    history = await arena.history(game_id)
    assert detail["status"] == "finished"
    assert detail["result"] == {"reason": "elimination", "winner": "C", "lines": []}
    players = {p["letter"]: p for p in detail["players"]}
    assert players["A"]["eliminated"] and players["A"]["consecutive_timeouts"] == 1
    assert players["B"]["eliminated"] and players["B"]["consecutive_timeouts"] == 1
    assert not players["C"]["eliminated"]
    assert history == [
        {
            "id": 1,
            "at": T0S,
            "type": "game_created",
            "game_id": game_id,
            "config": match_config(turn_timeout_seconds=60, max_consecutive_timeouts=1),
        },
        {"id": 2, "at": T0S, "type": "player_joined", "player": "C"},
        {"id": 3, "at": T0S, "type": "player_joined", "player": "B"},
        {"id": 4, "at": T0S, "type": "player_joined", "player": "A"},
        {"id": 5, "at": T0S, "type": "game_started"},
        {
            "id": 6,
            "at": T0S,
            "type": "turn_started",
            "turn": 1,
            "player": "A",
            "turn_started_at": T0S,
            "turn_deadline": D60,
        },
        {
            "id": 7,
            "at": D60,
            "type": "turn_timeout",
            "turn": 1,
            "player": "A",
            "consecutive_timeouts": 1,
        },
        {"id": 8, "at": D60, "type": "player_eliminated", "turn": 1, "player": "A"},
        {
            "id": 9,
            "at": D60,
            "type": "turn_started",
            "turn": 2,
            "player": "B",
            "turn_started_at": D60,
            "turn_deadline": D120,
        },
        {
            "id": 10,
            "at": D120,
            "type": "turn_timeout",
            "turn": 2,
            "player": "B",
            "consecutive_timeouts": 1,
        },
        {"id": 11, "at": D120, "type": "player_eliminated", "turn": 2, "player": "B"},
        {
            "id": 12,
            "at": D120,
            "type": "game_finished",
            "turn": 2,
            "reason": "elimination",
            "winner": "C",
            "lines": [],
        },
    ]
    for bot in bots.values():
        assert bot.events == history


async def test_chat_quota_refill_and_cursor_completeness(arena):
    """Quota exhaustion (429), refill on the seat's next turn, no skipped chat."""
    async with arena.admin_client() as admin:
        game_id, tokens = await arena.create_game(
            admin, max_moves=25, chat_messages_per_round=2
        )
    bots = {letter: arena.bot(tokens[letter]) for letter in "ABC"}
    try:
        for letter in ("C", "B", "A"):
            await bots[letter].join()
        a, b, c = bots["A"], bots["B"], bots["C"]
        response = await a.chat("first from A")
        assert response.status_code == 200
        assert response.json()["chat_messages_remaining"] == 1
        response = await a.chat("second from A")
        assert response.json()["chat_messages_remaining"] == 0
        response = await a.chat("third from A")
        assert response.status_code == 429
        assert response.json()["error"] == "chat_budget_exhausted"
        response = await b.chat("hi from B")
        assert response.status_code == 200
        assert response.json()["chat_messages_remaining"] == 1
        me = await a.me()
        assert me["turn"] == 1 and me["is_my_turn"]
        assert me["chat_messages_remaining"] == 0
        assert (await a.move(1, 0, 0)).status_code == 200
        assert (await b.move(2, 0, 1)).status_code == 200
        assert (await c.move(3, 0, 2)).status_code == 200
        me = await a.me()
        assert me["turn"] == 4 and me["is_my_turn"]
        assert me["chat_messages_remaining"] == 2  # refilled at A's new turn
        response = await a.chat("back for more")
        assert response.status_code == 200
        assert response.json()["chat_messages_remaining"] == 1
        async with arena.admin_client() as admin2:
            terminated = await admin2.post(f"/admin/api/game/{game_id}/terminate")
            assert terminated.status_code == 200
            assert terminated.json()["status"] == "terminated"
        response = await a.chat("after the end")
        assert response.status_code == 409
        assert response.json()["error"] == "game_over"
        for bot in bots.values():
            await bot.poll(timeout=0)
    finally:
        await asyncio.gather(
            *(bot.close() for bot in bots.values()), return_exceptions=True
        )
    history = await arena.history(game_id)
    detail = await arena.detail(game_id)
    assert detail["status"] == "terminated"
    chats = [(e["player"], e["message"]) for e in history if e["type"] == "chat"]
    assert chats == [
        ("A", "first from A"),
        ("A", "second from A"),
        ("B", "hi from B"),
        ("A", "back for more"),
    ]
    for bot in bots.values():
        assert bot.events == history  # cursor-following missed no chat


async def test_restart_pause_resume_then_finish(arena, clock):
    """A restart pauses the active match; admin resume continues to a win."""
    async with arena.admin_client() as admin:
        game_id, tokens = await arena.create_game(admin, max_moves=25)
    bots = {letter: arena.bot(tokens[letter]) for letter in "ABC"}
    try:
        for letter in ("C", "B", "A"):
            await bots[letter].join()
        a, b, c = bots["A"], bots["B"], bots["C"]
        assert (await a.move(1, 0, 0)).status_code == 200
        assert (await b.move(2, 0, 1)).status_code == 200
        await arena.restart()
        detail = await arena.detail(game_id)
        assert detail["status"] == "paused"
        assert detail["turn"] == 3 and detail["current_player"] == "C"
        assert detail["turn_deadline"] is None
        for bot in bots.values():
            await bot.rebind(arena.public_url)
        response = await a.chat("while paused")
        assert response.status_code == 409 and response.json()["error"] == "paused"
        response = await c.move(3, 0, 2)
        assert response.status_code == 409 and response.json()["error"] == "paused"
        async with arena.admin_client() as admin2:
            resumed = await admin2.post(f"/admin/api/game/{game_id}/resume")
            assert resumed.status_code == 200
            body = resumed.json()
            assert body["status"] == "active"
            assert body["turn"] == 3 and body["current_player"] == "C"
            assert body["turn_started_at"] == T0S and body["turn_deadline"] == D120
        assert (await c.move(3, 0, 2)).status_code == 200
        assert (await a.move(4, 1, 0)).status_code == 200
        assert (await b.move(5, 1, 1)).status_code == 200
        assert (await c.move(6, 1, 2)).status_code == 200
        assert (await a.move(7, 2, 0)).status_code == 200
        for bot in bots.values():
            await bot.poll(timeout=0)
    finally:
        await asyncio.gather(
            *(bot.close() for bot in bots.values()), return_exceptions=True
        )
    detail = await arena.detail(game_id)
    history = await arena.history(game_id)
    assert detail["status"] == "finished"
    assert detail["result"] == {
        "reason": "line",
        "winner": "A",
        "lines": [{"start": [0, 0], "end": [2, 0]}],
    }
    kinds = [e["type"] for e in history]
    assert kinds.count("game_paused") == 1
    assert kinds.count("game_resumed") == 1
    paused = next(e for e in history if e["type"] == "game_paused")
    resumed = next(e for e in history if e["type"] == "game_resumed")
    assert paused["reason"] == "restart" and paused["turn"] == 3
    assert resumed["turn"] == 3 and resumed["player"] == "C"
    assert resumed["turn_deadline"] == D120
    for bot in bots.values():
        assert bot.finished
        assert bot.events == history


async def test_failure_paths_during_a_match(arena):
    """Wrong turn, stale turn, bounds, occupied, cursor and terminal errors."""
    async with arena.admin_client() as admin:
        game_id, tokens = await arena.create_game(admin)
    bots = {letter: arena.bot(tokens[letter]) for letter in "ABC"}
    try:
        for letter in ("C", "B", "A"):
            await bots[letter].join()
        a, b, c = bots["A"], bots["B"], bots["C"]
        response = await b.move(1, 0, 0)
        assert response.status_code == 409
        assert response.json()["error"] == "not_your_turn"
        response = await a.move(2, 0, 0)
        assert response.status_code == 409
        assert response.json()["error"] == "stale_turn"
        assert [
            response.json()[key]
            for key in ("expected_turn", "current_turn", "current_player")
        ] == [2, 1, "A"]
        response = await a.move(1, 5, 0)
        assert response.status_code == 422
        assert response.json()["error"] == "out_of_bounds"
        assert (await a.move(1, 0, 0)).status_code == 200
        response = await b.move(2, 0, 0)
        assert response.status_code == 409
        assert response.json()["error"] == "occupied"
        response = await a.move(2, 1, 0)
        assert response.status_code == 409
        assert response.json()["error"] == "not_your_turn"
        response = await a.chat("   ")
        assert response.status_code == 422
        assert response.json()["error"] == "invalid_request"
        response = await a.chat("x" * 501)
        assert response.status_code == 422
        assert response.json()["error"] == "invalid_request"
        async with arena.public_client() as public:
            response = await public.get(f"/api/game/{game_id}/events?after=999")
            assert response.status_code == 400
            assert response.json()["error"] == "invalid_cursor"
        assert (await b.move(2, 0, 1)).status_code == 200
        assert (await c.move(3, 0, 2)).status_code == 200
        assert (await a.move(4, 1, 0)).status_code == 200
        assert (await b.move(5, 1, 1)).status_code == 200
        assert (await c.move(6, 1, 2)).status_code == 200
        assert (await a.move(7, 2, 0)).status_code == 200
        detail = await arena.detail(game_id)
        assert (
            detail["result"]["reason"] == "line" and detail["result"]["winner"] == "A"
        )
        response = await a.move(8, 3, 0)
        assert response.status_code == 409
        assert response.json()["error"] == "game_over"
        response = await a.chat("done")
        assert response.status_code == 409
        assert response.json()["error"] == "game_over"
        rejoined = arena.bot(tokens["A"])
        try:
            state = await rejoined.join()
            assert state["game_id"] == game_id and state["status"] == "finished"
        finally:
            await rejoined.close()
    finally:
        await asyncio.gather(
            *(bot.close() for bot in bots.values()), return_exceptions=True
        )

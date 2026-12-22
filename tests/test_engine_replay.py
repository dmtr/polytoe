"""Replay tests: the public fold reproduces the live projection exactly."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from polytoe.config import GameConfig
from polytoe.engine import Game
from polytoe.errors import EngineError

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
TIMEOUT = timedelta(seconds=120)
DEADLINE = T0 + TIMEOUT
GAME_ID = "550e8400-e29b-41d4-a716-446655440000"


def cfg(**overrides):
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
    return GameConfig.parse(base)


def started(config=None, now=T0):
    game = Game.create(GAME_ID, config or cfg(), now)
    for letter in game.config.seat_letters:
        game.join(letter, now)
    return game


def place(game, letter, x, y, now=T0):
    return game.move(letter, game.turn, x, y, now)


def assert_same_projection(game, replayed):
    assert replayed.summary() == game.summary()
    assert replayed.detail() == game.detail()
    assert replayed.board_view() == game.board_view()
    for letter in sorted(game.seats):
        assert replayed.player_state(letter) == game.player_state(letter)
    assert replayed.events == game.events
    assert replayed.events_after(0) == game.events_after(0)
    assert replayed.last_event_id == game.last_event_id
    assert replayed.marks == game.marks
    assert replayed.outcome == game.outcome


def test_events_after_limit_bounds_the_copy():
    game = started()
    game.join("A", T0)  # already joined: idempotent
    game.move("A", 1, 0, 0, T0)
    assert len(game._events) >= 5
    page = game.events_after(0, limit=2)
    assert [event["id"] for event in page] == [1, 2]
    assert game.events_after(1, limit=0) == []
    with pytest.raises(EngineError) as info:
        game.events_after(0, limit=-1)
    assert info.value.code == "invalid_request"


def replay(game):
    return Game.from_events(game.events)


class TestFoldParity:
    def test_waiting_game(self):
        game = Game.create(GAME_ID, cfg(), T0)
        game.join("B", T0)
        assert_same_projection(game, replay(game))

    def test_line_victory_game(self):
        game = started()
        for letter, x, y in (
            ("A", 0, 0),
            ("B", 0, 1),
            ("C", 0, 2),
            ("A", 1, 0),
            ("B", 1, 1),
            ("C", 1, 2),
            ("A", 2, 0),
        ):
            place(game, letter, x, y)
        assert game.phase == "finished"
        assert_same_projection(game, replay(game))

    def test_chat_and_allowances_fold(self):
        game = started()
        game.chat("B", "hello", T0)
        game.chat("A", "one", T0)
        game.chat("A", "two", T0)
        place(game, "A", 0, 0)
        game.chat("B", "refilled?", T0 + TIMEOUT)
        assert_same_projection(game, replay(game))

    def test_timeout_elimination_game(self):
        game = started()
        now = DEADLINE
        for _ in range(5):
            game.settle(now)
            now += TIMEOUT
        assert game.phase == "finished"
        assert game.outcome["reason"] == "elimination"
        assert_same_projection(game, replay(game))

    def test_pause_resume_game(self):
        game = started()
        place(game, "A", 0, 0)
        game.pause(T0 + timedelta(seconds=30), "restart")
        game.resume(T0 + timedelta(minutes=3))
        place(game, "B", 1, 0, T0 + timedelta(minutes=3))
        assert_same_projection(game, replay(game))

    def test_terminated_game(self):
        game = started()
        place(game, "A", 0, 0)
        game.terminate(DEADLINE)
        assert_same_projection(game, replay(game))

    def test_rejected_actions_leave_replayable_state(self):
        game = started()
        game.chat("A", "one", T0)
        with pytest.raises(EngineError):
            game.move("A", 9, 0, 0, DEADLINE)  # settles a timeout, then fails
        with pytest.raises(EngineError):
            game.chat("B", "x" * 501, DEADLINE)
        with pytest.raises(EngineError):
            place(game, "C", 0, 0)  # not C's turn
        place(game, "B", 4, 4, DEADLINE)
        assert_same_projection(game, replay(game))

    def test_board_full_draw_replay(self):
        game = started(cfg(board_width=3, board_height=3, max_moves=100))
        for letter, x, y in (
            ("A", 0, 0),
            ("B", 1, 0),
            ("C", 2, 1),
            ("A", 2, 0),
            ("B", 0, 1),
            ("C", 0, 2),
            ("A", 1, 1),
            ("B", 1, 2),
            ("C", 2, 2),
        ):
            place(game, letter, x, y)
        assert game.outcome["reason"] == "board_full"
        assert_same_projection(game, replay(game))


class TestStreamValidation:
    def test_empty_stream_is_blank_game(self):
        game = Game.from_events([])
        assert game.last_event_id == 0
        assert game.phase == "waiting"
        assert game.marks == {}

    def test_non_consecutive_ids_rejected(self):
        game = started()
        events = [dict(e) for e in game.events]
        del events[2]
        with pytest.raises(EngineError) as err:
            Game.from_events(events)
        assert err.value.code == "invalid_request"

    def test_ids_must_start_at_one(self):
        game = Game.create(GAME_ID, cfg(), T0)
        events = [dict(e) for e in game.events]
        events[0]["id"] = 2
        with pytest.raises(EngineError):
            Game.from_events(events)

    def test_non_mapping_event_rejected(self):
        with pytest.raises(EngineError):
            Game.from_events(["not-an-event"])

    def test_event_json_round_trip(self):
        import json

        game = started()
        place(game, "A", 0, 0)
        game.chat("B", "glähf © you", T0)
        encoded = json.dumps(game.events)
        decoded = json.loads(encoded)
        assert decoded == game.events
        assert_same_projection(game, Game.from_events(decoded))

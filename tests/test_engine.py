"""Engine rule tests: phases, moves, wins, timeouts, chat, pause and views.

Covers PLAN.md gate 1: non-square boards, boundaries, gaps, no wrap, overlines,
forks, last permitted winning move, full board, draws, alphabetical wrap after
elimination, skipped turns, chat allowance timing, immutable marks, timeouts,
elimination, pause/resume and stable error codes.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from typing import ClassVar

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


def run(game, seq, now=T0):
    """Place a scripted sequence of (letter, x, y) moves."""
    for letter, x, y in seq:
        place(game, letter, x, y, now)


@contextmanager
def expect(code: str, **details) -> Iterator[EngineError | None]:
    with pytest.raises(EngineError) as info:
        yield None
    assert info.value.code == code
    for key, value in details.items():
        assert info.value.details[key] == value


class TestCreationAndJoin:
    def test_create_emits_game_created_with_config(self):
        game = Game.create(GAME_ID, cfg(), T0)
        assert game.phase == "waiting"
        assert game.turn == 0
        assert game.last_event_id == 1
        event = game.events[0]
        assert event["id"] == 1
        assert event["type"] == "game_created"
        assert event["game_id"] == GAME_ID
        assert event["config"] == cfg().to_dict()
        assert event["at"] == "2026-01-01T12:00:00Z"

    def test_create_accepts_uuid_object_and_string(self):
        import uuid

        as_uuid = Game.create(uuid.UUID(GAME_ID), cfg(), T0)
        as_string = Game.create(GAME_ID, cfg(), T0)
        assert as_string.summary()["game_id"] == as_uuid.summary()["game_id"]

    def test_summary_before_start(self):
        game = Game.create(GAME_ID, cfg(), T0)
        view = game.summary()
        assert view["status"] == "waiting"
        assert view["turn"] == 0
        assert view["current_player"] is None
        assert view["turn_started_at"] is None
        assert view["turn_deadline"] is None
        assert view["players_joined"] == 0
        detail = game.detail()
        assert detail["result"] is None
        assert [p["letter"] for p in detail["players"]] == ["A", "B", "C"]

    def test_last_join_starts_turn_one_regardless_of_join_order(self):
        game = Game.create(GAME_ID, cfg(), T0)
        game.join("B", T0)
        game.join("A", T0)
        assert game.phase == "waiting"
        assert game.current_player is None
        game.join("C", T0)
        assert game.phase == "active"
        assert game.turn == 1
        assert game.current_player == "A"
        kinds = [e["type"] for e in game.events]
        assert kinds == [
            "game_created",
            "player_joined",
            "player_joined",
            "player_joined",
            "game_started",
            "turn_started",
        ]
        started_event = game.events[-1]
        assert started_event["turn"] == 1
        assert started_event["player"] == "A"
        assert started_event["turn_started_at"] == "2026-01-01T12:00:00Z"
        assert started_event["turn_deadline"] == "2026-01-01T12:02:00Z"

    def test_join_is_idempotent_in_any_phase(self):
        game = started()
        before = game.last_event_id
        assert game.join("A", T0) == []
        assert game.join("A", DEADLINE) == []
        game.pause(DEADLINE, "admin")
        assert game.join("B", DEADLINE) == []
        assert game.last_event_id == before + 1  # only the pause event

    def test_join_after_termination_rejected(self):
        game = Game.create(GAME_ID, cfg(), T0)
        game.join("A", T0)
        game.terminate(T0)
        with expect("invalid_state"):
            game.join("B", T0)

    def test_unknown_seat_letter_rejected(self):
        game = Game.create(GAME_ID, cfg(), T0)
        with expect("invalid_request"):
            game.join("D", T0)

    def test_explicit_clock_required(self):
        naive = datetime(2026, 1, 1, 12, 0, 0)
        with expect("invalid_request"):
            Game.create(GAME_ID, cfg(), naive)
        with expect("invalid_request"):
            Game.create(GAME_ID, cfg(), "2026-01-01T12:00:00Z")

    def test_non_utc_offset_normalized_to_utc(self):
        offset = timezone(timedelta(hours=2))
        game = Game.create(
            GAME_ID, cfg(), datetime(2026, 1, 1, 14, 0, 0, tzinfo=offset)
        )
        assert game.events[0]["at"] == "2026-01-01T12:00:00Z"


class TestMoves:
    def test_move_emits_move_and_turn_started(self):
        game = started()
        events = place(game, "A", 0, 0)
        assert [e["type"] for e in events] == ["move", "turn_started"]
        assert events[0] == {
            "id": 7,
            "at": "2026-01-01T12:00:00Z",
            "type": "move",
            "turn": 1,
            "move_count": 1,
            "player": "A",
            "x": 0,
            "y": 0,
        }
        assert events[1]["turn"] == 2
        assert events[1]["player"] == "B"
        assert game.move_count == 1
        assert game.marks == {(0, 0): "A"}

    def test_rotation_wraps_alphabetically(self):
        game = started()
        place(game, "A", 0, 0)
        assert game.current_player == "B"
        place(game, "B", 1, 0)
        assert game.current_player == "C"
        place(game, "C", 2, 0)
        assert game.current_player == "A"  # wrap after the last letter
        assert game.turn == 4

    def test_stale_turn_details(self):
        game = started()
        with expect("stale_turn", expected_turn=5, current_turn=1, current_player="A"):
            game.move("A", 5, 0, 0, T0)
        with pytest.raises(EngineError) as info:
            game.move("A", 0, 0, 0, T0)
        body = info.value.to_dict()
        assert body["error"] == "stale_turn"
        assert body["expected_turn"] == 0
        assert body["current_turn"] == 1
        assert body["current_player"] == "A"

    def test_not_your_turn(self):
        game = started()
        with expect("not_your_turn", current_turn=1, current_player="A"):
            game.move("B", 1, 0, 0, T0)

    def test_out_of_bounds(self):
        game = started()
        for x, y in ((-1, 0), (0, -1), (5, 0), (0, 5), (100, 100)):
            with expect("out_of_bounds"):
                game.move("A", 1, x, y, T0)

    def test_occupied_and_marks_immutable(self):
        game = started()
        place(game, "A", 2, 2)
        place(game, "B", 0, 0)
        with expect("occupied"):
            game.move("C", 3, 2, 2, T0)
        with expect("occupied"):
            game.move("C", 3, 0, 0, T0)
        assert game.marks == {(2, 2): "A", (0, 0): "B"}
        assert game.board_view()["board"][2][2] == "A"

    def test_invalid_argument_types(self):
        game = started()
        for turn, x, y in ((1, 0.5, 0), (1, True, 0), ("1", 0, 0), (1, 0, None)):
            with expect("invalid_request"):
                game.move("A", turn, x, y, T0)

    def test_move_in_lobby_rejected(self):
        game = Game.create(GAME_ID, cfg(), T0)
        game.join("A", T0)
        with expect("invalid_state"):
            game.move("A", 1, 0, 0, T0)

    def test_eliminated_seat_cannot_move(self):
        game = started(cfg(max_consecutive_timeouts=1))
        game.settle(DEADLINE)
        assert game.seats["A"].eliminated
        with expect("eliminated"):
            game.move("A", 3, 4, 4, DEADLINE)


class TestWins:
    def test_horizontal_win(self):
        game = started()
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 0, 1),
                ("C", 0, 2),
                ("A", 1, 0),
                ("B", 1, 1),
                ("C", 1, 2),
                ("A", 2, 0),
            ],
        )
        events = game.events[-2:]
        assert [e["type"] for e in events] == ["move", "game_finished"]
        finished = events[1]
        assert finished["turn"] == 7
        assert finished["reason"] == "line"
        assert finished["winner"] == "A"
        assert finished["lines"] == [{"start": [0, 0], "end": [2, 0]}]
        assert game.phase == "finished"
        assert game.summary()["status"] == "finished"
        assert game.detail()["result"] == {
            "reason": "line",
            "winner": "A",
            "lines": [{"start": [0, 0], "end": [2, 0]}],
        }

    def test_vertical_win(self):
        game = started()
        run(
            game,
            [
                ("A", 1, 0),
                ("B", 4, 4),
                ("C", 4, 3),
                ("A", 1, 1),
                ("B", 0, 4),
                ("C", 3, 4),
                ("A", 1, 2),
            ],
        )
        assert game.outcome["lines"] == [{"start": [1, 0], "end": [1, 2]}]

    def test_diagonal_wins(self):
        for a_marks, expected in (
            (((2, 0), (1, 1), (0, 2)), {"start": [0, 2], "end": [2, 0]}),
            (((0, 0), (1, 1), (2, 2)), {"start": [0, 0], "end": [2, 2]}),
        ):
            game = started()
            seq = []
            fillers = iter([(4, 4), (4, 3), (3, 4), (4, 2), (4, 1), (3, 3)])
            for i, mark in enumerate(a_marks):
                seq.append(("A", *mark))
                if i < len(a_marks) - 1:
                    seq.append(("B", *next(fillers)))
                    seq.append(("C", *next(fillers)))
            run(game, seq)
            assert game.phase == "finished"
            assert game.outcome["lines"] == [expected]

    def test_overline_wins_with_full_run_endpoints(self):
        game = started()
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 4, 1),
                ("C", 3, 1),
                ("A", 1, 0),
                ("B", 4, 2),
                ("C", 3, 2),
                ("A", 3, 0),
                ("B", 2, 3),
                ("C", 2, 4),
                ("A", 2, 0),
            ],
        )
        assert game.phase == "finished"
        assert game.outcome["reason"] == "line"
        assert game.outcome["lines"] == [{"start": [0, 0], "end": [3, 0]}]

    def test_fork_returns_all_simultaneous_lines_in_direction_order(self):
        game = started()
        run(
            game,
            [
                ("A", 1, 0),
                ("B", 4, 0),
                ("C", 4, 1),
                ("A", 2, 0),
                ("B", 3, 3),
                ("C", 3, 4),
                ("A", 0, 1),
                ("B", 4, 4),
                ("C", 2, 4),
                ("A", 0, 2),
                ("B", 3, 1),
                ("C", 4, 2),
                ("A", 0, 0),
            ],
        )
        assert game.phase == "finished"
        assert game.outcome["lines"] == [
            {"start": [0, 0], "end": [2, 0]},
            {"start": [0, 0], "end": [0, 2]},
        ]

    def test_gap_is_not_a_win(self):
        game = started()
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 4, 4),
                ("C", 4, 3),
                ("A", 2, 0),
            ],
        )
        assert game.phase == "active"
        assert game.seats["A"].longest_line == 1

    def test_no_wrap_across_board_edges(self):
        game = started(cfg(board_width=3, board_height=3, max_moves=100))
        run(
            game,
            [
                ("A", 2, 0),
                ("B", 1, 1),
                ("C", 0, 1),
                ("A", 0, 0),
                ("B", 1, 0),
                ("C", 2, 1),
                ("A", 1, 2),
            ],
        )
        assert game.phase == "active"
        assert game.seats["A"].longest_line == 1

    def test_winning_move_on_last_permitted_move_wins(self):
        # Gate 4 scenario: win_length=3, max_moves=7, A wins on move 7.
        game = started(cfg(max_moves=7))
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 0, 1),
                ("C", 0, 2),
                ("A", 1, 0),
                ("B", 1, 1),
                ("C", 1, 2),
                ("A", 2, 0),
            ],
        )
        assert game.phase == "finished"
        assert game.outcome["reason"] == "line"
        assert game.outcome["winner"] == "A"
        assert game.move_count == 7

    def test_non_square_vertical_win_and_bounds(self):
        game = started(cfg(board_width=3, board_height=5, win_length=5, max_moves=100))
        with expect("out_of_bounds"):
            game.move("A", 1, 3, 0, T0)
        run(
            game,
            [
                ("A", 1, 0),
                ("B", 0, 0),
                ("C", 2, 0),
                ("A", 1, 1),
                ("B", 0, 1),
                ("C", 2, 1),
                ("A", 1, 2),
                ("B", 0, 2),
                ("C", 2, 2),
                ("A", 1, 3),
                ("B", 0, 3),
                ("C", 2, 3),
                ("A", 1, 4),
            ],
        )
        assert game.phase == "finished"
        assert game.outcome["lines"] == [{"start": [1, 0], "end": [1, 4]}]

    def test_non_square_horizontal_win_and_bounds(self):
        game = started(cfg(board_width=5, board_height=3, win_length=5, max_moves=100))
        with expect("out_of_bounds"):
            game.move("A", 1, 0, 3, T0)
        with expect("out_of_bounds"):
            game.move("A", 1, 5, 0, T0)
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 0, 1),
                ("C", 0, 2),
                ("A", 1, 0),
                ("B", 1, 1),
                ("C", 1, 2),
                ("A", 2, 0),
                ("B", 2, 1),
                ("C", 2, 2),
                ("A", 3, 0),
                ("B", 3, 1),
                ("C", 3, 2),
                ("A", 4, 0),
            ],
        )
        assert game.phase == "finished"
        assert game.outcome["lines"] == [{"start": [0, 0], "end": [4, 0]}]

    def test_longest_line_tracks_maximal_runs_without_winning(self):
        game = started(cfg(win_length=5))
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 4, 4),
                ("C", 2, 2),
                ("A", 1, 0),
                ("B", 0, 4),
                ("C", 2, 3),
                ("A", 2, 0),
                ("B", 2, 4),
                ("C", 3, 3),
                ("A", 3, 0),
            ],
        )
        assert game.phase == "active"
        players = {p["letter"]: p for p in game.detail()["players"]}
        assert players["A"]["longest_line"] == 4
        assert players["B"]["longest_line"] == 1
        assert players["C"]["longest_line"] == 2
        assert players["A"]["moves"] == 4
        assert players["B"]["moves"] == 3
        assert players["C"]["moves"] == 3


class TestDraws:
    def _fill_3x3_without_winner(self, game):
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 1, 0),
                ("C", 2, 1),
                ("A", 2, 0),
                ("B", 0, 1),
                ("C", 0, 2),
                ("A", 1, 1),
                ("B", 1, 2),
                ("C", 2, 2),
            ],
        )

    def test_full_board_draw(self):
        game = started(cfg(board_width=3, board_height=3, max_moves=100))
        self._fill_3x3_without_winner(game)
        assert game.phase == "finished"
        assert game.outcome == {"reason": "board_full", "winner": None, "lines": []}
        assert game.move_count == 9

    def test_move_limit_draw(self):
        game = started(cfg(board_width=3, board_height=3, max_moves=5))
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 1, 0),
                ("C", 2, 1),
                ("A", 2, 0),
                ("B", 0, 1),
            ],
        )
        assert game.phase == "finished"
        assert game.outcome == {"reason": "move_limit", "winner": None, "lines": []}

    def test_move_limit_chosen_when_both_apply(self):
        game = started(cfg(board_width=3, board_height=3, max_moves=9))
        self._fill_3x3_without_winner(game)
        assert game.outcome["reason"] == "move_limit"


class TestTimeoutsAndElimination:
    def test_timeout_advances_without_mark(self):
        game = started()
        events = game.settle(DEADLINE)
        assert [e["type"] for e in events] == ["turn_timeout", "turn_started"]
        assert events[0]["turn"] == 1
        assert events[0]["player"] == "A"
        assert events[0]["consecutive_timeouts"] == 1
        assert events[1]["turn"] == 2
        assert events[1]["player"] == "B"
        assert game.move_count == 0
        assert game.marks == {}
        assert game.seats["A"].consecutive_timeouts == 1

    def test_settle_before_deadline_is_noop(self):
        game = started()
        assert game.settle(DEADLINE - timedelta(microseconds=1)) == []
        assert game.last_event_id == 6
        assert game.settle(T0) == []

    def test_timeout_wins_race_at_deadline(self):
        game = started()
        with expect("stale_turn", current_turn=2, current_player="B"):
            game.move("A", 1, 0, 0, DEADLINE)
        kinds = [e["type"] for e in game.events]
        assert kinds[-2:] == ["turn_timeout", "turn_started"]
        assert game.marks == {}
        assert game.seats["A"].consecutive_timeouts == 1

    def test_chat_settles_due_timeout_before_validating(self):
        game = started(cfg(max_consecutive_timeouts=1))
        with expect("eliminated"):
            game.chat("A", "hello", DEADLINE + TIMEOUT)
        kinds = [e["type"] for e in game.events]
        assert kinds[-3:] == ["turn_timeout", "player_eliminated", "turn_started"]
        assert "chat" not in kinds

    def test_move_strictly_before_deadline_still_accepted(self):
        game = started()
        just_before = DEADLINE - timedelta(microseconds=1)
        place(game, "A", 0, 0, just_before)
        assert game.marks == {(0, 0): "A"}

    def test_new_deadline_runs_from_actual_turn_start(self):
        game = started()
        late = DEADLINE + timedelta(hours=3)
        game.settle(late)
        assert game.events[-1]["turn_deadline"] == "2026-01-01T15:04:00Z"
        # One wake settles one deadline: no cascaded missed turns.
        assert [e["type"] for e in game.events].count("turn_timeout") == 1
        assert game.settle(late + timedelta(seconds=1)) == []

    def test_misses_reset_on_successful_move(self):
        game = started()
        game.settle(DEADLINE)
        assert game.seats["A"].consecutive_timeouts == 1
        place(game, "B", 0, 0, DEADLINE)
        place(game, "C", 1, 0, DEADLINE)
        place(game, "A", 2, 0, DEADLINE)
        assert game.seats["A"].consecutive_timeouts == 0

    def test_elimination_at_threshold_then_last_active_wins(self):
        game = started()
        now = DEADLINE
        for player, turn in (("A", 1), ("B", 2), ("C", 3)):
            assert game.current_player == player
            assert game.turn == turn
            assert [e["type"] for e in game.settle(now)] == [
                "turn_timeout",
                "turn_started",
            ]
            now += TIMEOUT
        # Turn 4: A reaches the threshold of 2 and is eliminated.
        assert game.current_player == "A"
        events = game.settle(now)
        assert [e["type"] for e in events] == [
            "turn_timeout",
            "player_eliminated",
            "turn_started",
        ]
        assert game.seats["A"].eliminated
        assert game.phase == "active"
        now += TIMEOUT
        # Turn 5: B reaches the threshold; only C remains and wins.
        assert game.current_player == "B"
        events = game.settle(now)
        assert [e["type"] for e in events] == [
            "turn_timeout",
            "player_eliminated",
            "game_finished",
        ]
        assert game.phase == "finished"
        assert game.outcome == {"reason": "elimination", "winner": "C", "lines": []}
        assert game.seats["A"].consecutive_timeouts == 2
        assert game.seats["B"].consecutive_timeouts == 2
        assert game.seats["C"].consecutive_timeouts == 1

    def test_eliminated_marks_survive(self):
        game = started(cfg(max_consecutive_timeouts=1))
        run(game, [("A", 0, 0), ("B", 1, 0), ("C", 2, 0)])
        game.settle(DEADLINE)  # turn 4: A eliminated
        assert game.seats["A"].eliminated
        assert game.marks == {(0, 0): "A", (1, 0): "B", (2, 0): "C"}
        assert game.board_view()["board"][0][:3] == "ABC"

    def test_wrap_and_skip_after_elimination(self):
        game = started(cfg(max_consecutive_timeouts=1))
        run(game, [("A", 0, 0), ("B", 1, 0), ("C", 2, 0)])
        game.settle(DEADLINE)  # turn 4: A eliminated, advance to B
        assert game.turn == 5
        assert game.current_player == "B"
        place(game, "B", 3, 0)
        assert game.current_player == "C"
        place(game, "C", 4, 0)
        # Wrap past C reaches A first alphabetically, skips it, lands on B.
        assert game.turn == 7
        assert game.current_player == "B"
        with expect("not_your_turn"):
            game.move("C", 7, 0, 1, T0)
        assert game.phase == "active"

    def test_terminal_game_rejects_moves_and_timeouts(self):
        game = started(cfg(max_moves=1))
        place(game, "A", 0, 0)
        with expect("game_over"):
            game.move("B", 2, 1, 0, DEADLINE)
        assert game.settle(DEADLINE + TIMEOUT) == []


class TestPauseResumeTerminate:
    def test_pause_blocks_moves_chat_and_misses(self):
        game = started()
        game.pause(T0, "admin")
        assert game.phase == "paused"
        assert game.events[-1]["type"] == "game_paused"
        with expect("paused"):
            game.move("A", 1, 0, 0, DEADLINE + TIMEOUT)
        with expect("paused"):
            game.chat("A", "hi", DEADLINE + TIMEOUT)
        assert game.settle(DEADLINE + TIMEOUT) == []
        assert game.seats["A"].consecutive_timeouts == 0
        view = game.summary()
        assert view["status"] == "paused"
        assert view["current_player"] == "A"
        assert view["turn_deadline"] is None

    def test_restart_pause_reason(self):
        game = started()
        events = game.pause(T0, "restart")
        assert events[0]["reason"] == "restart"
        with expect("invalid_request"):
            game.pause(T0, "maintenance")

    def test_resume_keeps_turn_with_fresh_deadline(self):
        game = started()
        game.pause(T0 + timedelta(seconds=30), "admin")
        resume_at = T0 + timedelta(minutes=10)
        events = game.resume(resume_at)
        assert [e["type"] for e in events] == ["game_resumed"]
        assert events[0]["turn"] == 1
        assert events[0]["player"] == "A"
        assert events[0]["turn_started_at"] == "2026-01-01T12:10:00Z"
        assert events[0]["turn_deadline"] == "2026-01-01T12:12:00Z"
        assert game.phase == "active"
        # Pre-pause decision on the unchanged turn is still eligible.
        place(game, "A", 0, 0, resume_at)
        assert game.marks == {(0, 0): "A"}

    def test_resume_no_chat_refill_and_no_miss_reset(self):
        game = started()
        game.chat("A", "one", T0)
        game.chat("A", "two", T0)
        game.settle(DEADLINE)  # A miss 1; turn moves to B
        place(game, "B", 0, 0, DEADLINE)
        game.pause(T0 + timedelta(seconds=150), "admin")
        game.resume(T0 + timedelta(minutes=5))
        assert game.seats["A"].consecutive_timeouts == 1
        # A has 1 allowance left; resume must not refill it.
        game.chat("A", "three", T0 + timedelta(minutes=5))
        with expect("chat_budget_exhausted"):
            game.chat("A", "four", T0 + timedelta(minutes=5))
        # A fresh timeout after resume still accrues to the current player.
        game.settle(T0 + timedelta(minutes=7))
        assert game.seats["C"].consecutive_timeouts == 1

    def test_pause_resume_phase_guards(self):
        waiting = Game.create(GAME_ID, cfg(), T0)
        with expect("invalid_state"):
            waiting.pause(T0, "admin")
        game = started()
        with expect("invalid_state"):
            game.resume(T0)
        game.pause(T0, "admin")
        with expect("invalid_state"):
            game.pause(T0, "admin")
        game.resume(T0 + TIMEOUT)
        game.pause(T0 + 2 * TIMEOUT, "admin")
        game.terminate(T0 + timedelta(hours=1))
        with expect("invalid_state"):
            game.pause(T0 + timedelta(hours=2), "admin")
        with expect("game_over"):
            game.terminate(T0 + timedelta(hours=2))
        with expect("invalid_state"):
            game.resume(T0 + timedelta(hours=2))

    def test_terminate_unfinished_states(self):
        waiting = Game.create(GAME_ID, cfg(), T0)
        events = waiting.terminate(T0)
        assert events[0]["type"] == "game_terminated"
        assert events[0]["turn"] == 0
        assert waiting.phase == "terminated"
        assert waiting.detail()["result"] == {
            "reason": "admin",
            "winner": None,
            "lines": [],
        }
        active = started()
        active.terminate(DEADLINE)
        assert active.phase == "terminated"
        paused = started()
        paused.pause(T0, "admin")
        paused.terminate(DEADLINE)
        assert paused.phase == "terminated"

    def test_terminal_state_summary(self):
        game = started()
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 1, 0),
                ("C", 2, 0),
                ("A", 0, 1),
                ("B", 1, 1),
                ("C", 2, 1),
                ("A", 0, 2),
            ],
        )
        view = game.detail()
        assert view["status"] == "finished"
        assert view["current_player"] is None
        assert view["turn_deadline"] is None
        assert view["turn"] == 7
        assert view["move_count"] == 7
        assert view["result"]["winner"] == "A"


class TestChat:
    def test_chat_lifecycle_and_allowance_timing(self):
        game = started()
        # Everyone starts with the full allowance.
        assert {
            letter: seat.chat_messages_remaining for letter, seat in game.seats.items()
        } == {
            "A": 3,
            "B": 3,
            "C": 3,
        }
        events = game.chat("B", "hello from B", T0)
        assert events[0] == {
            "id": 7,
            "at": "2026-01-01T12:00:00Z",
            "type": "chat",
            "turn": 1,
            "player": "B",
            "message": "hello from B",
        }
        assert game.seats["B"].chat_messages_remaining == 2
        assert game.seats["B"].messages == 1
        for message in ("one", "two", "three"):
            game.chat("A", message, T0)
        with expect("chat_budget_exhausted"):
            game.chat("A", "four", T0)
        assert game.seats["A"].messages == 3
        assert game.seats["A"].chat_messages_remaining == 0
        place(game, "A", 0, 0)  # turn 2: B is the incoming seat
        # B's first turn resets B even though B chatted before it.
        assert game.seats["B"].chat_messages_remaining == 3
        # Only the incoming seat refills; A stays exhausted.
        assert game.seats["A"].chat_messages_remaining == 0
        place(game, "B", 1, 0)  # turn 3: C
        place(game, "C", 2, 0)  # turn 4: A refilled
        assert game.seats["A"].chat_messages_remaining == 3

    def test_only_successful_messages_consume_allowance(self):
        game = started()
        for message in ("1", "2", "3"):
            game.chat("A", message, T0)
        with expect("chat_budget_exhausted"):
            game.chat("A", "over", T0)
        with expect("invalid_request"):
            game.chat("A", "x" * 501, T0)
        assert game.seats["A"].messages == 3
        assert game.seats["A"].chat_messages_remaining == 0

    def test_blank_and_overlength_rejected_verbatim_preserved(self):
        game = started()
        for blank in ("", "   ", "\t\n ", "\u00a0"):
            with expect("invalid_request"):
                game.chat("A", blank, T0)
        with expect("invalid_request"):
            game.chat("A", "x" * 501, T0)
        assert game.seats["A"].messages == 0
        game.chat("A", "x" * 500, T0)
        event = game.chat("A", "  keep my spaces  ", T0)[0]
        assert event["message"] == "  keep my spaces  "
        assert game.seats["A"].messages == 2

    def test_chat_phase_and_seat_guards(self):
        lobby = Game.create(GAME_ID, cfg(), T0)
        lobby.join("A", T0)
        with expect("invalid_state"):
            lobby.chat("A", "hi", T0)
        game = started()
        with expect("invalid_request"):
            game.chat("D", "hi", T0)
        with expect("invalid_request"):
            game.chat("A", 123, T0)
        paused = started()
        paused.pause(T0, "admin")
        with expect("paused"):
            paused.chat("A", "hi", T0)
        finished = started(cfg(max_moves=1))
        place(finished, "A", 0, 0)
        with expect("game_over"):
            finished.chat("B", "hi", T0)

    def test_eliminated_seat_cannot_chat(self):
        game = started(cfg(max_consecutive_timeouts=1))
        game.settle(DEADLINE)
        with expect("eliminated"):
            game.chat("A", "still here", DEADLINE)

    def test_player_state_view(self):
        game = started()
        game.chat("B", "hello", T0)
        view = game.player_state("A")
        assert view["letter"] == "A"
        assert view["is_my_turn"] is True
        assert view["chat_messages_remaining"] == 3
        assert view["chat_max_length"] == 500
        assert view["joined"] is True
        assert view["eliminated"] is False
        assert game.player_state("B")["is_my_turn"] is False
        game.pause(T0, "admin")
        assert game.player_state("A")["is_my_turn"] is False


class TestViews:
    SUMMARY_KEYS: ClassVar[set[str]] = {
        "game_id",
        "created_at",
        "status",
        "players_joined",
        "max_players",
        "move_count",
        "max_moves",
        "turn",
        "current_player",
        "turn_started_at",
        "turn_deadline",
        "last_event_id",
    }
    PLAYER_FIELDS: ClassVar[set[str]] = {
        "letter",
        "joined",
        "eliminated",
        "consecutive_timeouts",
        "moves",
        "messages",
        "longest_line",
    }

    def test_summary_is_exactly_the_base_documented_keys(self):
        game = started()
        view = game.summary()
        assert set(view) == self.SUMMARY_KEYS
        assert view["players_joined"] == 3
        assert view["max_players"] == 3
        assert view["turn_deadline"] == "2026-01-01T12:02:00Z"
        assert view["last_event_id"] == 6

    def test_detail_is_summary_plus_config_players_result(self):
        game = started()
        view = game.detail()
        assert set(view) == self.SUMMARY_KEYS | {"config", "players", "result"}
        assert view["config"] == cfg().to_dict()
        assert view["result"] is None
        assert [p["letter"] for p in view["players"]] == ["A", "B", "C"]
        assert set(view["players"][0]) == self.PLAYER_FIELDS

    def test_board_view_is_summary_plus_board_fields_only(self):
        game = started()
        place(game, "A", 1, 1)
        place(game, "B", 3, 2)
        view = game.board_view()
        assert set(view) == self.SUMMARY_KEYS | {
            "width",
            "height",
            "win_length",
            "board",
        }
        assert view["width"] == 5
        assert view["height"] == 5
        assert view["win_length"] == 3
        assert view["board"] == [
            ".....",
            ".A...",
            "...B.",
            ".....",
            ".....",
        ]
        assert view["move_count"] == 2

    def test_player_state_is_summary_plus_seat_fields_only(self):
        game = started()
        game.chat("B", "hello", T0)
        view = game.player_state("A")
        assert set(view) == self.SUMMARY_KEYS | {
            "letter",
            "joined",
            "eliminated",
            "is_my_turn",
            "consecutive_timeouts",
            "chat_messages_remaining",
            "chat_max_length",
        }
        assert view["letter"] == "A"
        assert view["is_my_turn"] is True
        assert view["chat_messages_remaining"] == 3
        assert view["chat_max_length"] == 500
        assert game.player_state("B")["is_my_turn"] is False
        game.pause(T0, "admin")
        assert game.player_state("A")["is_my_turn"] is False

    def test_event_ids_consecutive_per_game(self):
        game = started()
        place(game, "A", 0, 0)
        game.chat("B", "hi", T0)
        game.settle(DEADLINE + TIMEOUT)
        assert [e["id"] for e in game.events] == list(range(1, len(game.events) + 1))
        assert game.last_event_id == len(game.events)


class TestMutationIsolation:
    """Returned views and event records must never rewrite committed facts."""

    @staticmethod
    def _finished_game():
        # A wins on turn 7 with one nested line segment.
        game = started()
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 0, 1),
                ("C", 0, 2),
                ("A", 1, 0),
                ("B", 1, 1),
                ("C", 1, 2),
                ("A", 2, 0),
            ],
        )
        return game

    @staticmethod
    def _snapshot(game):
        return {
            "summary": game.summary(),
            "detail": game.detail(),
            "events": game.events,
        }

    def test_mutating_result_never_changes_next_snapshot_or_replay(self):
        game = self._finished_game()
        before = self._snapshot(game)
        result = game.detail()["result"]
        result["winner"] = "C"
        result["lines"].append({"start": [9, 9], "end": [9, 9]})
        assert game.detail() == before["detail"]
        assert game.summary() == before["summary"]
        replayed = Game.from_events(before["events"])
        assert replayed.detail()["result"]["winner"] == "A"
        assert game.outcome["winner"] == "A"

    def test_mutating_returned_views_never_changes_state(self):
        game = started()
        place(game, "A", 1, 1)
        before = self._snapshot(game)
        for view in (
            game.summary(),
            game.detail(),
            game.board_view(),
            game.player_state("A"),
        ):
            view["status"] = "finished"
            view["move_count"] = 999
        board = game.board_view()
        board["board"].append("XXX")
        board["board"][0] = "ZZZZZ"
        players = game.detail()["players"]
        players.append({"letter": "Z"})
        config = game.detail()["config"]
        config["board_width"] = 999
        assert self._snapshot(game) == before
        assert game.marks == {(1, 1): "A"}

    def test_mutating_move_return_values_never_rewrites_history(self):
        game = started()
        events = place(game, "A", 0, 0)
        events[0]["x"] = 99
        events[0]["y"] = 99
        events[1]["player"] = "C"
        assert game.events[0]["type"] == "game_created"
        assert game.events[-2]["x"] == 0
        assert game.events[-1]["player"] == "B"
        assert game.marks == {(0, 0): "A"}
        replayed = Game.from_events(game.events)
        assert replayed.marks == {(0, 0): "A"}
        assert replayed.events == game.events

    def test_mutating_nested_lines_of_winning_move_never_rewrites_log(self):
        game = started()
        run(
            game,
            [
                ("A", 0, 0),
                ("B", 0, 1),
                ("C", 0, 2),
                ("A", 1, 0),
                ("B", 1, 1),
                ("C", 1, 2),
            ],
        )
        events = place(game, "A", 2, 0)  # the winning move
        before = self._snapshot(game)
        finished = events[-1]
        assert finished["type"] == "game_finished"
        finished["lines"][0]["start"][0] = 99
        finished["lines"].clear()
        assert self._snapshot(game) == before
        assert game.events == before["events"]
        assert (
            Game.from_events(game.events).detail()["result"]
            == before["detail"]["result"]
        )

    def test_mutating_chat_return_never_rewrites_transcript(self):
        game = started()
        event = game.chat("B", "hello", T0)[0]
        event["message"] = "goodbye"
        event["id"] = 999
        assert game.events[-1]["id"] == 7
        assert game.events[-1]["message"] == "hello"
        replayed = Game.from_events(game.events)
        assert replayed.seats["B"].messages == 1
        assert replayed.events[-1]["message"] == "hello"

    def test_mutating_join_pause_resume_returns_isolated(self):
        game = Game.create(GAME_ID, cfg(), T0)
        created = game.events[0]
        joined = game.join("A", T0)[0]
        joined["player"] = "C"
        assert game.events[1]["player"] == "A"
        assert created["type"] == "game_created"
        created["config"]["max_moves"] = 1
        assert game.config.max_moves == 25
        game.join("B", T0)
        game.join("C", T0)
        paused = game.pause(T0, "restart")[0]
        paused["reason"] = "admin"
        assert game.events[-1]["reason"] == "restart"
        resumed = game.resume(T0 + TIMEOUT)[0]
        resumed["turn"] = 99
        assert game.events[-1]["turn"] == 1
        terminated = game.terminate(T0 + 2 * TIMEOUT)[0]
        terminated["turn"] = 99
        assert game.events[-1]["turn"] == 1
        replayed = Game.from_events(game.events)
        assert replayed.events == game.events
        assert replayed.summary() == game.summary()

    def test_mutating_timeout_settle_return_is_isolated(self):
        game = started()
        events = game.settle(DEADLINE)
        assert [e["type"] for e in events] == ["turn_timeout", "turn_started"]
        events[0]["consecutive_timeouts"] = 99
        events[1]["player"] = "C"
        assert game.events[-2]["consecutive_timeouts"] == 1
        assert game.events[-1]["player"] == "B"
        assert game.seats["A"].consecutive_timeouts == 1
        assert Game.from_events(game.events).seats["A"].consecutive_timeouts == 1

    def test_mutating_exposed_history_never_rewrites_log(self):
        game = self._finished_game()
        before = self._snapshot(game)
        history = game.events
        history[0]["config"]["win_length"] = 2
        history[-1]["winner"] = "B"
        del history[2:]
        assert game.events == before["events"]
        assert game.config.win_length == 3
        assert game.outcome["winner"] == "A"
        assert game.detail() == before["detail"]

    def test_mutating_replay_input_never_alters_replayed_game(self):
        source = self._finished_game()
        events = source.events
        replayed = Game.from_events(events)
        assert replayed.summary() == source.summary()
        # Mutate the input stream and its nested structures afterwards.
        events[0]["config"]["board_width"] = 1
        events[-1]["lines"][0]["end"] = [9, 9]
        events.append({"id": 999, "type": "chat"})
        assert replayed.events == source.events
        assert replayed.config.board_width == 5
        assert replayed.outcome["lines"] == [{"start": [0, 0], "end": [2, 0]}]
        assert replayed.summary() == source.summary()

    def test_events_after_returns_detached_suffix_only(self):
        game = self._finished_game()
        assert [e["id"] for e in game.events_after(0)] == [e["id"] for e in game.events]
        tail = game.events_after(6)  # ids 7..: the first move effects
        assert [e["id"] for e in tail] == list(range(7, len(game.events) + 1))
        tail[0]["x"] = 99
        tail[-1]["lines"].clear()
        assert game.events[6]["x"] == 0
        assert game.events[-1]["lines"] == [{"start": [0, 0], "end": [2, 0]}]
        assert game.events_after(0) == game.events
        assert game.events_after(len(game.events)) == []
        for bad in (-1, "0", 1.0, True):
            with expect("invalid_request"):
                game.events_after(bad)

    def test_timeout_before_rejection_is_persistable_via_events_after(self):
        # Service pattern: a rejected action that first settles a due
        # deadline returns nothing, but events_after(cursor) yields exactly
        # the committed timeout events for persistence.
        game = started(cfg(max_consecutive_timeouts=1))
        cursor = game.last_event_id
        with expect("eliminated"):
            game.move("A", 1, 0, 0, DEADLINE)
        committed = game.events_after(cursor)
        assert [e["type"] for e in committed] == [
            "turn_timeout",
            "player_eliminated",
            "turn_started",
        ]
        replayed = Game.from_events(game.events)
        assert replayed.summary() == game.summary()
        assert replayed.board_view() == game.board_view()
        assert replayed.events_after(cursor) == committed

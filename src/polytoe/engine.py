"""Pure deterministic Polytoe engine: rules, events and public fold.

Implements DESIGN.md state machine and API.md event/view shapes with no I/O,
no clocks and no randomness: creation takes an explicit game UUID and every
decision method takes an explicit timezone-aware UTC ``now``.

Service integration contract (phase 2 worker):

- Create games with ``Game.create(game_id, config, now)``; the service owns
  UUID generation, credentials, the admin name/labels and storage.
- Call ``game.settle(now)`` whenever a deadline may be due (scheduler wake or
  before serving a request). ``move()``/``chat()`` also settle first internally,
  so timeout effects are already committed to the projection even when the
  submitted action is then rejected with ``EngineError``; persist those newly
  committed events and the projection in one transaction, notify only after
  commit.
- The decision methods return only the newly committed events, as detached
  records: mutating a returned event or view can never rewrite the private
  append-only log (``game._events``, ids consecutive from 1 per game) nor the
  projection. Persist per action by appending the returned records (constant
  per turn); never copy or re-read the whole history per action.
- ``game.events_after(cursor)`` is the efficient detached read of the events
  with ids greater than ``cursor`` (``0`` means the full stream): it copies
  only the requested suffix, not the log. Use it for incremental persistence
  and for the timeout-before-rejection case: when a submitted action settles a
  due deadline and is then rejected with ``EngineError``, the timeout events
  are already in the log after the caller's cursor even though the rejected
  call returned nothing — re-read ``events_after(last_persisted_id)`` and
  persist what it returns. ``game.events`` is a detached full-stream snapshot
  (O(n) per access) kept for replay seeds and tests.
- Event ids are integral per-game cursors; ``at`` timestamps are UTC RFC 3339
  strings with ``Z``. Never write an event without folding it, and never fold
  an event this module did not emit (or ``from_events`` did not detach).
- Decisions are separated from replay: every state change goes through
  ``Game._apply`` (the fold step), and ``Game.from_events(events)`` replays a
  committed stream into an equivalent projection, storing detached copies so
  later mutation of the input cannot alter the replayed game. Keep a parity
  check that folding the persisted stream reproduces the persisted projection.
- ``summary()`` is the API.md **Summary** base view (twelve keys, nothing
  more). ``detail()`` is the GET G game-detail body (Summary plus ``config``,
  ``players`` and ``result``); ``board_view()`` is GET G/board (Summary plus
  ``width``, ``height``, ``win_length``, ``board``); ``player_state(letter)``
  is GET G/me (Summary plus the seven per-seat fields). All four produce
  fresh JSON-ready public dicts per API.md; private data must never be added
  and returned structures must never alias internal state.
- Turn advancement is O(active-seat scan), win/longest-line detection walks
  only the four runs through the new mark, and the board is stored sparsely;
  nothing scans the whole board or event history per turn.

Validation order for ``move``/``chat``: settle due deadline, then argument
shape, then phase, then seat, then turn/budget, then content. Chat content is
validated before the budget check; both reject without consuming allowance.
A "blank" chat message is empty or whitespace-only.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from .config import GameConfig
from .errors import EngineError

WAITING = "waiting"
ACTIVE = "active"
PAUSED = "paused"
FINISHED = "finished"
TERMINATED = "terminated"

# Fixed win-detection order (1,0), (0,1), (1,1), (1,-1) per DESIGN.md.
DIRECTIONS: tuple[tuple[int, int], ...] = ((1, 0), (0, 1), (1, 1), (1, -1))

EVENT_TYPES = (
    "game_created",
    "player_joined",
    "game_started",
    "turn_started",
    "move",
    "chat",
    "turn_timeout",
    "player_eliminated",
    "game_paused",
    "game_resumed",
    "game_finished",
    "game_terminated",
)


def format_ts(at: dt.datetime) -> str:
    """UTC RFC 3339 with Z, keeping any microseconds."""
    return at.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


def parse_ts(text: str) -> dt.datetime:
    """Inverse of format_ts."""
    return dt.datetime.fromisoformat(text)


def _detach(value: Any) -> Any:
    """Deep copy of the JSON-like event/view structures.

    Dicts (any Mapping), lists and tuples are rebuilt; scalar values are
    returned as-is. Used for every record handed to a caller so mutating a
    returned view or event can never rewrite the private log or projection.
    """
    if isinstance(value, Mapping):
        return {key: _detach(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_detach(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_detach(item) for item in value)
    return value


def as_utc(now: dt.datetime, name: str = "now") -> dt.datetime:
    """Require an explicit timezone-aware datetime; normalize to UTC."""
    if not isinstance(now, dt.datetime) or now.tzinfo is None:
        raise EngineError(
            "invalid_request", f"{name} must be a timezone-aware datetime"
        )
    return now.astimezone(dt.UTC)


def require_utf8(text: str, field: str) -> str:
    """Reject unpaired surrogates that can survive JSON decoding."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise EngineError("invalid_request", f"{field} must be valid UTF-8") from None
    return text


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EngineError("invalid_request", f"{name} must be a strict integer")
    return value


class Seat:
    """Per-seat public projection counters."""

    __slots__ = (
        "chat_messages_remaining",
        "consecutive_timeouts",
        "eliminated",
        "joined",
        "letter",
        "longest_line",
        "messages",
        "moves",
    )

    def __init__(self, letter: str) -> None:
        self.letter = letter
        self.joined = False
        self.eliminated = False
        self.consecutive_timeouts = 0
        self.moves = 0
        self.messages = 0
        self.chat_messages_remaining = 0
        self.longest_line = 0


class Game:
    """One game: projection state plus the decision methods that extend it."""

    def __init__(self) -> None:
        self.config: GameConfig = None  # type: ignore[assignment]
        self.game_id: uuid.UUID | None = None
        self.created_at: dt.datetime | None = None
        self.phase: str = WAITING
        self.turn: int = 0
        self.current_player: str | None = None
        self.turn_started_at: dt.datetime | None = None
        self.turn_deadline: dt.datetime | None = None
        self.move_count: int = 0
        self.outcome: dict[str, Any] | None = None
        self.last_event_id: int = 0
        self.seats: dict[str, Seat] = {}
        self.marks: dict[tuple[int, int], str] = {}
        # Private append-only log; all public reads return detached copies.
        self._events: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Creation and replay (the public fold)
    # ------------------------------------------------------------------

    @classmethod
    def create(
        cls, game_id: uuid.UUID | str, config: GameConfig, now: dt.datetime
    ) -> Game:
        """Commit game_created and enter waiting."""
        now = as_utc(now)
        if isinstance(game_id, str):
            game_id = uuid.UUID(game_id)
        if not isinstance(game_id, uuid.UUID):
            raise EngineError("invalid_request", "game_id must be a UUID")
        game = cls()
        game._emit(
            "game_created",
            now,
            game_id=str(game_id),
            config=config.to_dict(),
        )
        return game

    @classmethod
    def from_events(cls, events: Sequence[Mapping[str, Any]]) -> Game:
        """Public fold: replay a committed event stream into a projection.

        Stores detached copies, so mutating the input (or its nested ``config``
        and ``lines``) afterwards can never alter the replayed game's log or
        projection.
        """
        game = cls()
        for event in events:
            if not isinstance(event, Mapping):
                raise EngineError("invalid_request", "event must be an object")
            if event.get("id") != game.last_event_id + 1:
                raise EngineError(
                    "invalid_request",
                    "event ids must be consecutive from 1 per game",
                )
            stored = _detach(event)
            game._apply(stored)
            game._events.append(stored)
        return game

    # ------------------------------------------------------------------
    # Decisions
    # ------------------------------------------------------------------

    def join(self, letter: str, now: dt.datetime) -> list[dict[str, Any]]:
        """Idempotent join; the last join atomically starts play and turn 1."""
        now = as_utc(now)
        seat = self._seat(letter)
        if seat.joined:
            return []
        if self.phase != WAITING:
            raise EngineError("invalid_state", "game is not waiting for joins")
        events = [self._emit("player_joined", now, player=letter)]
        if all(s.joined for s in self.seats.values()):
            events.append(self._emit("game_started", now))
            events.append(self._start_turn(now, turn=1, player="A"))
        return events

    def move(
        self, letter: str, turn: int, x: int, y: int, now: dt.datetime
    ) -> list[dict[str, Any]]:
        """Place one mark for the current seat on its matching turn."""
        now = as_utc(now)
        settle_events = self.settle(now)
        turn = _require_int(turn, "turn")
        x = _require_int(x, "x")
        y = _require_int(y, "y")
        self._require_active_phase()
        seat = self._seat(letter)
        if not seat.joined:
            raise EngineError("not_joined", f"seat {letter} has not joined")
        if seat.eliminated:
            raise EngineError("eliminated", f"seat {letter} is eliminated")
        if turn != self.turn:
            raise EngineError(
                "stale_turn",
                "submitted turn does not match the current turn",
                expected_turn=turn,
                current_turn=self.turn,
                current_player=self.current_player,
            )
        if letter != self.current_player:
            raise EngineError(
                "not_your_turn",
                "it is not this seat's turn",
                current_turn=self.turn,
                current_player=self.current_player,
            )
        config = self.config
        if not (0 <= x < config.board_width and 0 <= y < config.board_height):
            raise EngineError(
                "out_of_bounds",
                "coordinates are outside the board",
                x=x,
                y=y,
            )
        if (x, y) in self.marks:
            raise EngineError("occupied", "cell is already marked", x=x, y=y)
        events = [
            self._emit(
                "move",
                now,
                turn=self.turn,
                move_count=self.move_count + 1,
                player=letter,
                x=x,
                y=y,
            )
        ]
        events.extend(self._after_mark(now, letter, x, y))
        return settle_events + events

    def chat(self, letter: str, message: str, now: dt.datetime) -> list[dict[str, Any]]:
        """Public chat; consumes allowance only on success."""
        now = as_utc(now)
        settle_events = self.settle(now)
        if not isinstance(message, str):
            raise EngineError("invalid_request", "message must be a string")
        if message.strip() == "":
            raise EngineError("invalid_request", "message is blank")
        if len(message) > self.config.chat_max_length:
            raise EngineError(
                "invalid_request",
                f"message exceeds chat_max_length ({self.config.chat_max_length})",
            )
        require_utf8(message, "message")
        self._require_active_phase()
        seat = self._seat(letter)
        if not seat.joined:
            raise EngineError("not_joined", f"seat {letter} has not joined")
        if seat.eliminated:
            raise EngineError("eliminated", f"seat {letter} is eliminated")
        if seat.chat_messages_remaining <= 0:
            raise EngineError(
                "chat_budget_exhausted",
                "chat allowance is exhausted until this seat's next turn",
            )
        event = self._emit("chat", now, turn=self.turn, player=letter, message=message)
        return settle_events + [event]

    def settle(self, now: dt.datetime) -> list[dict[str, Any]]:
        """Settle one due deadline: timeout, maybe elimination, then advance.

        A new deadline always runs from ``now``, so one call per wake is
        enough and scheduler downtime never cascades missed turns.
        """
        now = as_utc(now)
        if (
            self.phase != ACTIVE
            or self.turn_deadline is None
            or now < self.turn_deadline
        ):
            return []
        player = self.current_player
        assert player is not None
        seat = self.seats[player]
        events = [
            self._emit(
                "turn_timeout",
                now,
                turn=self.turn,
                player=player,
                consecutive_timeouts=seat.consecutive_timeouts + 1,
            )
        ]
        if seat.consecutive_timeouts >= self.config.max_consecutive_timeouts:
            events.append(
                self._emit("player_eliminated", now, turn=self.turn, player=player)
            )
            remaining = self._active_letters()
            if len(remaining) == 1:
                events.append(
                    self._emit(
                        "game_finished",
                        now,
                        turn=self.turn,
                        reason="elimination",
                        winner=remaining[0],
                        lines=[],
                    )
                )
                return events
        events.append(
            self._start_turn(now, turn=self.turn + 1, player=self._next_active(player))
        )
        return events

    def pause(self, now: dt.datetime, reason: str = "admin") -> list[dict[str, Any]]:
        """Pause active play (reason 'admin' or 'restart'). No misses accrue."""
        now = as_utc(now)
        if reason not in ("admin", "restart"):
            raise EngineError("invalid_request", "reason must be 'admin' or 'restart'")
        if self.phase != ACTIVE:
            raise EngineError("invalid_state", "only an active game can be paused")
        return [self._emit("game_paused", now, turn=self.turn, reason=reason)]

    def resume(self, now: dt.datetime) -> list[dict[str, Any]]:
        """Resume the paused turn number with a full fresh deadline."""
        now = as_utc(now)
        if self.phase != PAUSED:
            raise EngineError("invalid_state", "only a paused game can be resumed")
        return [
            self._emit(
                "game_resumed",
                now,
                turn=self.turn,
                player=self.current_player,
                turn_started_at=format_ts(now),
                turn_deadline=format_ts(
                    now + dt.timedelta(seconds=self.config.turn_timeout_seconds)
                ),
            )
        ]

    def terminate(self, now: dt.datetime) -> list[dict[str, Any]]:
        """Admin termination of any unfinished game."""
        now = as_utc(now)
        if self.phase in (FINISHED, TERMINATED):
            raise EngineError("game_over", "game is already over")
        return [self._emit("game_terminated", now, turn=self.turn, reason="admin")]

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _emit(self, kind: str, at: dt.datetime, **fields: Any) -> dict[str, Any]:
        """Append to the private log and fold; return a detached record."""
        if kind not in EVENT_TYPES:
            raise EngineError("invalid_state", f"unknown event type {kind}")
        event = {"id": self.last_event_id + 1, "at": format_ts(at), "type": kind}
        event.update(fields)
        self._apply(event)
        self._events.append(event)
        return _detach(event)

    def _apply(self, event: dict[str, Any]) -> None:
        """Fold step: the only place projection state is changed."""
        kind = event["type"]
        at = parse_ts(event["at"])
        if kind == "game_created":
            self.game_id = uuid.UUID(event["game_id"])
            self.config = GameConfig.parse(event["config"])
            self.created_at = at
            self.seats = {letter: Seat(letter) for letter in self.config.seat_letters}
        elif kind == "player_joined":
            self.seats[event["player"]].joined = True
        elif kind == "game_started":
            self.phase = ACTIVE
            for seat in self.seats.values():
                seat.chat_messages_remaining = self.config.chat_messages_per_round
        elif kind == "turn_started":
            self.turn = event["turn"]
            self.current_player = event["player"]
            self.turn_started_at = parse_ts(event["turn_started_at"])
            self.turn_deadline = parse_ts(event["turn_deadline"])
            self.seats[
                event["player"]
            ].chat_messages_remaining = self.config.chat_messages_per_round
        elif kind == "move":
            x, y, player = event["x"], event["y"], event["player"]
            self.marks[(x, y)] = player
            self.move_count = event["move_count"]
            seat = self.seats[player]
            seat.moves += 1
            seat.consecutive_timeouts = 0
            seat.longest_line = max(
                seat.longest_line, self._longest_run_through(player, x, y)
            )
        elif kind == "chat":
            seat = self.seats[event["player"]]
            seat.messages += 1
            seat.chat_messages_remaining -= 1
        elif kind == "turn_timeout":
            self.seats[event["player"]].consecutive_timeouts = event[
                "consecutive_timeouts"
            ]
        elif kind == "player_eliminated":
            self.seats[event["player"]].eliminated = True
        elif kind == "game_paused":
            self.phase = PAUSED
            self.turn_deadline = None
        elif kind == "game_resumed":
            self.phase = ACTIVE
            self.current_player = event["player"]
            self.turn_started_at = parse_ts(event["turn_started_at"])
            self.turn_deadline = parse_ts(event["turn_deadline"])
        elif kind == "game_finished":
            self.phase = FINISHED
            self.outcome = {
                "reason": event["reason"],
                "winner": event["winner"],
                # Detached so the projection never aliases the log entry.
                "lines": _detach(event["lines"]),
            }
            self.turn_deadline = None
        elif kind == "game_terminated":
            self.phase = TERMINATED
            self.outcome = {"reason": "admin", "winner": None, "lines": []}
            self.turn_deadline = None
        else:  # pragma: no cover - guarded by _emit
            raise EngineError("invalid_state", f"unknown event type {kind}")
        self.last_event_id = event["id"]

    def _start_turn(self, now: dt.datetime, turn: int, player: str) -> dict[str, Any]:
        return self._emit(
            "turn_started",
            now,
            turn=turn,
            player=player,
            turn_started_at=format_ts(now),
            turn_deadline=format_ts(
                now + dt.timedelta(seconds=self.config.turn_timeout_seconds)
            ),
        )

    def _after_mark(
        self, now: dt.datetime, letter: str, x: int, y: int
    ) -> list[dict[str, Any]]:
        """Win, then capped/full-board draws, else advance the turn."""
        lines = self._winning_lines(letter, x, y)
        if lines:
            return [
                self._emit(
                    "game_finished",
                    now,
                    turn=self.turn,
                    reason="line",
                    winner=letter,
                    lines=lines,
                )
            ]
        if self.move_count >= self.config.max_moves:
            return [
                self._emit(
                    "game_finished",
                    now,
                    turn=self.turn,
                    reason="move_limit",
                    winner=None,
                    lines=[],
                )
            ]
        if self.move_count >= self.config.cell_count:
            return [
                self._emit(
                    "game_finished",
                    now,
                    turn=self.turn,
                    reason="board_full",
                    winner=None,
                    lines=[],
                )
            ]
        return [
            self._start_turn(now, turn=self.turn + 1, player=self._next_active(letter))
        ]

    def _seat(self, letter: str) -> Seat:
        if not isinstance(letter, str) or letter not in self.seats:
            raise EngineError("invalid_request", "unknown seat letter")
        return self.seats[letter]

    def _require_active_phase(self) -> None:
        if self.phase == WAITING:
            raise EngineError("invalid_state", "game has not started")
        if self.phase == PAUSED:
            raise EngineError("paused", "game is paused")
        if self.phase in (FINISHED, TERMINATED):
            raise EngineError("game_over", "game is over")

    def _active_letters(self) -> list[str]:
        return [
            letter
            for letter, seat in sorted(self.seats.items())
            if seat.joined and not seat.eliminated
        ]

    def _next_active(self, after: str) -> str:
        letters = sorted(self.seats)
        for offset in range(1, len(letters) + 1):
            candidate = letters[(letters.index(after) + offset) % len(letters)]
            seat = self.seats[candidate]
            if seat.joined and not seat.eliminated:
                return candidate
        raise EngineError("invalid_state", "no active seat remains")

    def _runs_through(
        self, letter: str, x: int, y: int
    ) -> list[tuple[int, int, int, int, int]]:
        """(length, start_x, start_y, end_x, end_y) per direction, in order."""
        runs = []
        for dx, dy in DIRECTIONS:
            back = 0
            while self.marks.get((x - dx * (back + 1), y - dy * (back + 1))) == letter:
                back += 1
            fwd = 0
            while self.marks.get((x + dx * (fwd + 1), y + dy * (fwd + 1))) == letter:
                fwd += 1
            runs.append(
                (
                    back + fwd + 1,
                    x - dx * back,
                    y - dy * back,
                    x + dx * fwd,
                    y + dy * fwd,
                )
            )
        return runs

    def _longest_run_through(self, letter: str, x: int, y: int) -> int:
        return max(length for length, *_ in self._runs_through(letter, x, y))

    def _winning_lines(self, letter: str, x: int, y: int) -> list[dict[str, Any]]:
        """All simultaneous qualifying segments through the new mark.

        Endpoints are inclusive and cover the maximal run; overlines (runs
        longer than win_length) qualify. Direction order per DESIGN.md.
        """
        lines = []
        for length, sx, sy, ex, ey in self._runs_through(letter, x, y):
            if length >= self.config.win_length:
                lines.append({"start": [sx, sy], "end": [ex, ey]})
        return lines

    # ------------------------------------------------------------------
    # Public views (API.md shapes, JSON-ready, detached)
    # ------------------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        """API.md Summary: the twelve base keys, nothing more.

        ``config``, ``players`` and ``result`` are reserved for the game
        detail view; see ``detail()``.
        """
        assert self.game_id is not None and self.created_at is not None
        return {
            "game_id": str(self.game_id),
            "created_at": format_ts(self.created_at),
            "status": self.phase,
            "players_joined": sum(1 for s in self.seats.values() if s.joined),
            "max_players": self.config.max_players,
            "move_count": self.move_count,
            "max_moves": self.config.max_moves,
            "turn": self.turn,
            "current_player": self.current_player
            if self.phase in (ACTIVE, PAUSED)
            else None,
            "turn_started_at": format_ts(self.turn_started_at)
            if self.turn_started_at is not None
            else None,
            "turn_deadline": format_ts(self.turn_deadline)
            if self.phase == ACTIVE and self.turn_deadline is not None
            else None,
            "last_event_id": self.last_event_id,
        }

    def _player_views(self) -> list[dict[str, Any]]:
        """Per-seat public counters, ordered by letter (detail field)."""
        players = []
        for letter in sorted(self.seats):
            seat = self.seats[letter]
            players.append(
                {
                    "letter": letter,
                    "joined": seat.joined,
                    "eliminated": seat.eliminated,
                    "consecutive_timeouts": seat.consecutive_timeouts,
                    "moves": seat.moves,
                    "messages": seat.messages,
                    "longest_line": seat.longest_line,
                }
            )
        return players

    def detail(self) -> dict[str, Any]:
        """GET G game-detail body: Summary plus config, players and result."""
        view = self.summary()
        view["config"] = self.config.to_dict()
        view["players"] = self._player_views()
        view["result"] = _detach(self.outcome)
        return view

    def board_view(self) -> dict[str, Any]:
        """GET G/board body: Summary plus width, height, win_length, board."""
        view = self.summary()
        width = self.config.board_width
        height = self.config.board_height
        rows: list[list[str]] = [["."] * width for _ in range(height)]
        for (x, y), letter in self.marks.items():
            rows[y][x] = letter
        view["width"] = width
        view["height"] = height
        view["win_length"] = self.config.win_length
        view["board"] = ["".join(row) for row in rows]
        return view

    def player_state(self, letter: str) -> dict[str, Any]:
        """GET G/me body: Summary plus this seat's credential-private view."""
        seat = self._seat(letter)
        view = self.summary()
        view.update(
            {
                "letter": letter,
                "joined": seat.joined,
                "eliminated": seat.eliminated,
                "is_my_turn": self.phase == ACTIVE and self.current_player == letter,
                "consecutive_timeouts": seat.consecutive_timeouts,
                "chat_messages_remaining": seat.chat_messages_remaining,
                "chat_max_length": self.config.chat_max_length,
            }
        )
        return view

    # ------------------------------------------------------------------
    # Detached event access (persistence contract)
    # ------------------------------------------------------------------

    @property
    def events(self) -> list[dict[str, Any]]:
        """Detached full-stream snapshot; O(n) per access.

        Replay seeds and tests only. Incremental persistence reads must use
        ``events_after(cursor)`` so no action copies the whole history.
        """
        return [_detach(event) for event in self._events]

    def events_after(
        self, cursor: int, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Detached events with ids greater than ``cursor`` (0 → full stream).

        Ids are consecutive from 1, so this copies only the requested suffix
        (at most ``limit`` records) — the efficient incremental access for
        persistence and cursor paging. Use it for the timeout-before-rejection
        case: a rejected action that first settled a due deadline commits
        timeout events past the caller's cursor without returning them;
        re-read since the cursor and persist what it returns.
        """
        cursor = _require_int(cursor, "cursor")
        if cursor < 0:
            raise EngineError("invalid_request", "cursor must be nonnegative")
        if limit is None:
            events = self._events[cursor:]
        else:
            limit = _require_int(limit, "limit")
            if limit < 0:
                raise EngineError("invalid_request", "limit must be nonnegative")
            # Slice the window directly: never copy the unread tail first.
            events = self._events[cursor : cursor + limit]
        return [_detach(event) for event in events]

"""The durable single-writer Polytoe service (PLAN.md gate 2, DESIGN.md).

One ``PolytoeService`` owns one data directory: an exclusive process lock,
the SQLite WAL storage (``storage.py``), one shared injected clock, the seat
credential verifiers and the owner-only admin token. There is no HTTP here;
phase 3 mounts two ASGI apps directly on this module.

Documented interface for the two phase-3 ASGI apps (no HTTP/browser yet):

- **Public listener** mounts: ``list_games``, ``join`` (PUT
  /api/game/join), ``get_game`` (GET G), ``get_me`` (GET G/me),
  ``get_board`` (GET G/board), ``move`` (POST G/move), ``send_chat``
  (POST G/chat), ``events_page`` (GET G/events and the SSE backfill basis).
  Unauthenticated reads show letters only; protected calls take the seat
  bearer credential, never a submitted letter.
- **Admin listener** mounts: ``verify_admin`` (bearer on all private
  requests), ``create_game`` (POST /api/game), ``admin_get_game`` (public
  detail plus the private name and labels), ``pause``/``resume``/
  ``terminate`` (POST G/...), the same reads and listing as the public app,
  ``events_page`` for the admin stream. Admin credentials never act as seat
  credentials.

Durability contracts implemented here:

- One process per data directory (``ProcessLock``); a second open raises
  ``EngineError("instance_busy", ...)``.
- All writes serialize on one service lock; the engine decision, the event
  append and the projection update commit in one storage transaction, and
  the commit notifier fires only **after** the commit.
- Timeout-before-rejection: every active action (and served read) settles a
  due deadline first, and the timeout effects are persisted and published
  even when the submitted action is then rejected.
- Restart pauses any active match with reason ``restart`` before timers run
  or requests are served; waiting, paused and terminal games stay as they
  were.
- Rollback safety: on a failed commit the modified cached game is evicted
  and the next access recovers by replaying the committed event stream,
  verified against the stored projection (``_verify_projection``).
- ``CommitNotifier`` is the safe post-commit primitive for streams and
  waits; waiters snapshot the version before reading committed state, so a
  commit between snapshot and wait is never lost.
- ``Scheduler`` settles due deadlines on the injected clock; every settle
  re-reads fresh committed state inside the write path, so stale timer
  wakes (already paused, resumed, settled or finished) are harmless.
- One unfinished game at most (pre-checked and backed by a partial unique
  index); ``create_game`` returns one-time invitations with verifiers.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

from . import engine as eng
from .auth import ensure_admin_token, new_token, tokens_equal, verifier_for
from .clock import Clock, FakeClock, SystemClock
from .config import GameConfig
from .engine import ACTIVE, FINISHED, PAUSED, TERMINATED, WAITING, Game, format_ts
from .errors import EngineError
from .storage import Storage, dumps

EVENT_TIMEOUT_MAX = 60
EVENT_LIMIT_MAX = 500
LIST_LIMIT_MAX = 500
LIST_OFFSET_MAX = 1_000_000
MAX_NAME_LENGTH = 120


class CommitNotifier:
    """Post-commit notification primitive for streams and waits.

    ``publish`` is called once after every committed write, never inside the
    write transaction. Waiters snapshot the version **before** reading
    committed state, then block in ``wait_for_change`` until a later publish
    (or timeout): a commit landing between the snapshot and the read is seen
    directly, one landing between the read and the wait bumps the version so
    ``wait_for_change`` returns immediately — no lost wakeups. ``timeout`` is
    real seconds; fake clocks publish through their advance listener, so
    ``None`` blocks safely until fake time moves.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._version = 0

    def version(self) -> int:
        with self._cond:
            return self._version

    def publish(self) -> None:
        with self._cond:
            self._version += 1
            self._cond.notify_all()

    def wait_for_change(self, since: int, timeout: float | None) -> int:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._version == since:
                if deadline is None:
                    self._cond.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return self._version


class ProcessLock:
    """Exclusive one-process-per-data-directory lock (flock)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise EngineError(
                "instance_busy",
                f"another process owns the data directory ({self._path})",
            )
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = None


class Scheduler:
    """Deadline scheduler on the injected clock.

    Loop: snapshot the notifier version, read the earliest active deadline,
    then wait (in clock time via the notifier) and settle due deadlines
    through the service write path. Every settle re-reads the game and its
    deadline inside that write path, so a stale wake — a deadline already
    paused, resumed, settled or finished by an action — commits nothing:
    ``settle_due`` only acts on deadlines still due on fresh state.
    """

    def __init__(self, service: PolytoeService) -> None:
        self._service = service
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        thread = threading.Thread(
            target=self._run, name="polytoe-scheduler", daemon=True
        )
        self._thread = thread
        thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        self._service.notify_commit()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            self._thread = None

    def _run(self) -> None:
        service = self._service
        clock = service.clock
        while not self._stop.is_set():
            version = service.notifier.version()
            deadline = service.earliest_deadline()
            if deadline is None:
                # Nothing due: block until a commit creates a deadline or stop.
                service.notifier.wait_for_change(version, None)
                continue
            remaining = (deadline - clock.now()).total_seconds()
            if remaining <= 0:
                service.settle_due()
                continue
            if isinstance(clock, FakeClock):
                # Fake time moves only via advance/set, which publishes.
                service.notifier.wait_for_change(version, None)
            else:
                service.notifier.wait_for_change(version, min(remaining, 30.0))


def _require_int_in(name: str, value: Any, low: int, high: int | None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise EngineError("invalid_request", f"{name} must be a strict integer")
    if value < low or (high is not None and value > high):
        bound = f"at most {high}" if high is not None else f"at least {low}"
        raise EngineError("invalid_request", f"{name} must be {bound}")
    return value


def _validate_name(name: Any) -> str:
    if name is None:
        return ""
    if not isinstance(name, str) or len(name) > MAX_NAME_LENGTH:
        raise EngineError(
            "invalid_request",
            "name must be a string of at most 120 characters",
        )
    return name


def _validate_labels(labels: Any, letters: tuple[str, ...]) -> dict[str, str]:
    if labels is None:
        return {}
    if not isinstance(labels, dict):
        raise EngineError("invalid_request", "labels must be an object")
    result: dict[str, str] = {}
    for key, value in labels.items():
        if key not in letters:
            raise EngineError(
                "invalid_request",
                f"label key {key!r} is not a configured seat letter",
            )
        if not isinstance(value, str) or len(value) > MAX_NAME_LENGTH:
            raise EngineError(
                "invalid_request",
                "label values must be strings of at most 120 characters",
            )
        result[key] = value
    return result


class PolytoeService:
    """The single writer over one data directory (see module docstring)."""

    def __init__(
        self,
        data_dir: Path,
        storage: Storage,
        clock: Clock,
        lockfile: ProcessLock,
        admin_token: str,
    ) -> None:
        self.data_dir = data_dir
        self.clock = clock
        self.admin_token = admin_token
        self._storage = storage
        self._lockfile = lockfile
        self._lock = threading.RLock()
        self._notifier = CommitNotifier()
        self._scheduler = Scheduler(self)
        self._games: dict[str, Game] = {}
        self._persisted: dict[str, int] = {}
        self._closed = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @classmethod
    def open(
        cls,
        data_dir: Path | str,
        *,
        clock: Clock | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> PolytoeService:
        """Open one service over a data directory.

        Acquires the process lock, opens the WAL storage, loads the admin
        token, and pauses any active match (reason ``restart``) before timers
        run or requests are served. ``before_commit`` is a test-only crash
        seam invoked just before every COMMIT.
        """
        data_dir = Path(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        lockfile = ProcessLock(data_dir / "polytoe.lock")
        lockfile.acquire()
        try:
            storage = Storage.open(data_dir, before_commit=before_commit)
        except BaseException:
            lockfile.release()
            raise
        clock = clock if clock is not None else SystemClock()
        admin_token = ensure_admin_token(data_dir / "admin_token")
        service = cls(data_dir, storage, clock, lockfile, admin_token)
        clock.add_listener(service._notifier.publish)
        service._restart_pause()
        return service

    def start(self) -> None:
        """Start serving: run the deadline scheduler."""
        self._scheduler.start()

    def shutdown(self) -> None:
        """Orderly shutdown: stop the scheduler, close storage, free the lock."""
        if self._closed:
            return
        self._closed = True
        self._scheduler.stop()
        self._storage.close()
        self._lockfile.release()
        self._games.clear()
        self._persisted.clear()

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.shutdown()

    # ------------------------------------------------------------------
    # Admin auth and creation
    # ------------------------------------------------------------------

    def verify_admin(self, token: Any) -> bool:
        """Constant-time admin bearer check (admin listener only)."""
        if not isinstance(token, str):
            return False
        return tokens_equal(token, self.admin_token)

    def create_game(
        self,
        config: dict[str, Any] | None = None,
        name: str | None = None,
        labels: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Create one waiting game; returns {game: Summary, invitations} once.

        ``name`` and ``labels`` are private (admin-only) and never enter
        events or public views. Invitations are one-time: only this response
        carries the tokens; verifiers are what remains.
        """
        with self._lock:
            if self._storage.unfinished_row() is not None:
                raise EngineError(
                    "game_busy",
                    "an unfinished game already exists; terminate it first",
                )
            parsed = GameConfig.parse(config if config is not None else {})
            letters = parsed.seat_letters
            name = _validate_name(name)
            label_map = _validate_labels(labels, letters)
            tokens = {letter: new_token() for letter in letters}
            game = Game.create(uuid.uuid4(), parsed, self.clock.now())
            game_id = str(game.game_id)
            try:
                with self._storage.transaction():
                    # The games row precedes its events and seats (FKs).
                    self._storage.insert_game_row(game_id, name, game)
                    self._storage.insert_events(game_id, game.events_after(0))
                    for letter in letters:
                        self._storage.insert_seat(
                            game_id,
                            letter,
                            verifier_for(tokens[letter]),
                            label_map.get(letter, ""),
                        )
            except sqlite3.IntegrityError:
                raise EngineError("game_busy", "an unfinished game already exists")
            self._games[game_id] = game
            self._persisted[game_id] = game.last_event_id
            self._notifier.publish()
            return {
                "game": game.summary(),
                "invitations": [
                    {"letter": letter, "token": tokens[letter]} for letter in letters
                ],
            }

    def admin_get_game(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Admin game detail: public detail plus the private name and labels."""
        with self._lock:
            game_id = self._normalize_game_id(game_id)
            game = self._load_locked(game_id)
            self._settle_if_due_locked(game)
            view = game.detail()
            view["name"] = self._storage.game_row(game_id)["name"]
            view["labels"] = self._storage.labels(game_id)
            return view

    def pause(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Admin pause of active play (no misses accrue)."""
        with self._lock:
            game = self._load_locked(self._normalize_game_id(game_id))
            self._act_locked(game, lambda g: g.pause(self.clock.now()))
            return game.summary()

    def resume(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Admin resume: same turn number, full fresh deadline."""
        with self._lock:
            game = self._load_locked(self._normalize_game_id(game_id))
            self._act_locked(game, lambda g: g.resume(self.clock.now()))
            return game.summary()

    def terminate(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Admin termination of any unfinished game."""
        with self._lock:
            game = self._load_locked(self._normalize_game_id(game_id))
            self._act_locked(game, lambda g: g.terminate(self.clock.now()))
            return game.summary()

    # ------------------------------------------------------------------
    # Seat-authenticated actions
    # ------------------------------------------------------------------

    def join(self, token: str) -> dict[str, Any]:
        """PUT /api/game/join: idempotent join by credential only.

        Never trusts a submitted letter; the token resolves the seat. The
        last join atomically starts play. Rejoining returns the current
        PlayerState (even if eliminated or terminal) without new events.
        """
        with self._lock:
            game_id, letter = self._resolve(token)
            game = self._load_locked(game_id)
            self._settle_if_due_locked(game)
            if game.phase == WAITING and not game.seats[letter].joined:
                self._act_locked(game, lambda g: g.join(letter, self.clock.now()))
            return game.player_state(letter)

    def move(
        self,
        game_id: str | uuid.UUID,
        token: str,
        turn: int,
        x: int,
        y: int,
    ) -> dict[str, Any]:
        """POST G/move: {move: Event, last_event_id} after all effects.

        Settles a due deadline first; the timeout effects are persisted and
        published even when the move is then rejected (timeout wins the race
        at the deadline).
        """
        with self._lock:
            letter, game_id = self._resolve_seat(game_id, token)
            game = self._load_locked(game_id)
            self._settle_if_due_locked(game)
            now = self.clock.now()
            events = self._act_locked(game, lambda g: g.move(letter, turn, x, y, now))
        move_event = next(e for e in events if e["type"] == "move")
        return {"move": move_event, "last_event_id": game.last_event_id}

    def send_chat(
        self, game_id: str | uuid.UUID, token: str, message: Any
    ) -> dict[str, Any]:
        """POST G/chat: {chat: Event, chat_messages_remaining, last_event_id}.

        Only successful messages consume allowance; blank or oversized text
        is rejected without consuming anything.
        """
        with self._lock:
            letter, game_id = self._resolve_seat(game_id, token)
            game = self._load_locked(game_id)
            self._settle_if_due_locked(game)
            now = self.clock.now()
            events = self._act_locked(game, lambda g: g.chat(letter, message, now))
        chat_event = next(e for e in events if e["type"] == "chat")
        return {
            "chat": chat_event,
            "chat_messages_remaining": game.seats[letter].chat_messages_remaining,
            "last_event_id": game.last_event_id,
        }

    # ------------------------------------------------------------------
    # Public snapshot reads
    # ------------------------------------------------------------------

    def list_games(self, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """GET /api/games: {games: [Summary], next_offset} newest first."""
        offset = _require_int_in("offset", offset, 0, LIST_OFFSET_MAX)
        limit = _require_int_in("limit", limit, 1, LIST_LIMIT_MAX)
        self.settle_due()
        with self._lock:
            rows = self._storage.list_rows(offset, limit + 1)
            has_more = len(rows) > limit
            rows = rows[:limit]
            games = [self._summary_from_row(row) for row in rows]
            next_offset = offset + len(games) if has_more else None
            return {"games": games, "next_offset": next_offset}

    def get_game(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """GET G: Summary plus config, players and result."""
        with self._lock:
            game = self._load_locked(self._normalize_game_id(game_id))
            self._settle_if_due_locked(game)
            return game.detail()

    def get_summary(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Base Summary view (used by listings and by admin mutations)."""
        with self._lock:
            game = self._load_locked(self._normalize_game_id(game_id))
            self._settle_if_due_locked(game)
            return game.summary()

    def get_board(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """GET G/board: Summary plus width, height, win_length and board."""
        with self._lock:
            game = self._load_locked(self._normalize_game_id(game_id))
            self._settle_if_due_locked(game)
            return game.board_view()

    def get_me(self, game_id: str | uuid.UUID, token: str) -> dict[str, Any]:
        """GET G/me: PlayerState for the credential's seat."""
        with self._lock:
            letter, game_id = self._resolve_seat(game_id, token)
            game = self._load_locked(game_id)
            self._settle_if_due_locked(game)
            return game.player_state(letter)

    # ------------------------------------------------------------------
    # Cursor paging and the wait primitive
    # ------------------------------------------------------------------

    def events_page(
        self,
        game_id: str | uuid.UUID,
        *,
        after: int = 0,
        timeout: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """GET G/events: one page of the committed event stream.

        ``after`` is an exclusive cursor (0 means before the first event); a
        cursor beyond the head raises ``invalid_cursor``. When caught up on
        an unfinished game, waits up to ``timeout`` seconds (clock time) for
        a committed event; returns immediately at terminal state. Always a
        full page object; ``last_event_id`` is the last delivered id or the
        input cursor when the page is empty.
        """
        after = _require_int_in("after", after, 0, None)
        timeout = _require_int_in("timeout", timeout, 0, EVENT_TIMEOUT_MAX)
        limit = _require_int_in("limit", limit, 1, EVENT_LIMIT_MAX)
        game_id = self._normalize_game_id(game_id)
        end_at = self.clock.now() + dt.timedelta(seconds=timeout)
        while True:
            version = self._notifier.version()
            with self._lock:
                game = self._load_locked(game_id)
                if after > game.last_event_id:
                    raise EngineError(
                        "invalid_cursor",
                        "cursor is beyond the event stream head",
                        head=game.last_event_id,
                    )
                self._settle_if_due_locked(game)
                events = game.events_after(after, limit=limit)
                remaining = game.last_event_id - after
                page = {
                    "events": events,
                    "last_event_id": events[-1]["id"] if events else after,
                    "has_more": remaining > limit,
                }
                terminal = game.phase in (FINISHED, TERMINATED)
            if events or terminal or timeout == 0:
                return page
            if self.clock.now() >= end_at:
                return page
            if isinstance(self.clock, FakeClock):
                # Fake time publishes on advance; block until it moves.
                self._notifier.wait_for_change(version, None)
            else:
                cap = max(0.0, (end_at - self.clock.now()).total_seconds())
                self._notifier.wait_for_change(version, cap)

    # ------------------------------------------------------------------
    # Scheduler entry points
    # ------------------------------------------------------------------

    def notify_commit(self) -> None:
        """Publish the post-commit notification (wakes waits and scheduler)."""
        self._notifier.publish()

    def earliest_deadline(self) -> dt.datetime | None:
        """Earliest running turn deadline across active games."""
        text = self._storage.earliest_deadline()
        return eng.parse_ts(text) if text is not None else None

    def settle_due(self) -> int:
        """Settle every active deadline due at the clock's now.

        Re-reads fresh committed state per game inside the write path, so
        stale timer wakes commit nothing. Returns how many games settled.
        """
        settled = 0
        with self._lock:
            now = self.clock.now()
            for row in self._storage.unfinished_rows():
                if row["phase"] != ACTIVE or row["turn_deadline"] is None:
                    continue
                if eng.parse_ts(row["turn_deadline"]) > now:
                    continue
                game = self._load_locked(row["game_id"])
                self._act_locked(game, lambda g: g.settle(now))
                settled += 1
        return settled

    # ------------------------------------------------------------------
    # Internal write/read machinery
    # ------------------------------------------------------------------

    @property
    def notifier(self) -> CommitNotifier:
        return self._notifier

    def _restart_pause(self) -> None:
        """Pause any active match before timers or requests are served."""
        with self._lock:
            now = self.clock.now()
            for row in self._storage.unfinished_rows():
                if row["phase"] != ACTIVE:
                    continue
                game = self._load_locked(row["game_id"])
                self._act_locked(game, lambda g: g.pause(now, "restart"))

    def _normalize_game_id(self, game_id: Any) -> str:
        if isinstance(game_id, uuid.UUID):
            return str(game_id)
        try:
            return str(uuid.UUID(str(game_id)))
        except ValueError:
            raise EngineError("invalid_request", "game_id must be a UUID") from None

    def _resolve(self, token: Any) -> tuple[str, str]:
        """Credential -> (game_id, letter); never trust a submitted letter."""
        if not isinstance(token, str) or not token:
            raise EngineError(
                "invalid_credential", "a seat bearer credential is required"
            )
        found = self._storage.find_seat_by_verifier(verifier_for(token))
        if found is None:
            raise EngineError("invalid_credential", "unknown credential")
        return found

    def _resolve_seat(self, game_id: Any, token: Any) -> tuple[str, str]:
        """(letter, game_id) after wrong-game rejection."""
        wanted = self._normalize_game_id(game_id)
        token_game, letter = self._resolve(token)
        if token_game != wanted:
            raise EngineError("wrong_game", "credential belongs to a different game")
        return letter, wanted

    def _load_locked(self, game_id: str) -> Game:
        """Cached game, or a fresh replay of the committed stream.

        The replay is the authority: folding the persisted events must
        reproduce the stored projection (``_verify_projection``) or nothing
        is served.
        """
        cached = self._games.get(game_id)
        if cached is not None:
            return cached
        row = self._storage.game_row(game_id)
        if row is None:
            raise EngineError("game_not_found", f"unknown game {game_id}")
        game = Game.from_events(self._storage.event_payloads(game_id))
        self._verify_projection(game, row)
        self._games[game_id] = game
        self._persisted[game_id] = game.last_event_id
        return game

    def _verify_projection(self, game: Game, row: Any) -> None:
        """Replay parity: the fold must equal the persisted projection."""
        game_id = str(game.game_id)
        problems: list[str] = []
        if row["last_event_id"] != game.last_event_id:
            problems.append(
                f"last_event_id {row['last_event_id']} != fold {game.last_event_id}"
            )
        if row["phase"] != game.phase:
            problems.append(f"phase {row['phase']} != fold {game.phase}")
        if row["turn"] != game.turn:
            problems.append(f"turn {row['turn']} != fold {game.turn}")
        if (row["current_player"] or None) != game.current_player:
            problems.append("current_player mismatch")
        started = (
            format_ts(game.turn_started_at)
            if game.turn_started_at is not None
            else None
        )
        if row["turn_started_at"] != started:
            problems.append("turn_started_at mismatch")
        deadline = (
            format_ts(game.turn_deadline) if game.turn_deadline is not None else None
        )
        if row["turn_deadline"] != deadline:
            problems.append("turn_deadline mismatch")
        if row["move_count"] != game.move_count:
            problems.append("move_count mismatch")
        joined = sum(1 for seat in game.seats.values() if seat.joined)
        if row["players_joined"] != joined:
            problems.append("players_joined mismatch")
        outcome = dumps(game.outcome) if game.outcome is not None else None
        if row["outcome_json"] != outcome:
            problems.append("outcome mismatch")
        seats = {r["letter"]: r for r in self._storage.seat_rows(game_id)}
        for letter in sorted(game.seats):
            seat_row = seats.get(letter)
            if seat_row is None:
                problems.append(f"missing seat {letter}")
                continue
            seat = game.seats[letter]
            for field in (
                "joined",
                "eliminated",
                "consecutive_timeouts",
                "moves",
                "messages",
                "chat_messages_remaining",
                "longest_line",
            ):
                if seat_row[field] != getattr(seat, field):
                    problems.append(f"seat {letter} {field} mismatch")
        if self._storage.count_marks(game_id) != len(game.marks):
            problems.append("mark count mismatch")
        if problems:
            raise RuntimeError(
                f"projection mismatch for game {game_id}: " + "; ".join(problems)
            )

    def _act_locked(
        self, game: Game, call: Callable[[Game], list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        """Run one engine decision under the write lock and persist it.

        Timeout-before-rejection: engine decisions settle a due deadline
        first and can raise after committing settle events into the log;
        those events are persisted and published even when the caller sees
        the ``EngineError``.
        """
        game_id = str(game.game_id)
        cursor = self._persisted.get(game_id, 0)
        try:
            events = call(game)
        except EngineError:
            pending = game.events_after(cursor)
            if pending:
                self._flush_locked(game, pending)
            raise
        self._flush_locked(game, events)
        return events

    def _flush_locked(self, game: Game, events: list[dict[str, Any]]) -> None:
        """Append events and update projections atomically, publish after."""
        if not events:
            return
        game_id = str(game.game_id)
        try:
            with self._storage.transaction():
                self._storage.insert_events(game_id, events)
                self._storage.update_game_row(game)
                self._storage.update_seat_rows(game)
                self._storage.insert_marks(game_id, events)
        except BaseException:
            # Rollback safety: evict the modified cached state so nothing
            # serves uncommitted facts; the next access replays committed
            # events and re-verifies the projection.
            self._games.pop(game_id, None)
            self._persisted.pop(game_id, None)
            raise
        self._persisted[game_id] = game.last_event_id
        self._notifier.publish()

    def _settle_if_due_locked(self, game: Game) -> None:
        """Settle a due deadline before serving this request."""
        if game.phase != ACTIVE or game.turn_deadline is None:
            return
        now = self.clock.now()
        if now >= game.turn_deadline:
            self._act_locked(game, lambda g: g.settle(now))

    def _summary_from_row(self, row: Any) -> dict[str, Any]:
        """Summary view straight from the projection row (no replay)."""
        config = json.loads(row["config_json"])
        return {
            "game_id": row["game_id"],
            "created_at": row["created_at"],
            "status": row["phase"],
            "players_joined": row["players_joined"],
            "max_players": config["max_players"],
            "move_count": row["move_count"],
            "max_moves": config["max_moves"],
            "turn": row["turn"],
            "current_player": (
                row["current_player"] if row["phase"] in (ACTIVE, PAUSED) else None
            ),
            "turn_started_at": row["turn_started_at"],
            "turn_deadline": (row["turn_deadline"] if row["phase"] == ACTIVE else None),
            "last_event_id": row["last_event_id"],
        }

"""The durable single-writer Polytoe service (PLAN.md gate 2, DESIGN.md).

One ``PolytoeService`` owns one data directory: an exclusive process lock,
the SQLite WAL storage (``storage.py``), one shared injected clock, the seat
credential verifiers and the owner-only admin token. There is no HTTP here;
phase 3 mounts two ASGI apps directly on this module.

Documented interface for the two phase-3 ASGI apps:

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
  A scheduler failure wakes polls and rejects further requests and starts
  with ``scheduler_failed`` until shutdown and reopen; never retry the write.
- One unfinished game at most (pre-checked and backed by a partial unique
  index); ``create_game`` returns one-time invitations with verifiers.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import fcntl
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any, Self

from . import engine as eng
from .auth import ensure_admin_token, is_token, new_token, tokens_equal, verifier_for
from .clock import Clock, FakeClock, SystemClock
from .config import GameConfig
from .engine import ACTIVE, FINISHED, TERMINATED, Game, format_ts
from .errors import EngineError
from .storage import Storage, dumps, loads

EVENT_TIMEOUT_MAX = 60
EVENT_LIMIT_MAX = 500
LIST_LIMIT_MAX = 500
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
        self._async_waiters: set[asyncio.Future[None]] = set()

    def version(self) -> int:
        with self._cond:
            return self._version

    def publish(self) -> None:
        with self._cond:
            self._version += 1
            self._cond.notify_all()
            for waiter in self._async_waiters:
                waiter.get_loop().call_soon_threadsafe(self._wake, waiter)
            self._async_waiters.clear()

    @staticmethod
    def _wake(waiter: asyncio.Future[None]) -> None:
        if not waiter.done():
            waiter.set_result(None)

    async def wait_async(self, since: int, timeout: float) -> None:
        """Same version guard, without tying up a worker thread per HTTP client."""
        waiter = asyncio.get_running_loop().create_future()
        with self._cond:
            if self._version != since:
                return
            self._async_waiters.add(waiter)
        try:
            async with asyncio.timeout(timeout):
                await waiter
        except TimeoutError:
            pass
        finally:
            with self._cond:
                self._async_waiters.discard(waiter)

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

    def stop(self) -> None:
        # Publish the stop wakeup, then join until the thread has really
        # exited: storage must never be closed under a live scheduler.
        self._stop.set()
        self._service.notify_commit()
        thread = self._thread
        if thread is not None:
            thread.join()
            self._thread = None

    def is_current(self) -> bool:
        return threading.current_thread() is self._thread

    def _run(self) -> None:
        try:
            self._run_loop()
        except Exception:  # noqa: BLE001 - any scheduler exit must fail closed
            # Report a safe service error, not a thread traceback containing
            # storage or clock exception details.
            self._service._mark_scheduler_failed()

    def _run_loop(self) -> None:
        service = self._service
        clock = service.clock
        while not self._stop.is_set():
            # Snapshot the version before checking the stop flag: a stop
            # that publishes between the snapshot and the flag check leaves
            # the version already bumped, so the flag check catches it and
            # no stop wakeup can ever be lost.
            version = service.notifier.version()
            if self._stop.is_set():
                return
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


def _historical_summary(row: sqlite3.Row) -> dict[str, Any]:
    """API Summary allowlist for a finished or terminated projection."""
    config = loads(row["config_json"])
    started = row["turn_started_at"]
    return {
        "game_id": row["game_id"],
        "created_at": format_ts(eng.parse_ts(row["created_at"])),
        "status": row["phase"],
        "players_joined": row["players_joined"],
        "max_players": config["max_players"],
        "move_count": row["move_count"],
        "max_moves": config["max_moves"],
        "turn": row["turn"],
        "current_player": None,
        "turn_started_at": format_ts(eng.parse_ts(started)) if started else None,
        "turn_deadline": None,
        "last_event_id": row["last_event_id"],
    }


def _check_cursor(after: int, head: int) -> None:
    if after > head:
        raise EngineError(
            "invalid_cursor", "cursor is beyond the event stream head", head=head
        )


def _validate_name(name: Any) -> str:
    if name is None:
        return ""
    if not isinstance(name, str) or len(name) > MAX_NAME_LENGTH:
        raise EngineError(
            "invalid_request",
            "name must be a string of at most 120 characters",
        )
    return eng.require_utf8(name, "name")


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
                "label keys must be configured seat letters",
            )
        if not isinstance(value, str) or len(value) > MAX_NAME_LENGTH:
            raise EngineError(
                "invalid_request",
                "label values must be strings of at most 120 characters",
            )
        result[key] = eng.require_utf8(value, "label")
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
        self._closed = False
        self._scheduler_failed = False
        self._monotonic = clock.monotonic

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
        storage: Storage | None = None
        try:
            storage = Storage.open(data_dir, before_commit=before_commit)
            clock = clock if clock is not None else SystemClock()
            admin_token = ensure_admin_token(data_dir / "admin_token")
            service = cls(data_dir, storage, clock, lockfile, admin_token)
            clock.add_listener(service._notifier.publish)
            service._restart_pause()
        except BaseException:
            # Failed startup (storage, admin token, restart pause) never
            # leaves the process lock or the database connection behind.
            if storage is not None:
                storage.close()
            lockfile.release()
            raise
        return service

    def _mark_scheduler_failed(self) -> None:
        with self._lock:
            if not self._closed and not self._scheduler_failed:
                self._scheduler_failed = True
                self._notifier.publish()

    @contextmanager
    def _operation(self) -> Iterator[None]:
        """Check lifecycle under the same lock as the entire storage operation."""
        with self._lock:
            if self._closed:
                raise EngineError("service_closed", "the service is shutting down")
            if self._scheduler_failed:
                raise EngineError(
                    "scheduler_failed", "deadline scheduler failed; reopen the service"
                )
            try:
                yield
            except Exception:
                if self._scheduler.is_current():
                    # Fail before unlocking: a queued request must not retry
                    # the timer transaction that just rolled back.
                    self._mark_scheduler_failed()
                raise

    def start(self) -> None:
        """Start serving: run the deadline scheduler."""
        with self._operation():
            self._scheduler.start()

    def shutdown(self) -> None:
        """Orderly shutdown: stop the scheduler, close storage, free the lock."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        # stop publishes to all polls, then joins the scheduler. Its last
        # deadline read may still need the service lock to observe closure.
        self._scheduler.stop()
        with self._lock:
            self._storage.close()
            self._games.clear()
            self._lockfile.release()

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
        if not is_token(token):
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
        carries the tokens; verifiers are what remains. A due timeout commits
        before testing the slot, even if creation then returns ``game_busy``.
        """
        with self._operation():
            self._settle_unfinished_locked()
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
            try:
                with self._storage.transaction():
                    game = Game.create(uuid.uuid4(), parsed, self.clock.now())
                    game_id = str(game.game_id)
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
            self._notifier.publish()
            return {
                "game": game.summary(),
                "invitations": [
                    {"letter": letter, "token": tokens[letter]} for letter in letters
                ],
            }

    def admin_get_game(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Admin game detail: public detail plus the private name and labels."""
        with self._operation():
            game_id = self._normalize_game_id(game_id)
            game = self._load_locked(game_id)
            self._settle_if_due_locked(game)
            view = game.detail()
            view["name"] = self._storage.game_row(game_id)["name"]
            view["labels"] = self._storage.labels(game_id)
            return view

    def pause(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Admin pause of active play (no misses accrue).

        A due timeout settles before the pause decision and commits even
        when the pause itself is then rejected.
        """
        with self._operation():
            game = self._load_locked(self._normalize_game_id(game_id))
            self._act_locked(game, game.pause)
            return game.summary()

    def resume(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Admin resume: same turn number, full fresh deadline."""
        with self._operation():
            game = self._load_locked(self._normalize_game_id(game_id))
            self._act_locked(game, game.resume)
            return game.summary()

    def terminate(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Admin termination of any unfinished game (after any due timeout)."""
        with self._operation():
            game = self._load_locked(self._normalize_game_id(game_id))
            self._act_locked(game, game.terminate)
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
        with self._operation():
            game_id, letter = self._resolve(token)
            game = self._load_locked(game_id)
            if not game.seats[letter].joined:
                self._act_locked(game, lambda now: game.join(letter, now))
            elif game.phase == ACTIVE:
                self._act_locked(game)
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
        with self._operation():
            letter, game = self._resolve_joined_seat(game_id, token)
            events = self._act_locked(
                game, lambda now: game.move(letter, turn, x, y, now)
            )
            move_event = next(e for e in events if e["type"] == "move")
            # Built under the lock: a later writer that rolls back can never
            # leak its cursor into this committed response (API.md).
            return {"move": move_event, "last_event_id": game.last_event_id}

    def send_chat(
        self, game_id: str | uuid.UUID, token: str, message: Any
    ) -> dict[str, Any]:
        """POST G/chat: {chat: Event, chat_messages_remaining, last_event_id}.

        Only successful messages consume allowance; blank or oversized text
        is rejected without consuming anything.
        """
        with self._operation():
            letter, game = self._resolve_joined_seat(game_id, token)
            events = self._act_locked(game, lambda now: game.chat(letter, message, now))
            chat_event = next(e for e in events if e["type"] == "chat")
            # Built under the lock, like the move response.
            return {
                "chat": chat_event,
                "chat_messages_remaining": game.seats[letter].chat_messages_remaining,
                "last_event_id": game.last_event_id,
            }

    # ------------------------------------------------------------------
    # Public snapshot reads
    # ------------------------------------------------------------------

    def list_games(self, *, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """GET /api/games: {games: [Summary], next_offset} newest first.

        Any nonnegative offset is valid; past the end the page is empty.
        Settlement and the page share one lock. Only the unfinished game
        needs a verified fold; immutable summaries use committed projections.
        """
        offset = _require_int_in("offset", offset, 0, None)
        limit = _require_int_in("limit", limit, 1, LIST_LIMIT_MAX)
        with self._operation():
            self.settle_due()
            rows = self._storage.list_rows(offset, limit + 1)
            games = [
                _historical_summary(row)
                if row["phase"] in (FINISHED, TERMINATED)
                else self._load_locked(row["game_id"]).summary()
                for row in rows[:limit]
            ]
            next_offset = offset + limit if len(rows) > limit else None
            return {"games": games, "next_offset": next_offset}

    def get_game(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """GET G: Summary plus config, players and result."""
        with self._operation():
            game = self._load_locked(self._normalize_game_id(game_id))
            self._settle_if_due_locked(game)
            return game.detail()

    def get_summary(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """Base Summary view from the verified game state."""
        with self._operation():
            game = self._load_locked(self._normalize_game_id(game_id))
            self._settle_if_due_locked(game)
            return game.summary()

    def get_board(self, game_id: str | uuid.UUID) -> dict[str, Any]:
        """GET G/board: Summary plus width, height, win_length and board."""
        with self._operation():
            game = self._load_locked(self._normalize_game_id(game_id))
            self._settle_if_due_locked(game)
            return game.board_view()

    def get_me(self, game_id: str | uuid.UUID, token: str) -> dict[str, Any]:
        """GET G/me: PlayerState for the credential's joined seat (API.md)."""
        with self._operation():
            letter, game = self._resolve_joined_seat(game_id, token)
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
        an unfinished game, waits up to ``timeout`` monotonic seconds for
        a committed event; returns immediately at terminal state. Always a
        full page object; ``last_event_id`` is the last delivered id or the
        input cursor when the page is empty.
        """
        timeout = _require_int_in("timeout", timeout, 0, EVENT_TIMEOUT_MAX)
        end_mono = self._monotonic() + timeout
        while True:
            # Shutdown either precedes the locked check or changes this
            # version before the poll can sleep.
            version = self._notifier.version()
            page, terminal = self.event_batch(game_id, after=after, limit=limit)
            if page["events"] or terminal or timeout == 0:
                return page
            remaining_seconds = end_mono - self._monotonic()
            if remaining_seconds <= 0:
                return page
            self._notifier.wait_for_change(version, remaining_seconds)

    def event_batch(
        self, game_id: str | uuid.UUID, *, after: int, limit: int
    ) -> tuple[dict[str, Any], bool]:
        """Immediate public page and terminal flag from the same bounded snapshot."""
        after = _require_int_in("after", after, 0, None)
        limit = _require_int_in("limit", limit, 1, EVENT_LIMIT_MAX)
        game_id = self._normalize_game_id(game_id)
        with self._operation():
            historical = self._storage.historical_events_after(game_id, after, limit)
            if historical is not None:
                head, events = historical
                _check_cursor(after, head)
                terminal = True
            else:
                game = self._load_locked(game_id)
                _check_cursor(after, game.last_event_id)
                self._settle_if_due_locked(game)
                events = game.events_after(after, limit=limit)
                head = game.last_event_id
                terminal = game.phase in (FINISHED, TERMINATED)
            cursor = events[-1]["id"] if events else after
            page = {
                "events": events,
                "last_event_id": cursor,
                "has_more": cursor < head,
            }
            return page, terminal

    # ------------------------------------------------------------------
    # Scheduler entry points
    # ------------------------------------------------------------------

    def notify_commit(self) -> None:
        """Publish the post-commit notification (wakes waits and scheduler)."""
        self._notifier.publish()

    def earliest_deadline(self) -> dt.datetime | None:
        """Earliest running turn deadline, serialized with every write.

        The read happens under the service lock so it can never observe a
        deadline written by a transaction that later rolls back.
        """
        with self._operation():
            text = self._storage.earliest_deadline()
            return eng.parse_ts(text) if text is not None else None

    def settle_due(self) -> int:
        """Settle every active deadline due at the clock's now.

        Re-reads fresh committed state per game inside the write path, so
        stale timer wakes commit nothing. Returns how many games settled.
        """
        with self._operation():
            return self._settle_unfinished_locked()

    def _settle_unfinished_locked(self) -> int:
        row = self._storage.unfinished_row()
        if row is None or row["phase"] != ACTIVE:
            return 0
        game = self._load_locked(row["game_id"])
        return 1 if self._act_locked(game) else 0

    # ------------------------------------------------------------------
    # Internal write/read machinery
    # ------------------------------------------------------------------

    @property
    def notifier(self) -> CommitNotifier:
        return self._notifier

    def _restart_pause(self) -> None:
        """Pause any active match before timers or requests are served."""
        with self._lock:
            row = self._storage.unfinished_row()
            if row is not None and row["phase"] == ACTIVE:
                game = self._load_locked(row["game_id"])
                self._act_locked(
                    game, partial(game.pause, reason="restart"), settle=False
                )

    def _normalize_game_id(self, game_id: Any) -> str:
        if isinstance(game_id, uuid.UUID):
            return str(game_id)
        try:
            return str(uuid.UUID(str(game_id)))
        except ValueError:
            raise EngineError("invalid_request", "game_id must be a UUID") from None

    def _resolve(self, token: Any) -> tuple[str, str]:
        """Credential -> (game_id, letter); never trust a submitted letter."""
        if not is_token(token):
            raise EngineError(
                "invalid_credential", "a seat bearer credential is required"
            )
        found = self._storage.find_seat_by_verifier(verifier_for(token))
        if found is None:
            raise EngineError("invalid_credential", "unknown credential")
        return found

    def _resolve_joined_seat(self, game_id: Any, token: Any) -> tuple[str, Game]:
        """Authorize /me, moves and chat before checking the game phase."""
        wanted = self._normalize_game_id(game_id)
        token_game, letter = self._resolve(token)
        if token_game != wanted:
            raise EngineError("wrong_game", "credential belongs to a different game")
        game = self._load_locked(wanted)
        if not game.seats[letter].joined:
            raise EngineError("not_joined", "this seat has not joined the game")
        return letter, game

    def _load_locked(self, game_id: str) -> Game:
        """Cached game, or a fresh replay of the committed stream.

        When recovering state or loading detail, folding the persisted events
        must reproduce the stored projection (``_verify_projection``).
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
        return game

    def _verify_projection(self, game: Game, row: Any) -> None:
        """Replay parity: the fold must equal the persisted projection."""
        game_id = row["game_id"]
        problems: list[str] = []
        if game_id != str(game.game_id):
            problems.append("game_id mismatch")
        if row["config_json"] != dumps(game.config.to_dict()):
            problems.append("config mismatch")
        if eng.parse_ts(row["created_at"]) != game.created_at:
            problems.append("created_at mismatch")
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
        if seats.keys() - game.seats.keys():
            problems.append("unexpected seats")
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
        folded_marks = sorted(
            (e["x"], e["y"], e["player"], e["turn"], e["move_count"])
            for e in game.events_after(0)
            if e["type"] == "move"
        )
        stored_marks = sorted(
            (r["x"], r["y"], r["seat"], r["turn"], r["move_number"])
            for r in self._storage.mark_rows(game_id)
        )
        if stored_marks != folded_marks:
            problems.append("marks mismatch")
        if problems:
            raise RuntimeError(
                f"projection mismatch for game {game_id}: " + "; ".join(problems)
            )

    def _act_locked(
        self,
        game: Game,
        decision: Callable[[dt.datetime], list[dict[str, Any]]] | None = None,
        *,
        settle: bool = True,
    ) -> list[dict[str, Any]]:
        """Settle and decide at one instant under BEGIN IMMEDIATE.

        Only restart pause skips settlement. A rules rejection leaves the
        timeout effects to commit; a transaction failure never retries them.
        """
        game_id = str(game.game_id)
        rejection = None
        try:
            with self._storage.transaction():
                # The single writer's cached fold must still represent this
                # committed head and turn before it can make a decision.
                row = self._storage.game_row(game_id)
                if (
                    row is None
                    or row["last_event_id"] != game.last_event_id
                    or row["phase"] != game.phase
                    or row["turn"] != game.turn
                    or row["current_player"] != game.current_player
                    or row["turn_deadline"]
                    != (format_ts(game.turn_deadline) if game.turn_deadline else None)
                ):
                    raise RuntimeError(f"game projection changed for {game_id}")
                now = self.clock.now()
                events = game.settle(now) if settle else []
                if decision is not None:
                    cursor = game.last_event_id
                    try:
                        action_events = decision(now)
                    except EngineError as error:
                        if game.last_event_id != cursor:
                            # Never commit partial effects of a failed action.
                            raise
                        rejection = error
                    else:
                        events.extend(action_events)
                self._append_locked(game, events)
        except BaseException:
            # Recover from committed facts on next access, even if the
            # pre-commit seam raised an EngineError.
            self._games.pop(game_id, None)
            raise
        if events:
            if game.phase in (FINISHED, TERMINATED):
                self._games.pop(game_id, None)
            self._notifier.publish()
        if rejection is not None:
            raise rejection
        return events

    def _append_locked(self, game: Game, events: list[dict[str, Any]]) -> None:
        """Stage the event append and projection updates in the transaction."""
        if not events:
            return
        game_id = str(game.game_id)
        self._storage.insert_events(game_id, events)
        self._storage.update_game_row(game)
        self._storage.update_seat_rows(game)
        self._storage.insert_marks(game_id, events)

    def _settle_if_due_locked(self, game: Game) -> None:
        """Settle a due deadline before serving this request."""
        if game.phase != ACTIVE or game.turn_deadline is None:
            return
        # Keep ordinary snapshot reads out of the write path. If due, the
        # transaction rechecks the deadline and samples its own decision time.
        if self.clock.now() >= game.turn_deadline:
            self._act_locked(game)

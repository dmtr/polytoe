"""SQLite WAL persistence: events, projections and cursor reads (DESIGN.md).

Schema per DESIGN.md: games, seats (verifier plus private label), marks and
the append-only events log, foreign keys on. One unfinished game at a time
(across waiting, active and paused) is enforced by a unique partial index on
a constant expression; one mark per game cell, and per game and turn, by
the marks table keys. Events are the replay authority; the per-game
projection rows are updated in the same transaction as new events, so no
action scans history and readers see atomic snapshots.

An existing database is migrated on reopen: superseded non-unique or
per-phase indexes are replaced with the intended unique ones, and stored
``created_at`` values are rewritten to the fixed-width form.

One connection is shared by all service threads and serialized by a reentrant
lock: the service is the single writer. Writes run inside explicit
``transaction()`` blocks (BEGIN IMMEDIATE ... COMMIT/ROLLBACK); an injectable
``before_commit`` hook runs just before COMMIT so tests inject rollback and
crash failures at the last moment.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .engine import ACTIVE, FINISHED, TERMINATED, Game, format_ts

# SQLite can use the partial index when the lookup matches its predicate.
UNFINISHED_PREDICATE = "phase IN ('waiting', 'active', 'paused')"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS games (
  game_id TEXT PRIMARY KEY,
  config_json TEXT NOT NULL,
  name TEXT NOT NULL,
  created_at TEXT NOT NULL,
  phase TEXT NOT NULL,
  turn INTEGER NOT NULL,
  current_player TEXT,
  turn_started_at TEXT,
  turn_deadline TEXT,
  move_count INTEGER NOT NULL,
  players_joined INTEGER NOT NULL,
  outcome_json TEXT,
  last_event_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS seats (
  game_id TEXT NOT NULL REFERENCES games (game_id),
  letter TEXT NOT NULL,
  label TEXT NOT NULL,
  verifier TEXT NOT NULL,
  joined INTEGER NOT NULL,
  eliminated INTEGER NOT NULL,
  consecutive_timeouts INTEGER NOT NULL,
  moves INTEGER NOT NULL,
  messages INTEGER NOT NULL,
  chat_messages_remaining INTEGER NOT NULL,
  longest_line INTEGER NOT NULL,
  PRIMARY KEY (game_id, letter),
  UNIQUE (game_id, verifier)
);
CREATE TABLE IF NOT EXISTS marks (
  game_id TEXT NOT NULL REFERENCES games (game_id),
  x INTEGER NOT NULL,
  y INTEGER NOT NULL,
  seat TEXT NOT NULL,
  turn INTEGER NOT NULL,
  move_number INTEGER NOT NULL,
  PRIMARY KEY (game_id, x, y)
);
CREATE INDEX IF NOT EXISTS games_by_creation ON games (created_at);
DROP INDEX IF EXISTS games_one_unfinished;
CREATE UNIQUE INDEX IF NOT EXISTS games_one_unfinished
  ON games ((+ 'unfinished')) WHERE {UNFINISHED_PREDICATE};
DROP INDEX IF EXISTS marks_by_turn;
CREATE UNIQUE INDEX IF NOT EXISTS marks_by_turn ON marks (game_id, turn);
CREATE INDEX IF NOT EXISTS seats_by_verifier ON seats (verifier);
CREATE TABLE IF NOT EXISTS events (
  game_id TEXT NOT NULL REFERENCES games (game_id),
  id INTEGER NOT NULL,
  at TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  PRIMARY KEY (game_id, id)
);
"""

GAME_MUTABLE_COLUMNS = (
    "phase = ?, turn = ?, current_player = ?, "
    "turn_started_at = ?, turn_deadline = ?, move_count = ?, "
    "players_joined = ?, outcome_json = ?, last_event_id = ?"
)

SEAT_PROJECTION_COLUMNS = (
    "joined = ?, eliminated = ?, consecutive_timeouts = ?, moves = ?, "
    "messages = ?, chat_messages_remaining = ?, longest_line = ?"
)

SEAT_INSERT_COLUMNS = (
    "joined, eliminated, consecutive_timeouts, moves, messages, "
    "chat_messages_remaining, longest_line"
)

SEAT_PROJECTION_FIELDS = (
    "joined",
    "eliminated",
    "consecutive_timeouts",
    "moves",
    "messages",
    "chat_messages_remaining",
    "longest_line",
)


def dumps(value: Any) -> str:
    """Compact deterministic JSON used for stored payloads."""
    return json.dumps(value, separators=(",", ":"))


def storage_ts(at: dt.datetime) -> str:
    """Fixed-width stored timestamp: always six fractional digits.

    Text ordering must equal time ordering (the public listing sorts
    ``created_at`` text), so a whole-second time may not collide with a
    fractional one; the public view format is unchanged (``format_ts``).
    """
    return (
        at.astimezone(dt.UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


def loads(text: str) -> Any:
    return json.loads(text)


class Storage:
    """One serialized connection to the data directory's SQLite database."""

    def __init__(self, conn: sqlite3.Connection, *, before_commit: Any = None) -> None:
        self._conn = conn
        self._lock = threading.RLock()
        self._before_commit = before_commit

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @classmethod
    def open(cls, data_dir: Path | str, *, before_commit: Any = None) -> Storage:
        """Open (creating if needed) the database with WAL and keys on."""
        data_dir = Path(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(data_dir / "polytoe.db"),
            check_same_thread=False,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(SCHEMA)
            cls._migrate_created_at(conn)
            return cls(conn, before_commit=before_commit)
        except BaseException:
            conn.close()
            raise

    @staticmethod
    def _migrate_created_at(conn: sqlite3.Connection) -> None:
        """ "Rewrite older whole-second ``created_at`` values to fixed width.

        Databases written before the fixed-width form must sort correctly
        after reopen; ``format_ts`` omits zero fractions, so a whole-second
        value would sort inconsistently next to the new six-digit form.
        """
        rows = conn.execute("SELECT game_id, created_at FROM games").fetchall()
        for row in rows:
            fixed = storage_ts(dt.datetime.fromisoformat(row["created_at"]))
            if fixed != row["created_at"]:
                conn.execute(
                    "UPDATE games SET created_at = ? WHERE game_id = ?",
                    (fixed, row["game_id"]),
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """One short write transaction; a failure rolls everything back."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                if self._before_commit is not None:
                    self._before_commit()
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------------
    # Writes (caller orchestrates inside one transaction)
    # ------------------------------------------------------------------

    def insert_events(self, game_id: str, events: Sequence[dict[str, Any]]) -> None:
        """Append events; ids must continue the committed log."""
        rows = [
            (game_id, event["id"], event["at"], event["type"], dumps(event))
            for event in events
        ]
        self._conn.executemany(
            "INSERT INTO events (game_id, id, at, kind, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            rows,
        )

    def insert_game_row(self, game_id: str, name: str, game: Game) -> None:
        """Insert the full games row for a freshly created game."""
        self._conn.execute(
            "INSERT INTO games (game_id, config_json, name, created_at, "
            "phase, turn, current_player, turn_started_at, turn_deadline, "
            "move_count, players_joined, outcome_json, last_event_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                game_id,
                dumps(game.config.to_dict()),
                name,
                storage_ts(game.created_at),  # type: ignore[arg-type]
                game.phase,
                game.turn,
                game.current_player,
                format_ts(game.turn_started_at)
                if game.turn_started_at is not None
                else None,
                format_ts(game.turn_deadline)
                if game.turn_deadline is not None
                else None,
                game.move_count,
                sum(1 for seat in game.seats.values() if seat.joined),
                dumps(game.outcome) if game.outcome is not None else None,
                game.last_event_id,
            ),
        )

    def update_game_row(self, game: Game) -> None:
        """Refresh the mutable projection columns from the engine state."""
        cursor = self._conn.execute(
            f"UPDATE games SET {GAME_MUTABLE_COLUMNS} WHERE game_id = ?",
            (
                game.phase,
                game.turn,
                game.current_player,
                format_ts(game.turn_started_at)
                if game.turn_started_at is not None
                else None,
                format_ts(game.turn_deadline)
                if game.turn_deadline is not None
                else None,
                game.move_count,
                sum(1 for seat in game.seats.values() if seat.joined),
                dumps(game.outcome) if game.outcome is not None else None,
                game.last_event_id,
                str(game.game_id),
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"missing games row for {game.game_id}")

    def insert_seat(
        self, game_id: str, letter: str, verifier: str, label: str = ""
    ) -> None:
        self._conn.execute(
            "INSERT INTO seats (game_id, letter, label, verifier, "
            f"{SEAT_INSERT_COLUMNS}) VALUES (?, ?, ?, ?, 0, 0, 0, 0, 0, 0, 0)",
            (game_id, letter, label, verifier),
        )

    def update_seat_rows(self, game: Game) -> None:
        """Refresh per-seat projection counters; label/verifier stay put."""
        for letter in sorted(game.seats):
            seat = game.seats[letter]
            values = tuple(getattr(seat, f) for f in SEAT_PROJECTION_FIELDS)
            cursor = self._conn.execute(
                f"UPDATE seats SET {SEAT_PROJECTION_COLUMNS} "
                "WHERE game_id = ? AND letter = ?",
                (*values, str(game.game_id), letter),
            )
            if cursor.rowcount != 1:
                raise RuntimeError(f"missing seat row {game.game_id}/{letter}")

    def insert_marks(self, game_id: str, events: Sequence[dict[str, Any]]) -> None:
        """Persist the marks of new move events (unique per cell)."""
        rows = [
            (
                game_id,
                event["x"],
                event["y"],
                event["player"],
                event["turn"],
                event["move_count"],
            )
            for event in events
            if event["type"] == "move"
        ]
        self._conn.executemany(
            "INSERT INTO marks (game_id, x, y, seat, turn, move_number) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def game_row(self, game_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM games WHERE game_id = ?", (game_id,)
        ).fetchone()

    def seat_rows(self, game_id: str) -> list[sqlite3.Row]:
        return list(
            self._conn.execute(
                "SELECT * FROM seats WHERE game_id = ? ORDER BY letter",
                (game_id,),
            )
        )

    def labels(self, game_id: str) -> dict[str, str]:
        """Private seat labels (admin reads only)."""
        return {row["letter"]: row["label"] for row in self.seat_rows(game_id)}

    def event_payloads(self, game_id: str) -> list[dict[str, Any]]:
        """Full committed event stream in id order (replay authority)."""
        return [
            loads(row[0])
            for row in self._conn.execute(
                "SELECT payload_json FROM events WHERE game_id = ? ORDER BY id",
                (game_id,),
            )
        ]

    def historical_events_after(
        self, game_id: str, after: int, limit: int
    ) -> tuple[int, list[dict[str, Any]]] | None:
        """Immutable game head and page in one read snapshot, else use live state."""
        # Explicit deferred BEGIN: the connection context ends the snapshot
        # before any live settlement or wait, without invoking the write hook.
        with self._lock, self._conn:
            self._conn.execute("BEGIN")
            row = self._conn.execute(
                "SELECT last_event_id FROM games WHERE game_id = ? AND phase IN (?, ?)",
                (game_id, FINISHED, TERMINATED),
            ).fetchone()
            if row is None:
                return None
            head = row["last_event_id"]
            # The service rejects cursors beyond the head, including values
            # too large to bind as SQLite integers.
            if after >= head:
                return head, []
            events = self._conn.execute(
                "SELECT payload_json FROM events WHERE game_id = ? AND id > ? "
                "ORDER BY id LIMIT ?",
                (game_id, after, limit),
            )
            return head, [loads(event[0]) for event in events]

    def count_marks(self, game_id: str) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM marks WHERE game_id = ?", (game_id,)
            ).fetchone()[0]
        )

    def mark_rows(self, game_id: str) -> list[sqlite3.Row]:
        """ "Stored marks for replay parity verification (id order)."""
        return list(
            self._conn.execute(
                "SELECT x, y, seat, turn, move_number FROM marks "
                "WHERE game_id = ? ORDER BY x, y",
                (game_id,),
            )
        )

    def find_seat_by_verifier(self, verifier: str) -> tuple[str, str] | None:
        """Resolve a credential verifier to (game_id, letter)."""
        row = self._conn.execute(
            "SELECT game_id, letter FROM seats WHERE verifier = ?",
            (verifier,),
        ).fetchone()
        if row is None:
            return None
        return row["game_id"], row["letter"]

    def unfinished_row(self) -> sqlite3.Row | None:
        return self._conn.execute(
            f"SELECT * FROM games WHERE {UNFINISHED_PREDICATE}"
        ).fetchone()

    def earliest_deadline(self) -> str | None:
        """Only the single unfinished game can have a running clock."""
        row = self.unfinished_row()
        return (
            row["turn_deadline"] if row is not None and row["phase"] == ACTIVE else None
        )

    def list_rows(self, offset: int, limit: int) -> list[sqlite3.Row]:
        """Newest projections first, excluding private names and results."""
        # SQLite binds signed 64-bit integers. A larger offset is past any row.
        if offset >= 1 << 63:
            return []
        return list(
            self._conn.execute(
                "SELECT game_id, created_at, phase, players_joined, config_json, "
                "move_count, turn, turn_started_at, last_event_id FROM games "
                "ORDER BY created_at DESC, rowid DESC "
                "LIMIT ? OFFSET ?",
                (limit, offset),
            )
        )

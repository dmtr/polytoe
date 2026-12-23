"""Gate-2 reviewer correction regressions (committed with the fixes).

Covers the gate-2 review findings: response cursors built under the lock,
deadline reads serialized with writes, scheduler shutdown, fail-closed admin
credentials with full startup unwind, enforced uniqueness invariants, deep
replay parity, timeout-first admin actions, /me joined authorization,
scheduler commits observed without settling reads, an abrupt subprocess exit
at the pre-commit seam, monotonic long-poll budgets and sorted listings.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import T0, small_config, wait_until

from polytoe.clock import FakeClock
from polytoe.errors import EngineError
from polytoe.service import PolytoeService

TOKEN_FILENAME = "admin_token"


def seated_and_joined(
    service: PolytoeService, **overrides
) -> tuple[str, dict[str, str]]:
    """Create a waiting game and join every seat: active play, turn 1, A."""
    out = service.create_game(config=small_config(**overrides))
    game_id = out["game"]["game_id"]
    tokens = {inv["letter"]: inv["token"] for inv in out["invitations"]}
    for token in tokens.values():
        service.join(token)
    return game_id, tokens


def fresh_waiting(service: PolytoeService) -> str:
    """Create a single waiting game; return its id."""
    return service.create_game(config=small_config())["game"]["game_id"]


def db_path(db_path) -> str:
    return str(db_path / "polytoe.db")


class LockProbe:
    """Keep the real service lock, but control its acquisition/release edges."""

    def __init__(self, lock, *, on_contention=None, after_exit=None):
        self.lock = lock
        self.on_contention = on_contention
        self.after_exit = after_exit

    def __enter__(self):
        if not self.lock.acquire(blocking=False):
            if self.on_contention:
                self.on_contention()
            assert self.lock.acquire(timeout=5)

    def __exit__(self, *exc):
        self.lock.release()
        if self.after_exit:
            self.after_exit()


class TestResponseCursors:
    @pytest.mark.parametrize("action", ["move", "chat"])
    def test_cursor_unaffected_by_rolled_back_writer(self, service, action):
        game_id, seats = seated_and_joined(service)
        head = service._storage.game_row(game_id)["last_event_id"]
        version = service.notifier.version()
        unlocked = threading.Event()
        staged = threading.Event()
        release = threading.Event()

        def after_exit():
            # Interrupt the first caller immediately after unlocking. Any
            # cursor read outside the lock will see the uncommitted pause.
            if not unlocked.is_set():
                unlocked.set()
                assert staged.wait(5)

        def before_commit():
            if unlocked.is_set():
                staged.set()
                assert release.wait(5)
                raise OSError("injected rollback")

        def pause():
            assert unlocked.wait(5)
            service.pause(game_id)

        service._lock = LockProbe(service._lock, after_exit=after_exit)
        service._storage._before_commit = before_commit
        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(pause)
            try:
                if action == "move":
                    result = service.move(game_id, seats["A"], 1, 0, 0)
                    head += 2
                else:
                    result = service.send_chat(game_id, seats["A"], "hello")
                    head += 1
                assert staged.is_set()
                assert service._games[game_id].last_event_id == head + 1
                assert result["last_event_id"] == head
                assert service.notifier.version() == version + 1
            finally:
                release.set()
            with pytest.raises(OSError, match="injected rollback"):
                writer.result(timeout=5)
        row = service._storage.game_row(game_id)
        assert row["phase"] == "active"
        assert row["last_event_id"] == head
        assert service.notifier.version() == version + 1


class TestDeadlineSerialization:
    def test_rolled_back_deadline_write_keeps_committed_wake(self, service):
        game_id, _ = seated_and_joined(service)
        head = service._storage.game_row(game_id)["last_event_id"]
        committed = service.earliest_deadline()
        assert committed == T0 + dt.timedelta(minutes=2)
        staged = threading.Event()
        reading = threading.Event()

        def before_commit():
            assert service._storage.earliest_deadline() is None
            staged.set()
            assert reading.wait(5)
            raise OSError("injected rollback")

        service._lock = LockProbe(service._lock, on_contention=reading.set)
        service._storage._before_commit = before_commit
        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(service.pause, game_id)
            assert staged.wait(5)
            # The reader attempts the service lock while the deadline is NULL.
            assert service.earliest_deadline() == committed
            assert reading.is_set()
            with pytest.raises(OSError, match="injected rollback"):
                writer.result(timeout=5)
        row = service._storage.game_row(game_id)
        assert row["phase"] == "active"
        assert row["last_event_id"] == head


class TestShutdown:
    def test_scheduler_thread_dead_before_storage_closes(self, tmp_path, monkeypatch):
        service = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        reading = threading.Event()
        finished = threading.Event()
        deadline = service.earliest_deadline
        close = service._storage.close

        def last_read():
            reading.set()
            assert service._scheduler._stop.wait(5)
            # Even after stop is signaled, this read needs the service lock
            # to observe closure without touching storage.
            with pytest.raises(EngineError) as error:
                deadline()
            assert error.value.code == "service_closed"
            finished.set()

        def checked_close():
            assert finished.is_set()
            assert not thread.is_alive()
            close()

        service._lock = LockProbe(service._lock)
        monkeypatch.setattr(service, "earliest_deadline", last_read)
        monkeypatch.setattr(service._storage, "close", checked_close)
        service.start()
        thread = service._scheduler._thread
        assert thread is not None and reading.wait(5)
        service.shutdown()
        with pytest.raises(EngineError) as error:
            service.start()
        assert error.value.code == "service_closed"
        # The lock was freed with the scheduler fully stopped.
        fresh = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        fresh.shutdown()

    @pytest.mark.parametrize("gate", ["version", "lock"])
    def test_shutdown_before_poll_read(self, service, monkeypatch, gate):
        game_id = fresh_waiting(service)
        reached = threading.Event()
        release = threading.Event()
        version = service.notifier.version

        def before_version():
            reached.set()
            assert release.wait(5)
            return version()

        if gate == "version":
            monkeypatch.setattr(service.notifier, "version", before_version)
        else:
            service._lock = LockProbe(service._lock, on_contention=reached.set)

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                # No scheduler started: hold the RLock to force shutdown to
                # finish before the poll can acquire it and touch storage.
                with service._lock:
                    poll = pool.submit(
                        service.events_page, game_id, after=1, timeout=60
                    )
                    assert reached.wait(5)
                    service.shutdown()
            finally:
                release.set()
            with pytest.raises(EngineError) as error:
                poll.result(timeout=5)
            assert error.value.code == "service_closed"

    @pytest.mark.parametrize(
        "operation",
        [
            "list_games",
            "get_game",
            "get_me",
            "create_game",
            "settle_due",
            "earliest_deadline",
        ],
    )
    def test_shutdown_before_request_acquires_lock(self, service, operation):
        game_id, seats = seated_and_joined(service)
        args = {"get_game": (game_id,), "get_me": (game_id, seats["A"])}
        reached = threading.Event()
        service._lock = LockProbe(service._lock, on_contention=reached.set)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with service._lock:
                request = pool.submit(
                    getattr(service, operation), *args.get(operation, ())
                )
                assert reached.wait(5)
                service.shutdown()
            with pytest.raises(EngineError) as error:
                request.result(timeout=5)
            assert error.value.code == "service_closed"

    def test_shutdown_cannot_split_listing_after_settlement(self, service, monkeypatch):
        game_id = fresh_waiting(service)
        settled = threading.Event()
        closing = threading.Event()
        settle_due = service.settle_due

        def after_settlement():
            count = settle_due()
            settled.set()
            assert closing.wait(5)
            return count

        service._lock = LockProbe(service._lock, on_contention=closing.set)
        monkeypatch.setattr(service, "settle_due", after_settlement)
        with ThreadPoolExecutor(max_workers=1) as pool:
            listing = pool.submit(service.list_games)
            assert settled.wait(5)
            service.shutdown()
            # Without the outer listing lock, shutdown finishes uncontended
            # and the subsequent listing query would run on closed storage.
            closing.set()
            assert listing.result(timeout=5)["games"][0]["game_id"] == game_id

    def test_shutdown_waits_for_in_flight_poll_read(self, service, monkeypatch):
        game_id = fresh_waiting(service)
        service._games.clear()  # force an actual SQLite read
        reading = threading.Event()
        closing = threading.Event()
        game_row = service._storage.game_row

        def read_row(game_id):
            reading.set()
            assert closing.wait(5)
            return game_row(game_id)

        service._lock = LockProbe(service._lock, on_contention=closing.set)
        monkeypatch.setattr(service._storage, "game_row", read_row)
        with ThreadPoolExecutor(max_workers=1) as pool:
            poll = pool.submit(service.events_page, game_id)
            assert reading.wait(5)
            service.shutdown()
            assert poll.result(timeout=5)["last_event_id"] == 1

    def test_shutdown_closes_outstanding_polls(self, service, monkeypatch):
        game_id = fresh_waiting(service)
        waiting = set()
        both_waiting = threading.Event()
        condition = service.notifier._cond
        wait = condition.wait

        def observed_wait(timeout):
            # Still holding the condition: publish cannot race ahead of wait.
            waiting.add(threading.get_ident())
            if len(waiting) == 2:
                both_waiting.set()
            assert wait(min(timeout, 5)), "shutdown did not wake the poll"
            return True

        monkeypatch.setattr(condition, "wait", observed_wait)
        with ThreadPoolExecutor(max_workers=2) as pool:
            polls = [
                pool.submit(service.events_page, game_id, after=1, timeout=60)
                for _ in range(2)
            ]
            assert both_waiting.wait(5)
            service.shutdown()
            for poll in polls:
                with pytest.raises(EngineError) as error:
                    poll.result(timeout=5)
                assert error.value.code == "service_closed"

    def test_publish_storm_cannot_break_orderly_shutdown(self, service):
        service.start()
        stop = threading.Event()
        published = threading.Event()

        def spam():
            for _ in range(10_000):
                if stop.is_set():
                    break
                service.notify_commit()
                published.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            spammer = pool.submit(spam)
            assert published.wait(5)
            service.shutdown()
            stop.set()
            spammer.result(timeout=5)
        thread = service._scheduler._thread
        assert thread is None or not thread.is_alive()


class TestAdminTokenFailClosed:
    @pytest.mark.parametrize(
        "damage",
        [
            pytest.param(lambda raw: b"   \n", id="whitespace"),
            pytest.param(lambda raw: raw[:-1], id="truncated"),
            pytest.param(lambda raw: raw[:8] + b"\n", id="fragment"),
            pytest.param(lambda raw: b"x" + raw[1:], id="wrong-prefix"),
            pytest.param(lambda raw: raw[:-2] + b"+" + raw[-1:], id="alphabet"),
            pytest.param(lambda raw: raw[:-1] + b"B", id="noncanonical"),
            pytest.param(lambda raw: raw[:-1] + b"\xff", id="non-ascii"),
            pytest.param(lambda raw: raw + b" ", id="trailing-space"),
            pytest.param(lambda raw: raw + b"\n" + raw, id="two-values"),
        ],
    )
    def test_malformed_file_rejected_and_lock_released(self, tmp_path, clock, damage):
        PolytoeService.open(tmp_path, clock=clock).shutdown()
        path = tmp_path / TOKEN_FILENAME
        original = path.read_bytes()
        path.write_bytes(damage(original.rstrip()))
        with pytest.raises(EngineError) as info:
            PolytoeService.open(tmp_path, clock=clock)
        assert info.value.code == "invalid_credential"
        if (
            info.value.message != "admin token file is empty or malformed"
            or info.value.details
        ):
            pytest.fail("unexpected details in credential error")
        # The failed startup released the process lock: a retry opens.
        path.write_bytes(original)
        service = PolytoeService.open(tmp_path, clock=clock)
        try:
            assert service.verify_admin(original.decode().strip())
            assert not service.verify_admin("")
        finally:
            service.shutdown()

    def test_permissive_token_file_mode_rejected(self, tmp_path, clock):
        PolytoeService.open(tmp_path, clock=clock).shutdown()
        (tmp_path / TOKEN_FILENAME).chmod(0o644)
        with pytest.raises(EngineError) as info:
            PolytoeService.open(tmp_path, clock=clock)
        assert info.value.code == "invalid_credential"

    def test_leftover_temp_file_published_owner_only(self, tmp_path, clock):
        tmp = tmp_path / (TOKEN_FILENAME + ".tmp")
        tmp.touch()
        tmp.chmod(0o644)
        service = PolytoeService.open(tmp_path, clock=clock)
        try:
            assert not tmp.exists()
            assert (tmp_path / TOKEN_FILENAME).stat().st_mode & 0o777 == 0o600
        finally:
            service.shutdown()

    def test_failed_restart_pause_unwinds_lock_and_storage(self, tmp_path):
        clock = FakeClock(T0)
        data_dir = tmp_path / "d"
        service = PolytoeService.open(data_dir, clock=clock)
        game_id, _ = seated_and_joined(service)
        service.shutdown()
        clock.advance(10_000)

        def before_commit():
            raise OSError("injected crash during the restart pause")

        with pytest.raises(OSError):
            PolytoeService.open(data_dir, clock=clock, before_commit=before_commit)
        # The failed startup released the process lock and closed storage.
        reopened = PolytoeService.open(data_dir, clock=clock)
        try:
            assert reopened.get_summary(game_id)["status"] == "paused"
        finally:
            reopened.shutdown()


class TestUniquenessEnforced:
    def test_second_unfinished_game_in_any_phase_rejected(self, tmp_path):
        service = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        try:
            seated_and_joined(service)
            conn = sqlite3.connect(db_path(tmp_path / "d"))
            try:
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO games (game_id, config_json, name, "
                        "created_at, phase, turn, current_player, "
                        "turn_started_at, turn_deadline, move_count, "
                        "players_joined, outcome_json, last_event_id) "
                        "SELECT "
                        "'7fffffff-ffff-4fff-8fff-ffffffffffff', "
                        "config_json, name, created_at, 'waiting', turn, "
                        "current_player, turn_started_at, turn_deadline, "
                        "move_count, players_joined, outcome_json, "
                        "last_event_id FROM games LIMIT 1"
                    )
            finally:
                conn.close()
        finally:
            service.shutdown()

    def test_second_mark_in_same_game_and_turn_rejected(self, tmp_path):
        service = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        try:
            game_id, tokens = seated_and_joined(service)
            service.move(game_id, tokens["A"], 1, 0, 0)
            conn = sqlite3.connect(db_path(tmp_path / "d"))
            try:
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO marks (game_id, x, y, seat, turn, "
                        "move_number) VALUES (?, 4, 4, 'A', 1, 2)",
                        (game_id,),
                    )
            finally:
                conn.close()
        finally:
            service.shutdown()

    def test_existing_database_gets_intended_indexes_on_reopen(self, tmp_path):
        data_dir = tmp_path / "d"
        PolytoeService.open(data_dir, clock=FakeClock(T0)).shutdown()
        conn = sqlite3.connect(db_path(data_dir))
        try:
            # Simulate a database written by the pre-fix code: a per-phase
            # unique slot and non-unique per-turn marks index.
            conn.executescript(
                "DROP INDEX IF EXISTS games_one_unfinished;"
                "DROP INDEX IF EXISTS marks_by_turn;"
                "DROP INDEX IF EXISTS seats_by_verifier;"
                "CREATE UNIQUE INDEX games_one_unfinished ON games (phase)"
                " WHERE phase IN ('waiting', 'active', 'paused');"
                "CREATE INDEX marks_by_turn ON marks (game_id, turn);"
            )
        finally:
            conn.close()
        # Reopen migrates to the intended unique indexes.
        PolytoeService.open(data_dir, clock=FakeClock(T0)).shutdown()
        conn = sqlite3.connect(db_path(data_dir))
        try:
            rows = dict(
                conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
                    "AND name IN ('games_one_unfinished', 'marks_by_turn', "
                    "'seats_by_verifier')"
                ).fetchall()
            )
        finally:
            conn.close()
        assert set(rows) == {
            "games_one_unfinished",
            "marks_by_turn",
            "seats_by_verifier",
        }
        assert "UNIQUE" in rows["games_one_unfinished"]
        assert "'unfinished'" in rows["games_one_unfinished"]
        assert "UNIQUE" in rows["marks_by_turn"]
        assert "(verifier)" in rows["seats_by_verifier"]


class TestReplayParityDepth:
    def _reopen(self, data_dir, tweak):
        clock = FakeClock(T0)
        service = PolytoeService.open(data_dir, clock=clock)
        game_id, tokens = seated_and_joined(service)
        service.move(game_id, tokens["A"], 1, 0, 0)
        service.pause(game_id)  # paused: restart must not load it
        service.shutdown()
        conn = sqlite3.connect(db_path(data_dir))
        try:
            tweak(conn, game_id)
            conn.commit()
        finally:
            conn.close()
        return clock, game_id

    def _assert_detected(self, tmp_path, tweak, needle):
        clock, game_id = self._reopen(tmp_path / "d", tweak)
        reopened = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            with pytest.raises(RuntimeError) as info:
                reopened.get_game(game_id)
            assert needle in str(info.value)
        finally:
            reopened.shutdown()

    def test_mark_coordinate_tamper_detected(self, tmp_path):
        self._assert_detected(
            tmp_path,
            lambda conn, gid: conn.execute(
                "UPDATE marks SET x = 1, y = 0 WHERE game_id = ? AND x = 0",
                (gid,),
            ),
            "marks mismatch",
        )

    def test_mark_seat_tamper_detected(self, tmp_path):
        self._assert_detected(
            tmp_path,
            lambda conn, gid: conn.execute(
                "UPDATE marks SET seat = 'B' WHERE game_id = ?", (gid,)
            ),
            "marks mismatch",
        )

    def test_config_tamper_detected(self, tmp_path):
        self._assert_detected(
            tmp_path,
            lambda conn, gid: conn.execute(
                "UPDATE games SET config_json = "
                "REPLACE(config_json, '\"win_length\":3', '\"win_length\":4') "
                "WHERE game_id = ?",
                (gid,),
            ),
            "config mismatch",
        )

    def test_created_at_tamper_detected(self, tmp_path):
        self._assert_detected(
            tmp_path,
            lambda conn, gid: conn.execute(
                "UPDATE games SET created_at = '2026-01-01T13:00:00Z' "
                "WHERE game_id = ?",
                (gid,),
            ),
            "created_at mismatch",
        )


class TestAtomicDecisions:
    @pytest.mark.parametrize(
        "action, error, effects",
        [
            ("pause", None, ["game_paused"]),
            ("terminate", None, ["game_terminated"]),
            ("resume", "invalid_state", []),
            ("move", "stale_turn", []),
            ("chat", None, ["chat"]),
        ],
    )
    def test_deadline_reached_during_authoritative_read(
        self, service, monkeypatch, action, error, effects
    ):
        game_id, seats = seated_and_joined(service)
        storage = service._storage
        game_row = storage.game_row
        head = game_row(game_id)["last_event_id"]
        now = service.clock.now
        version = service.notifier.version()
        samples = []
        commits = []

        def read_row(key):
            row = game_row(key)
            if storage._conn.in_transaction:
                service.clock.advance(120)
            return row

        def sample():
            assert storage._conn.in_transaction
            samples.append(now())
            return samples[-1]

        def before_commit():
            # Advancing fake time wakes waiters; the write must not yet do so.
            assert service.notifier.version() == version + 1
            commits.append(game_row(game_id)["last_event_id"])

        monkeypatch.setattr(storage, "game_row", read_row)
        monkeypatch.setattr(service.clock, "now", sample)
        storage._before_commit = before_commit
        actions = {
            "pause": lambda: service.pause(game_id),
            "terminate": lambda: service.terminate(game_id),
            "resume": lambda: service.resume(game_id),
            "move": lambda: service.move(game_id, seats["A"], 1, 0, 0),
            "chat": lambda: service.send_chat(game_id, seats["A"], "hello"),
        }
        if error:
            with pytest.raises(EngineError) as info:
                actions[action]()
            assert info.value.code == error
        else:
            actions[action]()
        assert samples == [T0 + dt.timedelta(seconds=120)]
        assert commits == [head + 2 + len(effects)]
        assert service.notifier.version() == version + 2
        assert not storage._conn.in_transaction
        events = storage.event_payloads(game_id)[head:]
        assert [e["type"] for e in events] == ["turn_timeout", "turn_started", *effects]
        assert {e["at"] for e in events} == {"2026-01-01T12:02:00Z"}
        assert storage.count_marks(game_id) == 0

    @pytest.mark.parametrize("due", [False, True])
    def test_pre_commit_engine_error_never_retries_or_publishes(self, service, due):
        game_id, seats = seated_and_joined(service)
        storage = service._storage
        head = storage.game_row(game_id)["last_event_id"]
        if due:
            service.clock.advance(120)
        version = service.notifier.version()
        attempts = []

        def fail_once():
            attempts.append(storage.game_row(game_id)["last_event_id"])
            if len(attempts) == 1:
                raise EngineError("injected_failure", "pre-commit failure")

        storage._before_commit = fail_once
        with pytest.raises(EngineError) as info:
            service.move(game_id, seats["A"], 1, 0, 0)
        assert info.value.code == "injected_failure"
        assert attempts == [head + 2]
        assert service.notifier.version() == version
        assert game_id not in service._games
        assert storage.game_row(game_id)["last_event_id"] == head
        assert len(storage.event_payloads(game_id)) == head
        assert storage.count_marks(game_id) == 0


class TestTimeoutFirstAdmin:
    def test_create_commits_timeout_even_when_slot_stays_busy(self, service):
        game_id, _ = seated_and_joined(service)
        storage = service._storage
        head = storage.game_row(game_id)["last_event_id"]
        service.clock.advance(120)
        version = service.notifier.version()
        with pytest.raises(EngineError) as info:
            service.create_game()
        assert info.value.code == "game_busy"
        assert service.notifier.version() == version + 1
        assert storage.unfinished_row()["game_id"] == game_id
        assert storage.game_row(game_id)["current_player"] == "B"
        assert [e["type"] for e in storage.event_payloads(game_id)[head:]] == [
            "turn_timeout",
            "turn_started",
        ]

    def test_create_takes_slot_freed_by_due_elimination(self, service):
        game_id, _ = seated_and_joined(service, max_consecutive_timeouts=1)
        service.clock.advance(120)
        assert service.settle_due() == 1  # A eliminated; B and C remain
        storage = service._storage
        head = storage.game_row(game_id)["last_event_id"]
        service.clock.advance(120)
        version = service.notifier.version()
        created = service.create_game()["game"]
        assert service.notifier.version() == version + 2
        assert created["status"] == "waiting"
        assert storage.unfinished_row()["game_id"] == created["game_id"] != game_id
        assert storage.game_row(game_id)["phase"] == "finished"
        events = storage.event_payloads(game_id)[head:]
        assert [e["type"] for e in events] == [
            "turn_timeout",
            "player_eliminated",
            "game_finished",
        ]
        assert events[-1]["winner"] == "C"

    def test_due_timeout_settles_before_rejected_pause(self, service):
        game_id, tokens = seated_and_joined(service, max_consecutive_timeouts=1)
        service.clock.advance(120)
        service.pause(game_id)  # settles A's miss first, then pauses
        service.resume(game_id)  # fresh deadline for B
        service.clock.advance(120)
        with pytest.raises(EngineError) as info:
            # B's timeout settles first (only C remains: finished), so the
            # pause is rejected -- with the timeout effects persisted.
            service.pause(game_id)
        assert info.value.code == "invalid_state"
        summary = service.get_summary(game_id)
        assert summary["status"] == "finished"
        assert service.get_me(game_id, tokens["A"])["eliminated"] is True
        assert service.get_me(game_id, tokens["B"])["eliminated"] is True
        kinds = [e["type"] for e in service.events_page(game_id)["events"]]
        assert "turn_timeout" in kinds
        assert kinds[-1] == "game_finished"

    def test_due_timeout_settles_before_admin_terminate(self, service):
        game_id, tokens = seated_and_joined(service)
        service.clock.advance(120)
        terminated = service.terminate(game_id)
        assert terminated["status"] == "terminated"
        assert service.get_me(game_id, tokens["A"])["consecutive_timeouts"] == 1
        kinds = [e["type"] for e in service.events_page(game_id)["events"]]
        assert "turn_timeout" in kinds
        assert kinds[-1] == "game_terminated"


class TestMeAuthorization:
    def test_get_me_requires_joined_seat(self, service):
        out = service.create_game(config=small_config())
        game_id = out["game"]["game_id"]
        tokens = {inv["letter"]: inv["token"] for inv in out["invitations"]}
        with pytest.raises(EngineError) as info:
            service.get_me(game_id, tokens["A"])
        assert info.value.code == "not_joined"
        service.join(tokens["A"])
        me = service.get_me(game_id, tokens["A"])
        assert me["letter"] == "A"
        assert me["joined"] is True


class TestSchedulerCommits:
    def test_failed_timer_rolls_back_wakes_poll_and_stops_serving(
        self, service, monkeypatch
    ):
        game_id, _ = seated_and_joined(service)
        storage = service._storage
        head = storage.game_row(game_id)["last_event_id"]
        version = service.notifier.version()
        waiting = threading.Event()
        staged = threading.Event()
        queued = threading.Event()
        attempts = []
        wait = service.notifier.wait_for_change

        def bounded_wait(since, timeout):
            assert timeout is not None  # only the poll should reach a wait
            waiting.set()
            changed = wait(since, min(timeout, 5))
            assert changed != since, "scheduler failure did not wake the poll"
            return changed

        def fail_once():
            attempts.append(
                (threading.current_thread(), storage.game_row(game_id)["last_event_id"])
            )
            if len(attempts) == 1:
                queued.clear()  # ignore scheduler contention during start()
                staged.set()
                assert queued.wait(5)
                raise OSError("injected timer failure")

        monkeypatch.setattr(service.notifier, "wait_for_change", bounded_wait)
        service._lock = LockProbe(service._lock, on_contention=queued.set)
        storage._before_commit = fail_once
        with ThreadPoolExecutor(max_workers=1) as pool:
            poll = pool.submit(service.events_page, game_id, after=head, timeout=60)
            assert waiting.wait(5)
            # Start the scheduler overdue without a clock notification: only
            # the failure itself can wake the poll, not a fake-time advance.
            monkeypatch.setattr(
                service.clock, "now", lambda: T0 + dt.timedelta(seconds=120)
            )
            service.start()
            assert staged.wait(5)
            with pytest.raises(EngineError) as error:
                service.get_game(game_id)
            assert error.value.code == "scheduler_failed"
            with pytest.raises(EngineError) as error:
                poll.result(timeout=5)
            assert error.value.code == "scheduler_failed"
        thread = service._scheduler._thread
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert queued.is_set()
        with pytest.raises(EngineError) as error:
            service.start()
        assert error.value.code == "scheduler_failed"
        assert service.notifier.version() == version + 1
        assert attempts == [(thread, head + 2)]
        assert game_id not in service._games
        assert storage.game_row(game_id)["last_event_id"] == head
        assert len(storage.event_payloads(game_id)) == head
        service.shutdown()
        with PolytoeService.open(service.data_dir, clock=FakeClock(T0)) as reopened:
            assert reopened.get_summary(game_id)["status"] == "paused"
            assert (
                reopened.events_page(game_id, after=head)["events"][0]["type"]
                == "game_paused"
            )

    def test_scheduler_settles_without_any_settling_read(self, tmp_path):
        clock = FakeClock(T0)
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            service.start()
            game_id, tokens = seated_and_joined(service)
            head = service.get_summary(game_id)["last_event_id"]
            db = db_path(tmp_path / "d")
            service.clock.advance(120)

            def committed_turn():
                # Observe through a separate WAL reader: no service call
                # that could settle the deadline itself.
                conn = sqlite3.connect("file:" + db + "?mode=ro", uri=True)
                try:
                    return conn.execute(
                        "SELECT turn, current_player, last_event_id FROM games "
                        "WHERE game_id = ?",
                        (game_id,),
                    ).fetchone()
                finally:
                    conn.close()

            assert wait_until(lambda: committed_turn()[0] == 2)
            assert committed_turn()[1] == "B"
            assert committed_turn()[2] == head + 2
            me = service.get_me(game_id, tokens["A"])
            assert me["consecutive_timeouts"] == 1
        finally:
            service.shutdown()

    @pytest.mark.parametrize("scheduler_first", [True, False])
    def test_exact_deadline_race_between_move_and_scheduler(
        self, service, scheduler_first
    ):
        game_id, seats = seated_and_joined(service)
        head = service._storage.game_row(game_id)["last_event_id"]
        scheduler_due = threading.Event()
        staged = threading.Event()
        contended = threading.Event()
        done = threading.Event()
        settlements = []
        settle_due = service.settle_due

        def scheduler_settle():
            scheduler_due.set()
            if not scheduler_first:
                assert staged.wait(5)
            count = settle_due()
            settlements.append(count)
            done.set()
            return count

        move_thread = threading.current_thread()

        def on_contention():
            # The scheduler can also contend with start() on its initial read.
            if not staged.is_set():
                return
            competitor = move_thread if scheduler_first else service._scheduler._thread
            if threading.current_thread() is competitor:
                contended.set()

        def before_commit():
            if staged.is_set():
                return
            writer = service._scheduler._thread if scheduler_first else move_thread
            assert threading.current_thread() is writer
            staged.set()
            assert contended.wait(5)

        service._lock = LockProbe(service._lock, on_contention=on_contention)
        service._storage._before_commit = before_commit
        service.settle_due = scheduler_settle
        service.start()
        service.clock.advance(120)
        assert scheduler_due.wait(5)
        if scheduler_first:
            assert staged.wait(5)
        with pytest.raises(EngineError) as info:
            service.move(game_id, seats["A"], 1, 0, 0)
        assert info.value.code == "stale_turn"
        assert done.wait(5)
        assert settlements == [int(scheduler_first)]
        assert contended.is_set()
        # Inspect durable facts, never a service read that could settle a turn.
        row = service._storage.game_row(game_id)
        assert (row["turn"], row["current_player"], row["last_event_id"]) == (
            2,
            "B",
            head + 2,
        )
        assert row["move_count"] == service._storage.count_marks(game_id) == 0
        events = service._storage.event_payloads(game_id)[head:]
        assert [(e["type"], e["player"], e["turn"]) for e in events] == [
            ("turn_timeout", "A", 1),
            ("turn_started", "B", 2),
        ]


CRASH_SCRIPT = """\
import datetime
import json
import os
import sys

from polytoe.clock import FakeClock
from polytoe.service import PolytoeService

state = {"commits": 0}


def before_commit():
    state["commits"] += 1
    if state["commits"] == 5:
        # The move write dies abruptly inside its open transaction.
        os._exit(70)


service = PolytoeService.open(
    sys.argv[1],
    clock=FakeClock(datetime.datetime(2026, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)),
    before_commit=before_commit,
)
out = service.create_game(config=json.loads(sys.argv[2]))
tokens = {inv["letter"]: inv["token"] for inv in out["invitations"]}
game_id = out["game"]["game_id"]
for letter in sorted(tokens):
    service.join(tokens[letter])
service.move(game_id, tokens["A"], 1, 0, 0)  # dies inside its transaction
"""


class TestCrashSafety:
    def test_abrupt_subprocess_exit_at_pre_commit_seam(self, tmp_path):
        data_dir = tmp_path / "d"
        script = tmp_path / "crash.py"
        script.write_text(CRASH_SCRIPT)
        result = subprocess.run(
            [
                sys.executable,
                str(script),
                str(data_dir),
                json.dumps(small_config()),
            ],
            capture_output=True,
            check=False,
            timeout=60,
        )
        assert result.returncode == 70
        # Reopen recovers committed facts only: no partial move event or mark.
        service = PolytoeService.open(data_dir, clock=FakeClock(T0))
        try:
            listing = service.list_games()
            assert len(listing["games"]) == 1
            summary = listing["games"][0]
            assert summary["status"] == "paused"
            assert summary["move_count"] == 0
            events = service.events_page(summary["game_id"])["events"]
            assert [e["type"] for e in events] == [
                "game_created",
                "player_joined",
                "player_joined",
                "player_joined",
                "game_started",
                "turn_started",
                "game_paused",
            ]
        finally:
            service.shutdown()


class TestPollBudget:
    @pytest.mark.parametrize("days", [-1, 1])
    def test_utc_adjustment_does_not_change_poll_budget(
        self, tmp_path, monkeypatch, days
    ):
        clock = FakeClock(T0, monotonic=lambda: 100.0)
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        waits = []
        wait = service.notifier.wait_for_change

        def change_time(since, timeout):
            waits.append(timeout)
            if len(waits) == 1:
                clock.set(T0 + dt.timedelta(days=days))
            elif len(waits) == 2:
                clock.advance(4)
            else:
                assert len(waits) == 3
                clock.advance(6)
            # The clock published between the page read and the actual wait.
            assert wait(since, 0) > since
            return service.notifier.version()

        try:
            game_id = fresh_waiting(service)
            monkeypatch.setattr(service.notifier, "wait_for_change", change_time)
            page = service.events_page(game_id, after=1, timeout=10)
            assert waits == [10, 10, 6]
            assert page == {"events": [], "last_event_id": 1, "has_more": False}
        finally:
            service.shutdown()

    def test_fake_clock_poll_is_bounded_by_the_monotonic_budget(self, tmp_path):
        service = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        try:
            game_id, _ = seated_and_joined(service)
            head = service.get_summary(game_id)["last_event_id"]
            began = time.monotonic()
            page = service.events_page(game_id, after=head, timeout=1)
            elapsed = time.monotonic() - began
            # Fake time never advances: the monotonic budget must return.
            assert elapsed < 5
            assert page["events"] == []
            assert page["last_event_id"] == head
        finally:
            service.shutdown()


class TestListingOrder:
    def test_subsecond_creation_orders_newest_first(self, tmp_path):
        clock = FakeClock(T0)
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            first = fresh_waiting(service)
            service.terminate(first)
            clock.advance(0.000001)  # inside the same whole second
            second = fresh_waiting(service)
            service.terminate(second)
            listing = service.list_games()
            assert [g["game_id"] for g in listing["games"]] == [second, first]
            # The public view keeps the documented format either way.
            assert service.get_summary(first)["created_at"] == ("2026-01-01T12:00:00Z")
            assert service.get_summary(second)["created_at"] == (
                "2026-01-01T12:00:00.000001Z"
            )
        finally:
            service.shutdown()

    def test_reopen_migrates_old_created_at_format(self, tmp_path):
        clock = FakeClock(T0)
        data_dir = tmp_path / "d"
        service = PolytoeService.open(data_dir, clock=clock)
        first = fresh_waiting(service)
        service.terminate(first)
        clock.advance(0.000001)
        second = fresh_waiting(service)
        service.terminate(second)
        service.shutdown()
        conn = sqlite3.connect(db_path(data_dir))
        try:
            # Simulate the pre-fix whole-second storage format.
            conn.execute(
                "UPDATE games SET created_at = '2026-01-01T12:00:00Z' "
                "WHERE game_id = ?",
                (first,),
            )
            conn.commit()
        finally:
            conn.close()
        reopened = PolytoeService.open(data_dir, clock=clock)
        try:
            listing = reopened.list_games()
            # The migrated fixed-width value sorts the newer game first.
            assert [g["game_id"] for g in listing["games"]] == [second, first]
        finally:
            reopened.shutdown()

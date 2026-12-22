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


class TestResponseCursors:
    def test_move_cursor_unaffected_by_rolled_back_writer(self, tmp_path):
        clock = FakeClock(T0)
        owner = {"thread": None}

        def before_commit():
            if threading.current_thread() is owner["thread"]:
                raise OSError("injected rollback")

        service = PolytoeService.open(
            tmp_path / "d", clock=clock, before_commit=before_commit
        )
        try:
            game_id, tokens = seated_and_joined(service)
            head = service.get_summary(game_id)["last_event_id"]
            barrier = threading.Barrier(2, timeout=10)
            result: dict = {}

            def mover():
                barrier.wait()
                try:
                    result["move"] = service.move(game_id, tokens["A"], 1, 0, 0)
                except EngineError as error:
                    result["error"] = error

            def pauser():
                barrier.wait()
                owner["thread"] = threading.current_thread()
                try:
                    service.pause(game_id)
                except OSError:
                    result["rolled_back"] = True
                finally:
                    owner["thread"] = None

            threads = [threading.Thread(target=mover), threading.Thread(target=pauser)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(15)
            assert "error" not in result
            # The response reports exactly this move's committed cursor.
            assert result["move"]["last_event_id"] == head + 2
            summary = service.get_summary(game_id)
            assert summary["status"] == "active"
            assert summary["last_event_id"] == head + 2
        finally:
            service.shutdown()


class TestDeadlineSerialization:
    def test_rolled_back_deadline_write_keeps_committed_wake(self, tmp_path):
        clock = FakeClock(T0)
        fail = {"on": False}

        def before_commit():
            if fail["on"]:
                raise OSError("injected rollback")

        service = PolytoeService.open(
            tmp_path / "d", clock=clock, before_commit=before_commit
        )
        try:
            game_id, _ = seated_and_joined(service)
            committed = service.earliest_deadline()
            assert committed == clock.now() + dt.timedelta(minutes=2)
            fail["on"] = True
            with pytest.raises(OSError):
                service.pause(game_id)
            fail["on"] = False
            # The scheduler's next wake is computed from committed facts only.
            assert service.earliest_deadline() == committed
            summary = service.get_summary(game_id)
            assert summary["status"] == "active"
            assert summary["turn_deadline"] is not None
        finally:
            service.shutdown()


class TestShutdown:
    def test_scheduler_thread_dead_before_storage_closes(self, tmp_path):
        service = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        service.start()
        thread = service._scheduler._thread
        assert thread is not None and thread.is_alive()
        service.shutdown()
        assert not thread.is_alive()
        # The lock was freed with the scheduler fully stopped.
        fresh = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        fresh.shutdown()

    def test_shutdown_closes_outstanding_polls(self, tmp_path):
        clock = FakeClock(T0)
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            game_id, _tokens = seated_and_joined(service)
            head = service.get_summary(game_id)["last_event_id"]
            result: dict = {}

            def poll():
                try:
                    result["page"] = service.events_page(
                        game_id, after=head, timeout=60
                    )
                except EngineError as error:
                    result["error"] = error.code

            waiter = threading.Thread(target=poll)
            waiter.start()
            time.sleep(0.05)
            service.shutdown()
            service.notify_commit()  # wake any straggler waiter
            waiter.join(10)
            assert result.get("error") == "service_closed"
            assert "page" not in result
        finally:
            service.shutdown()

    def test_publish_storm_cannot_break_orderly_shutdown(self, tmp_path):
        service = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        service.start()
        stop = threading.Event()

        def spam():
            while not stop.is_set():
                service.notify_commit()

        spammer = threading.Thread(target=spam)
        spammer.start()
        time.sleep(0.05)
        service.shutdown()
        stop.set()
        spammer.join()
        thread = service._scheduler._thread
        assert thread is None or not thread.is_alive()


class TestAdminTokenFailClosed:
    def test_partial_token_file_rejected_and_lock_released(self, tmp_path):
        data_dir = tmp_path / "d"
        data_dir.mkdir()
        token_path = data_dir / TOKEN_FILENAME
        token_path.write_text("   \n")  # a crash-truncated (whitespace) file
        token_path.chmod(0o600)
        with pytest.raises(EngineError) as info:
            PolytoeService.open(data_dir, clock=FakeClock(T0))
        assert info.value.code == "invalid_credential"
        # The failed startup released the process lock: a retry opens.
        token_path.write_text("pt_retry_0123456789abcdef\n")
        token_path.chmod(0o600)
        service = PolytoeService.open(data_dir, clock=FakeClock(T0))
        try:
            assert service.verify_admin("pt_retry_0123456789abcdef")
            assert not service.verify_admin("")
        finally:
            service.shutdown()

    def test_permissive_token_file_mode_rejected(self, tmp_path):
        data_dir = tmp_path / "d"
        data_dir.mkdir()
        token_path = data_dir / TOKEN_FILENAME
        token_path.write_text("pt_permissive_0123456789abcdef\n")
        token_path.chmod(0o644)
        with pytest.raises(EngineError) as info:
            PolytoeService.open(data_dir, clock=FakeClock(T0))
        assert info.value.code == "invalid_credential"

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


class TestTimeoutFirstAdmin:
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

    def test_exact_deadline_race_between_move_and_scheduler(self, tmp_path):
        clock = FakeClock(T0)
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            service.start()
            game_id, tokens = seated_and_joined(service)
            barrier = threading.Barrier(2, timeout=10)
            outcome: dict = {}

            def mover():
                barrier.wait()
                try:
                    outcome["move"] = service.move(game_id, tokens["A"], 1, 0, 0)
                except EngineError as error:
                    outcome["error"] = error.code

            thread = threading.Thread(target=mover)
            thread.start()
            service.clock.advance(120)  # the deadline is exactly due
            barrier.wait()  # release the mover against the scheduler wake
            thread.join(15)
            # Exactly one winner; both outcomes are consistent.
            if "error" in outcome:
                assert outcome["error"] == "stale_turn"
            board = service.get_board(game_id)
            assert sum(row.count("A") for row in board["board"]) <= 1
            kinds = [e["type"] for e in service.events_page(game_id)["events"]]
            timeouts = [e for e in kinds if e == "turn_timeout"]
            if "error" in outcome:
                assert timeouts
                assert board["current_player"] == "B"
            else:
                assert board["turn"] == 2
                assert board["current_player"] == "B"
        finally:
            service.shutdown()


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

"""Durable storage: replay parity, rollback/crash safety, isolation."""

from __future__ import annotations

import secrets
import sqlite3

import pytest
from conftest import T0, small_config, started

from polytoe.clock import FakeClock
from polytoe.errors import EngineError
from polytoe.service import PolytoeService
from polytoe.storage import Storage


def make(service, **overrides):
    """Create a waiting game; return (game_id, tokens)."""
    out = service.create_game(config=small_config(**overrides))
    return (
        out["game"]["game_id"],
        {inv["letter"]: inv["token"] for inv in out["invitations"]},
    )


def me_views(svc, game_id, tokens):
    """PlayerState per letter, ordered; avoids comprehension-literal pitfalls."""
    views = {}
    for letter in sorted(tokens):
        views[letter] = svc.get_me(game_id, tokens[letter])
    return views


class TestStorageSetup:
    @pytest.mark.parametrize("failure", ["schema", "migration"])
    def test_setup_failure_closes_raw_connection(
        self, tmp_path, clock, monkeypatch, failure
    ):
        conn = sqlite3.connect(tmp_path / "polytoe.db", isolation_level=None)
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", lambda *args, **kwargs: conn)
            if failure == "schema":
                patch.setattr("polytoe.storage.SCHEMA", "INVALID SQL")
            else:

                def fail_migration(connection):
                    raise sqlite3.OperationalError("migration failed")

                patch.setattr(
                    Storage, "_migrate_created_at", staticmethod(fail_migration)
                )
            with pytest.raises(sqlite3.OperationalError):
                PolytoeService.open(tmp_path, clock=clock)
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")
        # The outer service also released the directory lock.
        PolytoeService.open(tmp_path, clock=clock).shutdown()

    def test_deadline_uses_unfinished_game_index(self, service):
        old, _ = make(service)
        service.terminate(old)
        assert service.earliest_deadline() is None
        game_id, _ = started(service)
        conn = service._storage._conn
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            assert service.earliest_deadline() is not None
        finally:
            conn.set_trace_callback(None)
        (lookup,) = statements
        plan = conn.execute("EXPLAIN QUERY PLAN " + lookup)
        assert any("games_one_unfinished" in row["detail"] for row in plan)
        service.pause(game_id)
        assert service.earliest_deadline() is None


class TestReplayParity:
    def test_replay_of_otherwise_identical_game_rejected(self, service):
        # Both games share the same creation time, settings, seats and outcome.
        first, _ = make(service)
        service.terminate(first)
        second, _ = make(service)
        service.terminate(second)
        service._storage._conn.execute(
            "UPDATE events SET payload_json = REPLACE(payload_json, ?, ?) "
            "WHERE game_id = ? AND id = 1",
            (second, first, second),
        )
        service._games.clear()
        with pytest.raises(RuntimeError, match="game_id mismatch"):
            service.get_game(second)
        assert second not in service._games

    def test_extra_projected_seat_rejected(self, service):
        game_id, _ = make(service)
        service._storage.insert_seat(game_id, "D", secrets.token_hex(32))
        service._games.clear()
        with pytest.raises(RuntimeError, match="unexpected seats"):
            service.get_game(game_id)
        assert game_id not in service._games

    def test_reopen_reproduces_views(self, tmp_path, clock):
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            game_id, tokens = started(service)
            service.send_chat(game_id, tokens["A"], "hello")
            service.move(game_id, tokens["A"], 1, 0, 0)
            service.move(game_id, tokens["B"], 2, 0, 1)
            service.pause(game_id)  # committed: restarts keep paused as-is
            before = (
                service.get_game(game_id),
                service.get_board(game_id),
                me_views(service, game_id, tokens),
                service.events_page(game_id),
            )
        finally:
            service.shutdown()
        clock.advance(3600)  # restart later in fake time
        reopened = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            after = (
                reopened.get_game(game_id),
                reopened.get_board(game_id),
                me_views(reopened, game_id, tokens),
                reopened.events_page(game_id),
            )
        finally:
            reopened.shutdown()
        assert after == before  # replay equals the persisted projection

    def test_projection_tamper_detected(self, tmp_path, clock):
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        game_id, _ = make(service)  # waiting: restart does not load it
        service.shutdown()
        conn = sqlite3.connect(str(tmp_path / "d" / "polytoe.db"))
        try:
            conn.execute(
                "UPDATE games SET move_count = 99 WHERE game_id = ?",
                (game_id,),
            )
            conn.commit()
        finally:
            conn.close()
        reopened = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            with pytest.raises(RuntimeError, match="move_count mismatch"):
                reopened.list_games()
            with pytest.raises(RuntimeError, match="move_count mismatch"):
                reopened.events_page(game_id, limit=1)
            with pytest.raises(RuntimeError, match="move_count mismatch"):
                reopened.get_game(game_id)
        finally:
            reopened.shutdown()

    def test_listing_replays_only_the_uncached_unfinished_game(
        self, service, monkeypatch
    ):
        first = service.create_game()["game"]["game_id"]
        terminated = service.terminate(first)
        waiting = service.create_game()["game"]
        service._games.clear()
        replayed = []
        payloads = service._storage.event_payloads

        def read_events(game_id):
            replayed.append(game_id)
            return payloads(game_id)

        monkeypatch.setattr(service._storage, "event_payloads", read_events)
        assert service.list_games(limit=1) == {"games": [waiting], "next_offset": 1}
        assert replayed == [waiting["game_id"]]
        assert service.list_games()["games"] == [waiting, terminated]
        assert service.list_games(offset=1)["games"] == [terminated]
        assert replayed == [waiting["game_id"]]
        assert set(service._games) == {waiting["game_id"]}
        # An explicit cold detail load still replays and verifies the archive.
        detail = service.get_game(first)
        assert {key: detail[key] for key in terminated} == terminated
        assert replayed == [waiting["game_id"], first]


class TestHistoricalReads:
    @pytest.mark.parametrize("reader", ["list_games", "events_page"])
    def test_read_settling_final_timeout_evicts_recovered_game(
        self, service, clock, monkeypatch, reader
    ):
        game_id, _ = started(service, max_consecutive_timeouts=1)
        clock.advance(120)
        assert service.settle_due() == 1  # A eliminated; B is next.
        head = service.get_summary(game_id)["last_event_id"]
        clock.advance(120)

        def fail_commit():
            raise OSError("injected rollback")

        with monkeypatch.context() as patch:
            patch.setattr(service._storage, "_before_commit", fail_commit)
            with pytest.raises(OSError, match="injected rollback"):
                service.settle_due()
        assert game_id not in service._games
        assert service._storage.game_row(game_id)["last_event_id"] == head

        version = service.notifier.version()
        if reader == "list_games":
            summary = service.list_games()["games"][0]
            assert summary["status"] == "finished"
            assert summary["last_event_id"] == head + 3
        else:
            page = service.events_page(game_id, after=head)
            assert [event["type"] for event in page["events"]] == [
                "turn_timeout",
                "player_eliminated",
                "game_finished",
            ]
            assert page["last_event_id"] == head + 3
        assert service.notifier.version() == version + 1
        assert service._storage.game_row(game_id)["phase"] == "finished"
        assert game_id not in service._games

    def test_cold_summaries_and_pages_match_public_history(
        self, service, clock, monkeypatch
    ):
        created = service.create_game(
            config=small_config(max_moves=1), name="private", labels={"A": "private A"}
        )
        finished = created["game"]["game_id"]
        for invitation in created["invitations"]:
            service.join(invitation["token"])
        mover = created["invitations"][0]["token"]
        service.send_chat(finished, mover, "<literal>")
        service.move(finished, mover, 1, 0, 0)
        clock.advance(0.000001)
        terminated, seats = make(service)
        service.join(seats["B"])
        service.terminate(terminated)
        ids = [terminated, finished]
        summaries = [service.get_summary(game_id) for game_id in ids]
        assert [row["status"] for row in summaries] == ["terminated", "finished"]
        histories = {game_id: service._games[game_id].events for game_id in ids}
        service.shutdown()

        def unexpected(*args, **kwargs):
            pytest.fail("historical reads must not recover a game or wait")

        monkeypatch.setattr(PolytoeService, "_load_locked", unexpected)
        monkeypatch.setattr(Storage, "event_payloads", unexpected)
        monkeypatch.setattr(Storage, "mark_rows", unexpected)
        monkeypatch.setattr(Storage, "seat_rows", unexpected)
        reopened = PolytoeService.open(service.data_dir, clock=clock)
        try:
            monkeypatch.setattr(reopened.notifier, "wait_for_change", unexpected)
            assert reopened.list_games() == {"games": summaries, "next_offset": None}
            assert reopened.list_games(limit=1) == {
                "games": summaries[:1],
                "next_offset": 1,
            }
            assert reopened.list_games(offset=1) == {
                "games": summaries[1:],
                "next_offset": None,
            }
            for game_id, events in histories.items():
                head = len(events)
                first = reopened.events_page(game_id, limit=1)
                assert first == {
                    "events": events[:1],
                    "last_event_id": 1,
                    "has_more": True,
                }
                first["events"][0]["config"].clear()
                for after in range(0, head, 2):
                    page = reopened.events_page(game_id, after=after, limit=2)
                    assert page == {
                        "events": events[after : after + 2],
                        "last_event_id": min(after + 2, head),
                        "has_more": after + 2 < head,
                    }
                assert reopened.events_page(game_id, after=head, timeout=60) == {
                    "events": [],
                    "last_event_id": head,
                    "has_more": False,
                }
                for beyond in (head + 1, 1 << 100):
                    with pytest.raises(EngineError) as error:
                        reopened.events_page(game_id, after=beyond)
                    assert error.value.code == "invalid_cursor"
                    assert error.value.details == {"head": head}
            assert not reopened._games
        finally:
            reopened.shutdown()

    def test_page_uses_bounded_index_range_in_head_snapshot(self, service):
        game_id, _ = started(service, max_moves=3)
        service.terminate(game_id)
        service._games.clear()
        conn = service._storage._conn
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            page = service.events_page(game_id, after=2, limit=1)
        finally:
            conn.set_trace_callback(None)
        assert page["last_event_id"] == 3
        begin, head, page_sql, commit = statements
        assert begin == "BEGIN" and commit == "COMMIT"
        assert "last_event_id" in head
        assert page_sql.endswith("LIMIT 1")
        plan = conn.execute("EXPLAIN QUERY PLAN " + page_sql)
        details = [row["detail"] for row in plan]
        assert any(
            "SEARCH events" in step and "game_id=? AND id>?" in step for step in details
        )
        assert not any("TEMP B-TREE" in step for step in details)


class TestRollbackSafety:
    def test_injected_commit_failure_recovers_from_committed_facts(
        self, tmp_path, clock
    ):
        flags = {"fail": False}  # fail only during the injected move

        def before_commit():
            if flags["fail"]:
                raise OSError("injected crash before commit")

        service = PolytoeService.open(
            tmp_path / "d", clock=clock, before_commit=before_commit
        )
        try:
            game_id, tokens = started(service)
            board = service.get_board(game_id)["board"]
            head = service.get_summary(game_id)["last_event_id"]
            flags["fail"] = True
            with pytest.raises(OSError):
                service.move(game_id, tokens["A"], 1, 0, 0)
            flags["fail"] = False
            # No partial rows anywhere: the move never happened.
            assert service.get_summary(game_id)["last_event_id"] == head
            assert service.get_board(game_id)["board"] == board
            assert service.events_page(game_id)["last_event_id"] == head
            # Retry after the fault clears: ids continue from the committed log.
            flags["fail"] = False
            service.move(game_id, tokens["A"], 1, 0, 0)
            events = service.events_page(game_id)["events"]
            assert events[head]["type"] == "move"
            assert events[head]["id"] == head + 1
            assert service.get_board(game_id)["board"][0][0] == "A"
        finally:
            service.shutdown()

    def test_rejected_move_still_settles_due_timeout(self, service):
        game_id, tokens = started(service)
        service.clock.advance(120)  # exactly at the deadline: timeout wins
        with pytest.raises(EngineError) as info:
            service.move(game_id, tokens["A"], 1, 0, 0)
        assert info.value.code == "stale_turn"
        # The timeout effects were committed even though the move failed.
        events = service.events_page(game_id)["events"]
        kinds = [event["type"] for event in events]
        assert kinds[-2:] == ["turn_timeout", "turn_started"]
        summary = service.get_summary(game_id)
        assert summary["turn"] == 2
        assert summary["current_player"] == "B"
        assert service.get_me(game_id, tokens["A"])["consecutive_timeouts"] == 1
        assert service.get_board(game_id)["board"] == ["." * 5] * 5

    def test_crash_mid_transaction_leaves_no_partial_event(self, tmp_path):
        service = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        game_id, _ = started(service)
        service.pause(game_id)  # restarts keep paused games untouched
        head = service.get_summary(game_id)["last_event_id"]
        service.shutdown()
        # Simulate a writer dying inside its transaction: the uncommitted
        # frames are rolled back on recovery.
        conn = sqlite3.connect(str(tmp_path / "d" / "polytoe.db"), isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO events (game_id, id, at, kind, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                game_id,
                head + 1,
                "2026-01-01T13:00:00Z",
                "move",
                f'{{"id": {head + 1}}}',
            ),
        )
        conn.rollback()
        conn.close()
        reopened = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        try:
            assert reopened.get_summary(game_id)["last_event_id"] == head
            assert reopened.events_page(game_id)["last_event_id"] == head
        finally:
            reopened.shutdown()


class TestIsolation:
    def test_separate_data_dirs_never_share_games(self, tmp_path, clock):
        one = PolytoeService.open(tmp_path / "one", clock=clock)
        two = PolytoeService.open(tmp_path / "two", clock=clock)
        try:
            game_one, tokens_one = started(one)
            game_two, _tokens_two = started(two)
            one.move(game_one, tokens_one["A"], 1, 0, 0)
            assert two.get_summary(game_two)["move_count"] == 0
            assert two.get_board(game_two)["board"] == ["." * 5] * 5
            # The other instance never saw this credential's verifier.
            with pytest.raises(EngineError) as info:
                two.move(game_two, tokens_one["A"], 1, 0, 0)
            assert info.value.code == "invalid_credential"
            events = two.events_page(game_two)["events"]
            assert all(event.get("game_id", game_two) != game_one for event in events)
        finally:
            one.shutdown()
            two.shutdown()

    def test_wal_mode_and_credentials_never_in_the_database(self, tmp_path, clock):
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            _, tokens = started(service)
            conn = sqlite3.connect(str(tmp_path / "d" / "polytoe.db"))
            try:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                blob = "\n".join(
                    str(row) for row in conn.execute("SELECT payload_json FROM events")
                )
                blob += "\n" + "\n".join(
                    str(row) for row in conn.execute("SELECT * FROM seats")
                )
            finally:
                conn.close()
            assert mode.lower() == "wal"
            for token in tokens.values():
                assert token not in blob
        finally:
            service.shutdown()

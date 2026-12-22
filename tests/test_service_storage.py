"""Durable storage: replay parity, rollback/crash safety, isolation."""

from __future__ import annotations

import sqlite3

import pytest
from conftest import T0, small_config, started

from polytoe.clock import FakeClock
from polytoe.errors import EngineError
from polytoe.service import PolytoeService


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


class TestReplayParity:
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
            with pytest.raises(RuntimeError) as info:
                reopened.get_game(game_id)
            assert "move_count mismatch" in str(info.value)
        finally:
            reopened.shutdown()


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

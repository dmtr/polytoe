"""Race paths: concurrent actions, timer races, scheduler and long polls."""

from __future__ import annotations

import threading
import time

import pytest
from conftest import small_config, started, wait_until

from polytoe.errors import EngineError


def make(service, **overrides):
    out = service.create_game(config=small_config(**overrides))
    return (
        out["game"]["game_id"],
        {inv["letter"]: inv["token"] for inv in out["invitations"]},
    )


class TestConcurrentActions:
    def test_duplicate_moves_commit_exactly_one_mark(self, service):
        game_id, tokens = started(service)
        barrier = threading.Barrier(4)
        outcomes: list[str] = []
        lock = threading.Lock()

        def attempt(index):
            barrier.wait()
            try:
                service.move(game_id, tokens["A"], 1, 0, 0)
                with lock:
                    outcomes.append("ok")
            except EngineError as error:
                with lock:
                    outcomes.append(error.code)

        threads = [
            threading.Thread(target=attempt, args=(index,)) for index in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert outcomes.count("ok") == 1
        board = service.get_board(game_id)
        assert board["board"][0][0] == "A"
        assert board["move_count"] == 1
        # Exactly one move event exists; the losers were rejected cleanly.
        moves = [
            e for e in service.events_page(game_id)["events"] if e["type"] == "move"
        ]
        assert len(moves) == 1

    def test_concurrent_last_join_starts_exactly_once(self, service):
        game_id, tokens = make(service)
        barrier = threading.Barrier(3)

        def join_all(letter):
            barrier.wait()
            service.join(tokens[letter])

        threads = [
            threading.Thread(target=join_all, args=(letter,))
            for letter in ("A", "B", "C")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        summary = service.get_summary(game_id)
        assert summary["status"] == "active"
        assert summary["players_joined"] == 3
        assert summary["turn"] == 1
        assert summary["current_player"] == "A"
        kinds = [e["type"] for e in service.events_page(game_id)["events"]]
        assert kinds.count("game_started") == 1
        assert kinds.count("turn_started") == 1

    def test_concurrent_create_game_yields_one_unfinished(self, service):
        barrier = threading.Barrier(2)
        results: list[dict] = []
        lock = threading.Lock()

        def create():
            barrier.wait()
            try:
                out = service.create_game(config=small_config(max_players=3))
                with lock:
                    results.append(out)
            except EngineError as error:
                with lock:
                    results.append(error)  # type: ignore[arg-type]

        threads = [threading.Thread(target=create) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        summaries = [r for r in results if isinstance(r, dict)]
        errors = [r for r in results if isinstance(r, EngineError)]
        assert len(summaries) == 1
        assert len(errors) == 1
        assert errors[0].code == "game_busy"
        listing = service.list_games()
        assert [g["status"] for g in listing["games"]].count("waiting") == 1

    def test_simultaneous_final_actions(self, service):
        game_id, tokens = started(service)
        # A is one mark from a win; any concurrent writer races the finish.
        service.move(game_id, tokens["A"], 1, 0, 0)
        service.move(game_id, tokens["B"], 2, 0, 1)
        service.move(game_id, tokens["C"], 3, 0, 2)
        service.move(game_id, tokens["A"], 4, 1, 0)
        service.move(game_id, tokens["B"], 5, 1, 1)
        service.move(game_id, tokens["C"], 6, 1, 2)
        barrier = threading.Barrier(2)

        def winning_move():
            barrier.wait()
            try:
                service.move(game_id, tokens["A"], 7, 2, 0)
            except EngineError:
                pass

        def chat():
            barrier.wait()
            try:
                service.send_chat(game_id, tokens["C"], "good luck")
            except EngineError:
                pass

        threads = [
            threading.Thread(target=winning_move),
            threading.Thread(target=chat),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # Exactly one finish, one winning mark, no torn projection.
        events = service.events_page(game_id)["events"]
        finished = [e for e in events if e["type"] == "game_finished"]
        assert len(finished) == 1
        assert finished[0]["reason"] == "line"
        assert finished[0]["winner"] == "A"
        board = service.get_board(game_id)
        assert board["status"] == "finished"
        assert board["board"][0].count("A") == 3
        assert board["move_count"] == 7
        with pytest.raises(EngineError) as info:
            service.move(game_id, tokens["A"], 7, 3, 3)
        assert info.value.code == "game_over"


class TestTimerRaces:
    def test_timer_wins_at_exact_deadline(self, service):
        game_id, tokens = started(service)
        service.clock.advance(120)
        with pytest.raises(EngineError) as info:
            service.move(game_id, tokens["A"], 1, 0, 0)
        assert info.value.code == "stale_turn"
        assert service.get_board(game_id)["move_count"] == 0
        me = service.get_me(game_id, tokens["A"])
        assert me["consecutive_timeouts"] == 1
        # The following seat's fresh deadline keeps running normally.
        assert service.get_summary(game_id)["current_player"] == "B"

    def test_move_before_deadline_beats_timer(self, service):
        game_id, tokens = started(service)
        service.clock.advance(119)
        service.move(game_id, tokens["A"], 1, 0, 0)
        summary = service.get_summary(game_id)
        assert summary["current_player"] == "B"
        assert service.get_board(game_id)["board"][0][0] == "A"
        kinds = [e["type"] for e in service.events_page(game_id)["events"]]
        assert "turn_timeout" not in kinds

    def test_scheduler_settles_due_deadline(self, service):
        game_id, tokens = started(service)
        service.start()
        service.clock.advance(120)  # fake time: the scheduler wakes via publish
        assert wait_until(lambda: service.get_summary(game_id)["turn"] == 2)
        summary = service.get_summary(game_id)
        assert summary["current_player"] == "B"
        assert service.get_me(game_id, tokens["A"])["consecutive_timeouts"] == 1
        # Fresh deadline: no cascaded misses for scheduler downtime.
        service.clock.advance(121)
        assert wait_until(lambda: service.get_summary(game_id)["turn"] == 3)
        assert service.get_summary(game_id)["current_player"] == "C"
        me_b = service.get_me(game_id, tokens["B"])
        assert me_b["consecutive_timeouts"] == 1

    def test_scheduler_ignores_stale_wake_after_pause(self, service):
        game_id, tokens = started(service)
        service.start()
        service.pause(game_id)
        service.clock.advance(60_000)
        time.sleep(0.1)  # a scheduler wake fires on the clock publish
        summary = service.get_summary(game_id)
        assert summary["status"] == "paused"
        assert service.get_me(game_id, tokens["A"])["consecutive_timeouts"] == 0
        kinds = [e["type"] for e in service.events_page(game_id)["events"]]
        assert "turn_timeout" not in kinds
        # Resume grants a full fresh deadline; the stale wake stays harmless.
        service.resume(game_id)
        service.clock.advance(121)
        assert wait_until(lambda: service.get_summary(game_id)["turn"] == 2)
        me_a = service.get_me(game_id, tokens["A"])
        assert me_a["consecutive_timeouts"] == 1


class TestLongPoll:
    def test_waiter_wakes_on_commit_without_lost_wakeups(self, service):
        game_id, tokens = started(service)
        head = service.get_summary(game_id)["last_event_id"]
        page_holder: dict = {}

        def long_poll():
            page_holder["page"] = service.events_page(game_id, after=head, timeout=60)

        waiter = threading.Thread(target=long_poll)
        waiter.start()
        time.sleep(0.05)  # the waiter registers and blocks on the notifier
        began = time.monotonic()
        service.send_chat(game_id, tokens["B"], "wake up")  # commits + publish
        waiter.join(10)
        elapsed = time.monotonic() - began
        assert "page" in page_holder
        assert elapsed < 5, "the waiter must wake on the commit, not the timeout"
        events = page_holder["page"]["events"]
        assert events
        assert events[-1]["type"] == "chat"
        assert events[-1]["message"] == "wake up"

    def test_empty_poll_returns_immediately_when_caught_up(self, service):
        game_id, _ = started(service)
        head = service.get_summary(game_id)["last_event_id"]
        began = time.monotonic()
        page = service.events_page(game_id, after=head, timeout=0)
        assert time.monotonic() - began < 5
        assert page["events"] == []
        assert page["last_event_id"] == head
        assert page["has_more"] is False

    def test_terminal_page_returns_without_waiting(self, service):
        game_id, tokens = started(service)
        service.move(game_id, tokens["A"], 1, 0, 0)
        service.move(game_id, tokens["B"], 2, 0, 1)
        service.move(game_id, tokens["C"], 3, 0, 2)
        service.move(game_id, tokens["A"], 4, 1, 0)
        service.move(game_id, tokens["B"], 5, 1, 1)
        service.move(game_id, tokens["C"], 6, 1, 2)
        service.move(game_id, tokens["A"], 7, 2, 0)  # finished
        head = service.get_summary(game_id)["last_event_id"]
        began = time.monotonic()
        page = service.events_page(game_id, after=head, timeout=60)
        assert time.monotonic() - began < 5
        assert page["events"] == []

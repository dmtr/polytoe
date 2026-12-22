"""Restart behavior and the one-process-per-data-directory lock."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest
from conftest import T0, small_config, started

from polytoe.clock import FakeClock
from polytoe.errors import EngineError
from polytoe.service import PolytoeService

HOLD_SCRIPT = """\
from pathlib import Path
import datetime
import sys
import time

from polytoe.clock import FakeClock
from polytoe.service import PolytoeService

service = PolytoeService.open(
    sys.argv[1],
    clock=FakeClock(
        datetime.datetime.fromisoformat("2026-01-01T12:00:00+00:00")
    ),
)
Path(sys.argv[2]).write_text("held")
time.sleep(60)
"""


def make(service, **overrides):
    out = service.create_game(config=small_config(**overrides))
    return (
        out["game"]["game_id"],
        {inv["letter"]: inv["token"] for inv in out["invitations"]},
    )


class TestRestart:
    def test_restart_pauses_active_play_before_serving(self, tmp_path, clock):
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            game_id, tokens = started(service)
            service.get_summary(game_id)["turn_deadline"]
        finally:
            service.shutdown()
        # Restart later in fake time, well past the old deadline.
        clock.advance(10_000)
        reopened = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            # Paused before any timer ran: no miss was charged.
            summary = reopened.get_summary(game_id)
            assert summary["status"] == "paused"
            assert summary["turn"] == 1
            assert summary["current_player"] == "A"
            assert summary["turn_deadline"] is None
            me = reopened.get_me(game_id, tokens["A"])
            assert me["consecutive_timeouts"] == 0
            events = reopened.events_page(game_id)["events"]
            paused = [e for e in events if e["type"] == "game_paused"]
            assert [e["reason"] for e in paused] == ["restart"]
            kinds = [e["type"] for e in events]
            assert "turn_timeout" not in kinds
        finally:
            reopened.shutdown()

    def test_waiting_games_survive_restart(self, tmp_path, clock):
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            game_id, tokens = make(service)
            service.join(tokens["A"])
        finally:
            service.shutdown()
        clock.advance(5_000)
        reopened = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            summary = reopened.get_summary(game_id)
            assert summary["status"] == "waiting"
            assert summary["turn"] == 0
            assert summary["current_player"] is None
            kinds = [e["type"] for e in reopened.events_page(game_id)["events"]]
            assert kinds == ["game_created", "player_joined"]
            # Last pending join still starts the game.
            joined = reopened.join(tokens["B"])
            joined = reopened.join(tokens["C"])
            assert joined["status"] == "active"
            assert joined["turn"] == 1
        finally:
            reopened.shutdown()

    def test_terminal_games_survive_restart_untouched(self, tmp_path, clock):
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            game_id, _ = started(service)
            service.terminate(game_id)
            events = service.events_page(game_id)["events"]
        finally:
            service.shutdown()
        clock.advance(5_000)
        reopened = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            assert reopened.events_page(game_id)["events"] == events
            assert reopened.get_summary(game_id)["status"] == "terminated"
        finally:
            reopened.shutdown()


class TestProcessLock:
    def test_second_open_in_process_rejected(self, tmp_path, clock):
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        with pytest.raises(EngineError) as info:
            PolytoeService.open(tmp_path / "d", clock=clock)
        assert info.value.code == "instance_busy"
        service.shutdown()
        # Orderly shutdown releases the lock: a fresh open succeeds.
        fresh = PolytoeService.open(tmp_path / "d", clock=clock)
        fresh.shutdown()

    def test_second_process_rejected_until_release(self, tmp_path):
        data_dir = tmp_path / "d"
        marker = tmp_path / "held"
        script = tmp_path / "hold.py"
        script.write_text(HOLD_SCRIPT)
        child = subprocess.Popen(
            [sys.executable, str(script), str(data_dir), str(marker)]
        )
        try:
            deadline = time.monotonic() + 30
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert marker.exists(), "child never acquired the lock"
            clock = FakeClock(T0)
            with pytest.raises(EngineError) as info:
                PolytoeService.open(data_dir, clock=clock)
            assert info.value.code == "instance_busy"
        finally:
            child.kill()
            child.wait()
        fresh = PolytoeService.open(data_dir, clock=FakeClock(T0))
        fresh.shutdown()


class TestAdminTokenFile:
    def test_owner_only_mode_and_content(self, tmp_path, clock):
        service = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            path = tmp_path / "d" / "admin_token"
            assert path.exists()
            assert path.stat().st_mode & 0o777 == 0o600
            text = path.read_text(encoding="utf-8").strip()
            assert text == service.admin_token
            assert text.startswith("pt_")
            assert service.verify_admin(text)
            assert not service.verify_admin("pt_wrong")
        finally:
            service.shutdown()

    def test_token_survives_restart(self, tmp_path):
        first = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        token = first.admin_token
        first.shutdown()
        second = PolytoeService.open(tmp_path / "d", clock=FakeClock(T0))
        try:
            assert second.admin_token == token
        finally:
            second.shutdown()

"""Service behavior: creation, join, moves, chat, reads, paging, privacy."""

from __future__ import annotations

import json
import sqlite3

import pytest
from conftest import small_config, started

from polytoe.errors import EngineError
from polytoe.service import PolytoeService


def make(service, **overrides):
    out = service.create_game(config=small_config(**overrides))
    return (
        out["game"]["game_id"],
        {inv["letter"]: inv["token"] for inv in out["invitations"]},
    )


class TestCreateGame:
    def test_defaults_and_one_time_invitations(self, service):
        out = service.create_game()
        summary = out["game"]
        assert summary["status"] == "waiting"
        assert summary["turn"] == 0
        assert summary["current_player"] is None
        assert summary["turn_deadline"] is None
        assert summary["max_players"] == 5
        assert summary["move_count"] == 0
        assert summary["last_event_id"] == 1
        letters = [inv["letter"] for inv in out["invitations"]]
        assert letters == ["A", "B", "C", "D", "E"]
        tokens = [inv["token"] for inv in out["invitations"]]
        assert len(set(tokens)) == 5
        assert all(token.startswith("pt_") for token in tokens)

    def test_omitted_config_keys_take_defaults(self, service):
        out = service.create_game(config={"max_players": 3})
        assert out["game"]["max_players"] == 3
        assert out["game"]["max_moves"] == 1000
        assert [inv["letter"] for inv in out["invitations"]] == ["A", "B", "C"]

    def test_invalid_config_rejected(self, service):
        with pytest.raises(EngineError) as info:
            service.create_game(config={"max_players": 2})
        assert info.value.code == "invalid_config"
        assert info.value.details["field"] == "max_players"
        assert service.create_game()  # nothing was left behind

    def test_unknown_config_field_rejected(self, service):
        with pytest.raises(EngineError) as info:
            service.create_game(config={"strategy": "hug_left"})
        assert info.value.code == "invalid_config"

    def test_unknown_config_key_error_is_utf8_safe(self, service):
        config = json.loads(r'{"\ud800": 1}')
        with pytest.raises(EngineError) as info:
            service.create_game(config=config)
        body = info.value.to_dict()
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        assert json.loads(encoded) == {
            "error": "invalid_config",
            "message": "unsupported config field",
        }
        assert service.list_games()["games"] == []
        assert service.create_game()["game"]["status"] == "waiting"

    def test_one_unfinished_game_at_a_time(self, service):
        game_id, _ = make(service)
        with pytest.raises(EngineError) as info:
            service.create_game()
        assert info.value.code == "game_busy"
        service.terminate(game_id)
        assert service.create_game()  # terminal frees the slot

    def test_name_and_label_validation(self, service):
        with pytest.raises(EngineError) as info:
            service.create_game(name="x" * 121)
        assert info.value.code == "invalid_request"
        with pytest.raises(EngineError) as info:
            service.create_game(labels={"Z": "no"})
        assert info.value.code == "invalid_request"
        out = service.create_game(name="Rotated seats", labels={"A": "Model 1"})
        assert out["game"]["status"] == "waiting"

    @pytest.mark.parametrize(
        "metadata",
        [
            {"name": "x\ud800"},
            {"labels": {"A": "x\udfff"}},
            {"labels": {"\ud800": "x"}},
        ],
    )
    def test_invalid_unicode_leaves_creation_slot_free(self, service, metadata):
        with pytest.raises(EngineError) as info:
            service.create_game(**metadata)
        assert info.value.code == "invalid_request"
        assert service.list_games()["games"] == []

        name = "🌍" * 120
        label = "🪐" * 120
        out = service.create_game(name=name, labels={"A": label})
        detail = service.admin_get_game(out["game"]["game_id"])
        assert detail["name"] == name
        assert detail["labels"]["A"] == label


class TestJoin:
    def test_last_join_starts_turn_one_for_seat_a(self, service):
        game_id, tokens = make(service)
        for letter in ("C", "B"):
            state = service.join(tokens[letter])
            assert state["letter"] == letter
            assert state["is_my_turn"] is False
        summary = service.get_game(game_id)
        assert summary["status"] == "waiting"
        service.join(tokens["A"])
        summary = service.get_game(game_id)
        assert summary["status"] == "active"
        assert summary["turn"] == 1
        assert summary["current_player"] == "A"
        assert summary["turn_deadline"] is not None

    def test_join_is_idempotent(self, service):
        game_id, tokens = make(service)
        first = service.join(tokens["A"])
        for _ in range(3):
            again = service.join(tokens["A"])
            assert again == first
        assert service.get_game(game_id)["players_joined"] == 1

    def test_terminated_lobby_allows_only_rejoins(self, service):
        game_id, seats = make(service)
        service.join(seats["A"])
        terminal = service.terminate(game_id)
        with pytest.raises(EngineError) as info:
            service.join(seats["B"])
        assert info.value.code == "invalid_state"
        assert service.join(seats["A"]) == service.get_me(game_id, seats["A"])
        assert service.get_summary(game_id) == terminal

    @pytest.mark.parametrize("terminated", [False, True])
    def test_protected_calls_require_join_before_phase_check(self, service, terminated):
        game_id, seats = make(service)
        if terminated:
            service.terminate(game_id)
        before = service.get_summary(game_id)
        for call, args in (
            (service.get_me, ()),
            (service.move, (1, 0, 0)),
            (service.send_chat, ("hello",)),
        ):
            with pytest.raises(EngineError) as info:
                call(game_id, seats["A"], *args)
            assert info.value.code == "not_joined"
        assert service.get_summary(game_id) == before

    def test_rejoin_after_terminal_returns_state(self, service):
        game_id, tokens = make(service)
        for token in tokens.values():
            service.join(token)
        service.move(game_id, tokens["A"], 1, 0, 0)
        service.move(game_id, tokens["B"], 2, 0, 1)
        service.move(game_id, tokens["C"], 3, 0, 2)
        service.move(game_id, tokens["A"], 4, 1, 0)
        service.move(game_id, tokens["B"], 5, 1, 1)
        service.move(game_id, tokens["C"], 6, 1, 2)
        service.move(game_id, tokens["A"], 7, 2, 0)  # A wins on turn 7
        state = service.join(tokens["B"])
        assert state["status"] == "finished"
        assert state["is_my_turn"] is False

    def test_rejoin_after_elimination_does_not_reset_seat(self, service):
        game_id, seats = started(service, max_consecutive_timeouts=1)
        service.clock.advance(120)
        before = service.get_me(game_id, seats["A"])
        assert before["eliminated"] is True
        assert service.join(seats["A"]) == before

    def test_malformed_and_empty_credentials(self, service):
        issued = service.create_game()["invitations"][0]["token"]
        for invalid in (issued[:-1], issued + "\n", issued + "\ud800", ""):
            with pytest.raises(EngineError) as info:
                service.join(invalid)
            assert info.value.code == "invalid_credential"
            assert not service.verify_admin(invalid)


class TestMoves:
    def test_move_response_and_board(self, service):
        game_id, tokens = started(service)
        head = service.get_game(game_id)["last_event_id"]
        out = service.move(game_id, tokens["A"], 1, 2, 3)
        assert out["move"]["type"] == "move"
        assert out["move"]["player"] == "A"
        assert out["move"]["x"] == 2
        assert out["move"]["y"] == 3
        assert out["move"]["turn"] == 1
        assert out["last_event_id"] == head + 2  # move + turn_started for B
        board = service.get_board(game_id)
        assert board["board"][3][2] == "A"
        assert board["turn"] == 2
        assert board["current_player"] == "B"

    def test_rejected_moves_do_not_mark(self, service):
        game_id, tokens = started(service)
        service.move(game_id, tokens["A"], 1, 0, 0)
        cases = (
            ("B", 2, 5, 0, "out_of_bounds"),
            ("B", 2, -1, 0, "out_of_bounds"),
            ("B", 2, 0, 0, "occupied"),
            ("A", 1, 4, 4, "stale_turn"),
            ("A", 2, 4, 4, "not_your_turn"),
            ("C", True, 4, 4, "invalid_request"),
        )
        for letter, turn, x, y, code in cases:
            with pytest.raises(EngineError) as info:
                service.move(game_id, tokens[letter], turn, x, y)
            assert info.value.code == code, (letter, turn, x, y)
        board = service.get_board(game_id)
        assert board["move_count"] == 1
        assert board["turn"] == 2
        assert board["board"][0][0] == "A"

    def test_stale_turn_details(self, service):
        game_id, tokens = started(service)
        with pytest.raises(EngineError) as info:
            service.move(game_id, tokens["A"], 99, 0, 0)
        assert info.value.details["expected_turn"] == 99
        assert info.value.details["current_turn"] == 1
        assert info.value.details["current_player"] == "A"

    def test_move_on_waiting_game_rejected(self, service):
        game_id, tokens = make(service)
        service.join(tokens["A"])
        with pytest.raises(EngineError) as info:
            service.move(game_id, tokens["A"], 1, 0, 0)
        assert info.value.code == "invalid_state"

    def test_wrong_game_credential_rejected(self, service):
        first_id, first_tokens = make(service)
        service.terminate(first_id)
        second_id, second_tokens = make(service)
        with pytest.raises(EngineError) as info:
            service.move(second_id, first_tokens["A"], 1, 0, 0)
        assert info.value.code == "wrong_game"
        service.join(second_tokens["A"])
        me = service.get_me(second_id, second_tokens["A"])
        assert me["letter"] == "A"
        with pytest.raises(EngineError) as info:
            service.get_me(first_id, second_tokens["A"])
        assert info.value.code == "wrong_game"

    def test_unknown_game_not_found(self, service):
        game_id, _ = make(service)
        with pytest.raises(EngineError) as info:
            service.get_game("550e8400-e29b-41d4-a716-446655440000")
        assert info.value.code == "game_not_found"
        with pytest.raises(EngineError) as info:
            service.get_game("not-a-uuid")
        assert info.value.code == "invalid_request"
        assert service.get_summary(game_id)["game_id"] == game_id


class TestChat:
    def test_budget_and_refill_only_incoming_seat(self, service):
        game_id, tokens = started(service)
        remaining = service.send_chat(game_id, tokens["A"], "hi")[
            "chat_messages_remaining"
        ]
        assert remaining == 2
        for index in range(2):
            out = service.send_chat(game_id, tokens["A"], f"m{index}")
            assert out["chat"]["message"] == f"m{index}"
        with pytest.raises(EngineError) as info:
            service.send_chat(game_id, tokens["A"], "one too many")
        assert info.value.code == "chat_budget_exhausted"
        # Turn passes to B: only B's allowance is refilled.
        service.move(game_id, tokens["A"], 1, 0, 0)
        assert service.get_me(game_id, tokens["A"])["chat_messages_remaining"] == 0
        assert service.get_me(game_id, tokens["B"])["chat_messages_remaining"] == 3

    def test_rejections_do_not_consume(self, service):
        game_id, tokens = started(service)
        with pytest.raises(EngineError) as info:
            service.send_chat(game_id, tokens["A"], "   ")
        assert info.value.code == "invalid_request"
        with pytest.raises(EngineError) as info:
            service.send_chat(game_id, tokens["A"], "x" * 501)
        assert info.value.code == "invalid_request"
        out = service.send_chat(game_id, tokens["A"], "still here")
        assert out["chat_messages_remaining"] == 2

    @pytest.mark.parametrize("message", ["x\ud800", "\udfffy"])
    def test_invalid_unicode_does_not_append_or_charge_chat(self, service, message):
        game_id, seats = started(service, chat_max_length=4, chat_messages_per_round=1)
        before = service.get_me(game_id, seats["A"])
        head = before["last_event_id"]
        with pytest.raises(EngineError) as info:
            service.send_chat(game_id, seats["A"], message)
        assert info.value.code == "invalid_request"
        assert service.get_me(game_id, seats["A"]) == before
        assert service.events_page(game_id, after=head)["events"] == []

        valid = " 🌍e\u0301"
        out = service.send_chat(game_id, seats["A"], valid)
        assert out["chat_messages_remaining"] == 0
        assert out["chat"]["message"] == valid
        service.terminate(game_id)
        page = service.events_page(game_id, after=head, limit=1)
        assert page["events"] == [out["chat"]]

    def test_chat_only_in_active_play(self, service):
        game_id, tokens = make(service)
        service.join(tokens["A"])
        with pytest.raises(EngineError) as info:
            service.send_chat(game_id, tokens["A"], "hello?")
        assert info.value.code == "invalid_state"
        for token in tokens.values():
            service.join(token)
        service.pause(game_id)
        with pytest.raises(EngineError) as info:
            service.send_chat(game_id, tokens["A"], "paused")
        assert info.value.code == "paused"


class TestAdmin:
    def test_pause_resume_terminate(self, service):
        game_id, tokens = started(service)
        paused = service.pause(game_id)
        assert paused["status"] == "paused"
        assert paused["turn_deadline"] is None
        assert paused["turn"] == 1
        assert paused["current_player"] == "A"
        with pytest.raises(EngineError) as info:
            service.move(game_id, tokens["A"], 1, 0, 0)
        assert info.value.code == "paused"
        service.clock.advance(1000)  # no misses accrue while paused
        assert service.settle_due() == 0
        resumed = service.resume(game_id)
        assert resumed["status"] == "active"
        assert resumed["turn_deadline"] is not None
        service.move(game_id, tokens["A"], 1, 0, 0)  # pre-pause turn eligible
        assert service.get_board(game_id)["turn"] == 2
        terminated = service.terminate(game_id)
        assert terminated["status"] == "terminated"
        with pytest.raises(EngineError) as info:
            service.terminate(game_id)
        assert info.value.code == "game_over"

    def test_admin_token_stable_across_restart(self, tmp_path, clock):

        service = PolytoeService.open(tmp_path / "d", clock=clock)
        token = service.admin_token
        service.shutdown()
        reopened = PolytoeService.open(tmp_path / "d", clock=clock)
        try:
            assert reopened.admin_token == token
            assert reopened.verify_admin(token)
            with pytest.raises(EngineError) as info:
                reopened.join(token)
            assert info.value.code == "invalid_credential"
            assert not reopened.verify_admin(token[:-1])
            assert not reopened.verify_admin(None)
        finally:
            reopened.shutdown()


class TestListing:
    def test_newest_first_and_next_offset(self, service):
        first_id, _ = make(service)
        service.terminate(first_id)
        second_id, _ = make(service)
        listing = service.list_games()
        assert [item["game_id"] for item in listing["games"]] == [
            second_id,
            first_id,
        ]
        assert listing["next_offset"] is None
        first_page = service.list_games(offset=0, limit=1)
        assert [item["game_id"] for item in first_page["games"]] == [second_id]
        assert first_page["next_offset"] == 1
        page = service.list_games(offset=first_page["next_offset"], limit=1)
        assert [item["game_id"] for item in page["games"]] == [first_id]
        assert page["next_offset"] is None

    def test_listing_summary_matches_view(self, service):
        game_id, _ = started(service)
        listing = service.list_games()
        assert listing["games"][0] == service.get_summary(game_id)

    def test_next_offset_beyond_a_million_is_usable(self, service, monkeypatch):
        first = service.create_game()["game"]["game_id"]
        terminated = service.terminate(first)
        waiting = service.create_game()["game"]
        # Model a million newer games without creating a million fixtures.
        list_rows = service._storage.list_rows
        monkeypatch.setattr(
            service._storage,
            "list_rows",
            lambda offset, limit: list_rows(offset - 1_000_000, limit),
        )
        page = service.list_games(offset=1_000_000, limit=1)
        assert page == {"games": [waiting], "next_offset": 1_000_001}
        assert service.list_games(offset=page["next_offset"], limit=1) == {
            "games": [terminated],
            "next_offset": None,
        }

    @pytest.mark.parametrize("offset", [(1 << 63) - 1, 1 << 63, 1 << 100])
    def test_listing_offset_past_history(self, service, offset):
        service.create_game()
        assert service.list_games(offset=offset) == {"games": [], "next_offset": None}

    def test_listing_bounds(self, service):
        with pytest.raises(EngineError) as info:
            service.list_games(offset=-1)
        assert info.value.code == "invalid_request"
        with pytest.raises(EngineError) as info:
            service.list_games(limit=0)
        assert info.value.code == "invalid_request"
        with pytest.raises(EngineError) as info:
            service.list_games(limit=501)
        assert info.value.code == "invalid_request"


class TestEventsPage:
    def test_full_history_from_zero(self, service):
        game_id, tokens = started(service)
        service.send_chat(game_id, tokens["A"], "hello")
        page = service.events_page(game_id)
        kinds = [event["type"] for event in page["events"]]
        assert kinds == [
            "game_created",
            "player_joined",
            "player_joined",
            "player_joined",
            "game_started",
            "turn_started",
            "chat",
        ]
        assert page["has_more"] is False
        assert page["last_event_id"] == 7

    def test_cursor_paging(self, service):
        game_id, tokens = started(service)
        service.send_chat(game_id, tokens["A"], "one")
        first = service.events_page(game_id, after=0, limit=3)
        assert [event["id"] for event in first["events"]] == [1, 2, 3]
        assert first["has_more"] is True
        assert first["last_event_id"] == 3
        rest = service.events_page(game_id, after=first["last_event_id"])
        assert [event["id"] for event in rest["events"]] == [4, 5, 6, 7]
        assert rest["has_more"] is False

    def test_empty_page_keeps_cursor(self, service):
        game_id, _ = started(service)
        head = service.get_summary(game_id)["last_event_id"]
        page = service.events_page(game_id, after=head, timeout=0)
        assert page["events"] == []
        assert page["last_event_id"] == head
        assert page["has_more"] is False

    def test_beyond_head_rejected(self, service):
        game_id, _ = started(service)
        head = service.get_summary(game_id)["last_event_id"]
        with pytest.raises(EngineError) as info:
            service.events_page(game_id, after=head + 1)
        assert info.value.code == "invalid_cursor"

    def test_bounds(self, service):
        game_id, _ = started(service)
        for kwargs in (
            {"after": -1},
            {"timeout": 61},
            {"timeout": -1},
            {"limit": 0},
            {"limit": 501},
        ):
            with pytest.raises(EngineError) as info:
                service.events_page(game_id, **kwargs)
            assert info.value.code == "invalid_request", kwargs


class TestPrivacy:
    def test_public_bundle_has_no_secrets_or_private_names(self, service):
        game_id, tokens = started(service)
        service.send_chat(game_id, tokens["B"], "hello")
        views = (
            service.get_game(game_id),
            service.get_board(game_id),
            service.list_games()["games"],
            [service.get_me(game_id, t) for t in tokens.values()],
            service.events_page(game_id)["events"],
        )

        conn = sqlite3.connect(str(service.data_dir / "polytoe.db"))
        try:
            blob = (
                repr(views)
                + "\n"
                + "\n".join(
                    str(row)
                    for row in conn.execute(
                        "SELECT payload_json FROM events ORDER BY game_id, id"
                    )
                )
            )
        finally:
            conn.close()
        for token in tokens.values():
            assert token not in blob
        assert service.admin_token not in blob

    def test_admin_detail_carries_name_and_labels(self, service):
        out = service.create_game(
            config=small_config(max_players=3),
            name="Rotated seats 1",
            labels={"A": "Model 1", "C": "Model 3"},
        )
        game_id = out["game"]["game_id"]
        detail = service.admin_get_game(game_id)
        assert detail["name"] == "Rotated seats 1"
        assert detail["labels"] == {"A": "Model 1", "B": "", "C": "Model 3"}
        assert "name" not in service.get_game(game_id)
        assert "labels" not in service.get_game(game_id)

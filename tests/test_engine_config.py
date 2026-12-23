"""Config validation tests: nine settings, strictness and proposed bounds."""

from __future__ import annotations

import pytest

from polytoe.config import DEFAULTS, FIELD_NAMES, GameConfig
from polytoe.errors import EngineError


def parse(**overrides):
    return GameConfig.parse(overrides)


class TestDefaults:
    def test_documented_defaults(self):
        config = GameConfig.defaults()
        assert config.to_dict() == DEFAULTS

    def test_defaults_match_design(self):
        assert DEFAULTS == {
            "board_width": 100,
            "board_height": 100,
            "max_players": 5,
            "win_length": 5,
            "max_moves": 1000,
            "turn_timeout_seconds": 120,
            "max_consecutive_timeouts": 3,
            "chat_max_length": 500,
            "chat_messages_per_round": 3,
        }

    def test_nine_fields_only(self):
        assert len(FIELD_NAMES) == 9
        assert list(DEFAULTS) == list(FIELD_NAMES)

    def test_omitted_keys_take_defaults(self):
        config = GameConfig.parse({"max_players": 3})
        assert config.max_players == 3
        assert config.board_width == 100

    def test_round_trip(self):
        config = parse(board_width=3, board_height=5, win_length=4)
        assert GameConfig.parse(config.to_dict()).to_dict() == config.to_dict()

    def test_seat_letters(self):
        assert GameConfig.defaults().seat_letters == ("A", "B", "C", "D", "E")
        assert parse(max_players=26).seat_letters[-1] == "Z"

    def test_cell_count(self):
        assert parse(board_width=3, board_height=5).cell_count == 15


class TestStrictness:
    @pytest.mark.parametrize(
        "field,bad",
        [
            ("max_players", True),
            ("max_players", "3"),
            ("max_players", 3.0),
            ("max_players", None),
            ("board_width", True),
            ("win_length", 2.5),
        ],
    )
    def test_rejects_non_strict_integers(self, field, bad):
        with pytest.raises(EngineError) as err:
            parse(**{field: bad})
        assert err.value.code == "invalid_config"

    def test_rejects_unknown_fields(self):
        with pytest.raises(EngineError) as err:
            GameConfig.parse({"max_players": 3, "extra": 1})
        assert err.value.code == "invalid_config"
        assert "extra" not in err.value.message
        assert err.value.details == {}

    def test_rejects_non_mapping(self):
        for bad in (None, [1], "config", 5):
            with pytest.raises(EngineError) as err:
                GameConfig.parse(bad)
            assert err.value.code == "invalid_config"

    def test_accepts_empty_mapping_as_defaults(self):
        assert GameConfig.parse({}).to_dict() == DEFAULTS


class TestBounds:
    @pytest.mark.parametrize(
        "field,low,high",
        [
            ("board_width", 1, 1000),
            ("board_height", 1, 1000),
            ("max_players", 3, 26),
            ("max_moves", 1, 1_000_000),
            ("turn_timeout_seconds", 1, 86_400),
            ("max_consecutive_timeouts", 1, 100),
            ("chat_max_length", 1, 4096),
            ("chat_messages_per_round", 1, 100),
        ],
    )
    def test_inclusive_bounds(self, field, low, high):
        assert getattr(parse(**{field: low}), field) == low
        assert getattr(parse(**{field: high}), field) == high
        for bad in (low - 1, high + 1):
            with pytest.raises(EngineError) as err:
                parse(**{field: bad})
            assert err.value.code == "invalid_config"

    def test_win_length_capped_by_longest_side(self):
        assert parse(board_width=3, board_height=5, win_length=5).win_length == 5
        assert parse(board_width=5, board_height=3, win_length=5).win_length == 5
        for bad in (1, 6):
            with pytest.raises(EngineError) as err:
                parse(board_width=3, board_height=5, win_length=bad)
            assert err.value.code == "invalid_config"

    def test_win_length_two_allowed(self):
        assert parse(win_length=2).win_length == 2

    def test_max_moves_may_exceed_cell_count(self):
        config = parse(board_width=2, board_height=2, win_length=2, max_moves=1_000_000)
        assert config.max_moves > config.cell_count

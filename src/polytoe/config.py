"""Strict game configuration per DESIGN.md.

Nine public settings, all strict integers (booleans rejected), unknown fields
rejected. Bounds are the proposed v1 values from DESIGN.md:

- dimensions 1-1000, players 3-26, win length 2 through max(width, height),
  moves at most 1,000,000, timeout at most 86,400 seconds, misses and
  messages per cycle at most 100, message length at most 4096.

``GameConfig.parse`` is the single validation entry point for game creation;
it raises ``EngineError("invalid_config", ...)`` on any bad input so the API
layer can map it to HTTP 422 directly.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .errors import EngineError

FIELD_NAMES = (
    "board_width",
    "board_height",
    "max_players",
    "win_length",
    "max_moves",
    "turn_timeout_seconds",
    "max_consecutive_timeouts",
    "chat_max_length",
    "chat_messages_per_round",
)

DEFAULTS: dict[str, int] = {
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


def _field_error(field: str, value: Any, constraint: str) -> EngineError:
    return EngineError(
        "invalid_config",
        f"{field} must be {constraint} (got {value!r})",
        field=field,
    )


def _strict_int(field: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _field_error(field, value, "a strict integer")
    return value


class GameConfig:
    """Immutable validated game settings."""

    __slots__ = FIELD_NAMES

    def __init__(self, **values: int) -> None:
        for name in FIELD_NAMES:
            object.__setattr__(self, name, values[name])

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("GameConfig is immutable")

    @classmethod
    def parse(cls, data: Mapping[str, Any] | None) -> GameConfig:
        """Validate a raw config mapping (defaults for omitted keys)."""
        if not isinstance(data, Mapping):
            raise EngineError("invalid_config", "config must be an object")
        unknown = sorted(set(data) - set(FIELD_NAMES))
        if unknown:
            raise EngineError(
                "invalid_config",
                f"unsupported config field(s): {', '.join(unknown)}",
                field=unknown[0],
            )
        values = dict(DEFAULTS)
        for name in FIELD_NAMES:
            if name in data:
                values[name] = _strict_int(name, data[name])
        # Positive values and proposed v1 bounds.
        for name, low, high in (
            ("board_width", 1, 1000),
            ("board_height", 1, 1000),
            ("max_players", 3, 26),
            ("max_moves", 1, 1_000_000),
            ("turn_timeout_seconds", 1, 86_400),
            ("max_consecutive_timeouts", 1, 100),
            ("chat_max_length", 1, 4096),
            ("chat_messages_per_round", 1, 100),
        ):
            if not low <= values[name] <= high:
                raise _field_error(name, values[name], f"between {low} and {high}")
        longest_side = max(values["board_width"], values["board_height"])
        if not 2 <= values["win_length"] <= longest_side:
            raise _field_error(
                "win_length",
                values["win_length"],
                f"between 2 and max(board_width, board_height) ({longest_side})",
            )
        return cls(**values)

    @classmethod
    def defaults(cls) -> GameConfig:
        """The documented default configuration."""
        return cls.parse({})

    def to_dict(self) -> dict[str, int]:
        """Public config object: exactly the nine settings, parseable back."""
        return {name: getattr(self, name) for name in FIELD_NAMES}

    @property
    def seat_letters(self) -> tuple[str, ...]:
        """Allocated seat letters A.. in alphabetical order."""
        return tuple(chr(ord("A") + i) for i in range(self.max_players))

    @property
    def cell_count(self) -> int:
        return self.board_width * self.board_height

    def __repr__(self) -> str:
        return f"GameConfig({self.to_dict()!r})"

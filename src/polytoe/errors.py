"""Engine errors with stable codes matching the public API error names.

The HTTP layer (phase 3) maps ``EngineError.code`` to the JSON error body and
status defined in API.md; engine callers must never match on message text.
"""

from __future__ import annotations

from typing import Any


class EngineError(Exception):
    """Error with a stable machine-readable code plus safe public details."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details)

    def to_dict(self) -> dict[str, Any]:
        """Public JSON error body: {error, message} plus safe details."""
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        body.update(self.details)
        return body

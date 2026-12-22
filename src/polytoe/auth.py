"""Seat and admin credentials (DESIGN.md trust boundary).

Seat tokens are generated once per seat on game creation and shown only in
the one-time issuance response; the database retains SHA-256 verifiers, never
the tokens. The admin bearer token lives in an owner-only file inside the
data directory, created on first start. Nothing in this module logs or echoes
a credential.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

from .errors import EngineError


def new_token() -> str:
    """Fresh random bearer credential (URL-safe, 256 bits)."""
    return "pt_" + secrets.token_urlsafe(32)


def verifier_for(token: str) -> str:
    """Stored verifier for a seat credential."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def tokens_equal(a: str, b: str) -> bool:
    """Constant-time credential comparison."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def ensure_admin_token(path: Path) -> str:
    """Load the admin token; create a fresh owner-only file when absent.

    Fails closed: an existing credential file is accepted only when it is
    owner-only (mode 600) and holds exactly one nonempty token, so a
    crash-truncated file can never authorize an empty bearer. New files
    are published atomically (write a sibling temp file, fsync, rename):
    a crash at any point leaves either no file or a complete one.
    """
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if not token or len(token.split()) != 1:
            raise EngineError(
                "invalid_credential",
                "admin token file is empty or malformed",
            )
        if (path.stat().st_mode & 0o777) != 0o600:
            raise EngineError(
                "invalid_credential",
                "admin token file must be owner-only (mode 600)",
            )
        return token
    token = new_token()
    tmp = path.with_name(path.name + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return token

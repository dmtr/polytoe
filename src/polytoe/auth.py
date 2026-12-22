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
    """Load the admin token, creating a fresh owner-only file when absent."""
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    token = new_token()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    return token

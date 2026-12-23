"""Fail on common credential material in tracked files without printing it."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = {
    "private_key": r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----",
    "openai_or_openrouter_key": r"sk-(?:proj-|or-v1-)?[A-Za-z0-9_-]{24,}",
    "github_token": r"gh[pousr]_[A-Za-z0-9]{30,}",
    "google_key": r"AIza[0-9A-Za-z_-]{30,}",
    "aws_key": r"AKIA[0-9A-Z]{16}",
    "redaction_placeholder": chr(171) + "Redacted",
    "credential_url": r"https?://[^\s/]+:[^\s/]+@",
}
SENSITIVE_NAMES = {".env", "admin_token"}
SENSITIVE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}


def main() -> int:
    names = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-files", "-z"], text=True
    ).split("\0")
    findings: list[tuple[str, str]] = []
    for name in filter(None, names):
        path = ROOT / name
        if path.name in SENSITIVE_NAMES or path.suffix in SENSITIVE_SUFFIXES:
            findings.append((name, "sensitive_file"))
        if not path.is_file():
            continue
        text = path.read_text(errors="ignore")
        for rule, pattern in RULES.items():
            if re.search(pattern, text):
                findings.append((name, rule))
    for name, rule in findings:
        print(f"{name}: potential {rule}", file=sys.stderr)
    print(
        f"Scanned {sum(bool(name) for name in names)} tracked paths; findings: {len(findings)}"
    )
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())

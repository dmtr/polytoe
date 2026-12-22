"""Polytoe CLI.

Parses the documented listener options from README.md. The server itself is
not implemented yet: no sockets are opened and no process is started. Phase 3
wires the public and admin listeners behind these same options; until then
``main`` reports the missing server and exits nonzero rather than pretending.
"""

from __future__ import annotations

import argparse
import sys


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polytoe",
        description="Multiplayer n-in-a-row for autonomous HTTP players.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="public listener host (default: 127.0.0.1, loopback only)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8080,
        help="public listener port (default: 8080)",
    )
    parser.add_argument(
        "--admin-host",
        default="127.0.0.1",
        help="admin listener host (default: 127.0.0.1, loopback only)",
    )
    parser.add_argument(
        "--admin-port",
        type=int,
        default=8081,
        help="admin listener port (default: 8081)",
    )
    parser.add_argument(
        "--data-dir",
        required=True,
        help="data directory for this instance (one process per data dir)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    build_parser().parse_args(argv)
    print(
        "polytoe: the server listeners are not implemented yet "
        "(planned for the durable-service and listener phases)",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

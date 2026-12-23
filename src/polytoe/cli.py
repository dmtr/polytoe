"""CLI owner of both listeners and their shared shutdown signal."""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys

from .server import listeners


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


async def _run(args: argparse.Namespace) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, stop.set)
    try:
        async with listeners(**vars(args)) as live:
            print(
                f"polytoe: public {live.public_url} admin {live.admin_url}", flush=True
            )
            await stop.wait()
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        asyncio.run(_run(args))
    except Exception:  # noqa: BLE001 - never log raw startup or storage errors
        print(
            "polytoe: server failure; check listener addresses and data directory",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

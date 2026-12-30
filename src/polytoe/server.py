"""One restart barrier and scheduler, two separately bound Uvicorn apps."""

import asyncio
import socket
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from .clock import Clock
from .http import admin_app, public_app
from .service import PolytoeService
from .streams import EventFeed


class _Server(uvicorn.Server):
    def __init__(self, app: FastAPI) -> None:
        super().__init__(
            uvicorn.Config(
                app,
                access_log=False,
                log_config=None,
                proxy_headers=False,
                ws="none",
                lifespan="off",
                timeout_graceful_shutdown=3,
            )
        )

    def capture_signals(self):
        # The CLI owns one signal handler for both servers.
        return nullcontext()


@dataclass(frozen=True)
class Listeners:
    public_url: str
    admin_url: str
    service: PolytoeService


def _bind(stack: ExitStack, host: str, port: int) -> tuple[socket.socket, str]:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = stack.enter_context(socket.create_server((host, port), family=family))
    actual = sock.getsockname()[1]
    name = f"[{host}]" if family == socket.AF_INET6 else host.lower()
    return sock, name if actual == 80 else f"{name}:{actual}"


@asynccontextmanager
async def listeners(
    data_dir: str | Path,
    *,
    clock: Clock | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    admin_host: str = "127.0.0.1",
    admin_port: int = 0,
) -> AsyncIterator[Listeners]:
    """Serve until context exit. Defaults allocate two ephemeral loopback ports.

    Callers use asynchronous clients on this loop, or synchronous clients in
    another thread. This context owns both sockets and the single service.
    """
    with ExitStack() as stack:
        public, public_address = _bind(stack, host, port)
        admin, admin_address = _bind(stack, admin_host, admin_port)
        service = PolytoeService.open(data_dir, clock=clock)
        stack.callback(service.shutdown)
        service.start()
        feed = EventFeed(service)
        pub_app = public_app(feed)
        adm_app = admin_app(feed, admin_address)
        servers = (_Server(pub_app), _Server(adm_app))
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(server.serve([sock]))
                for server, sock in zip(servers, (public, admin))
            ]
            try:
                while not all(server.started for server in servers):
                    if any(task.done() for task in tasks):
                        raise RuntimeError("listener failed to start")
                    await asyncio.sleep(0.01)
                yield Listeners(
                    f"http://{public_address}", f"http://{admin_address}", service
                )
            finally:
                feed.drain()
                for server in servers:
                    server.should_exit = True
                # Also drain if the caller exits the context with an exception.
                await asyncio.gather(*tasks)
                # Uvicorn cancels stalled requests after its grace period; let
                # those cancellations unwind before ExitStack closes storage.
                for server in servers:
                    await asyncio.gather(
                        *server.server_state.tasks, return_exceptions=True
                    )
                mcp_lazy = getattr(pub_app.state, "mcp_asgi", None)
                if mcp_lazy is not None:
                    mcp_lazy.stop()

"""HTTP waiters share the service's committed cursor and notification order."""

import json
from collections.abc import AsyncIterator
from typing import Any

import anyio
from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse

from .errors import EngineError
from .service import PolytoeService

HEARTBEAT_SECONDS = 15


class EventFeed:
    """One instance for both listeners; drain before shutting down the service."""

    def __init__(self, service: PolytoeService) -> None:
        self.service = service
        self.draining = False

    def drain(self) -> None:
        self.draining = True
        self.service.notify_commit()

    async def _page(
        self, game_id: str, after: int, limit: int, timeout: int
    ) -> tuple[dict[str, Any], bool]:
        notifier = self.service.notifier
        elapsed = self.service.clock.monotonic
        end = elapsed() + timeout
        while True:
            version = notifier.version()
            if self.draining:
                raise EngineError("service_closed", "service shutting down")
            page, terminal = await run_in_threadpool(
                self.service.event_batch, game_id, after=after, limit=limit
            )
            remaining = end - elapsed()
            if page["events"] or terminal or remaining <= 0:
                return page, terminal
            await notifier.wait_async(version, remaining)

    async def poll(
        self, request: Request, game_id: str, after: int, limit: int, timeout: int
    ) -> dict[str, Any]:
        # Request validation consumed the entire body. Only disconnect remains.
        error: Exception = ClientDisconnect()
        async with anyio.create_task_group() as tasks:

            async def monitor() -> None:
                await request.receive()
                tasks.cancel_scope.cancel()

            tasks.start_soon(monitor)
            try:
                page, _ = await self._page(game_id, after, limit, timeout)
            except EngineError as exc:
                error = exc
            else:
                return page
            finally:
                tasks.cancel_scope.cancel()
        raise error

    async def stream(self, game_id: str, after: int) -> StreamingResponse:
        # Validate before sending status/headers. Starlette cancels the iterator
        # on disconnect, including during notifier waits.
        first = await self._page(game_id, after, 100, 0)

        async def frames() -> AsyncIterator[str]:
            page, terminal = first
            while not self.draining:
                for event in page["events"]:
                    yield f"id: {event['id']}\nevent: message\ndata: {json.dumps(event)}\n\n"
                if terminal and not page["has_more"]:
                    return
                if not page["events"]:
                    yield ": heartbeat\n\n"
                try:
                    page, terminal = await self._page(
                        game_id, page["last_event_id"], 100, HEARTBEAT_SECONDS
                    )
                except EngineError:
                    # No JSON errors after the 200. Clients reconnect by cursor.
                    return

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store"},
        )

"""Separate FastAPI applications. UI routes attach to the returned apps only.

The admin app checks its listener authority on every request. Its private
routes require bearer authentication; only a login shell and public login
assets may be added outside the authenticated router.
"""

import json
from importlib.resources import files
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import is_token
from .config import DEFAULTS
from .errors import EngineError
from .service import EVENT_TIMEOUT_MAX
from .streams import EventFeed

_STATUS = {
    "invalid_cursor": 400,
    "invalid_credential": 401,
    "wrong_game": 403,
    "not_joined": 403,
    "eliminated": 403,
    "forbidden": 403,
    "game_not_found": 404,
    "invalid_request": 422,
    "out_of_bounds": 422,
    "invalid_config": 422,
    "game_busy": 409,
    "invalid_state": 409,
    "paused": 409,
    "game_over": 409,
    "stale_turn": 409,
    "not_your_turn": 409,
    "occupied": 409,
    "chat_budget_exhausted": 429,
    "service_closed": 503,
    "scheduler_failed": 503,
}


def _error(code: str, **details: Any) -> JSONResponse:
    # Never include framework diagnostics, paths, input, or engine messages
    # (config errors may include a repr of the supplied value).
    if code not in _STATUS:
        code = "internal_error"
    body = {"error": code, "message": code.replace("_", " ")}
    if code == "stale_turn":
        for field in ("expected_turn", "current_turn", "current_player"):
            body[field] = details[field]
    return JSONResponse(body, status_code=_STATUS.get(code, 500))


class _Boundary:
    """Guard admin authority before routing and keep failures off server logs."""

    def __init__(self, app: ASGIApp, authority: str | None) -> None:
        self.app = app
        self.authority = authority

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def respond(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
            await send(message)

        if self.authority is not None:
            headers = Headers(scope=scope)
            hosts = headers.getlist("host")
            origins = headers.getlist("origin")
            if hosts != [self.authority] or (
                origins and origins != [f"http://{self.authority}"]
            ):
                await _error("forbidden")(scope, receive, respond)
                return
        try:
            await self.app(scope, receive, respond)
        except ClientDisconnect:
            return
        except Exception:  # noqa: BLE001 - suppress untrusted exception data
            # Once streaming has started only the connection can be closed.
            if not started:
                await _error("internal_error")(scope, receive, respond)
            else:
                await send({"type": "http.response.body", "body": b""})


def _pages(app: FastAPI, pages: dict[str, str], assets: dict[str, str]) -> None:
    """Serve whitelisted package-local UI pages and static assets.

    ``pages`` maps a route path to a file under ``web/``; ``assets`` maps
    ``/static/...`` paths to files. Only whitelisted names are served, so no
    path traversal and no non-UI package files leak. The admin mapping only
    ever exposes the login shell and its assets, which contain no secrets.
    """
    web = files("polytoe").joinpath("web")
    cache: dict[str, tuple[bytes, str]] = {}

    def load(relative: str, media: str) -> tuple[bytes, str]:
        if relative not in cache:
            cache[relative] = (web.joinpath(relative).read_bytes(), media)
        return cache[relative]

    def make_page(relative: str):
        async def page(request: Request):
            await _empty(request)
            body, media = load(relative, "text/html; charset=utf-8")
            return Response(body, media_type=media)

        return page

    def make_asset(relative: str, media: str):
        async def asset(request: Request):
            await _empty(request)
            body, type_with_charset = load(relative, media)
            return Response(body, media_type=type_with_charset)

        return asset

    for path, relative in pages.items():
        app.get(path, include_in_schema=False)(make_page(relative))
    for path, spec in assets.items():
        relative, media = spec
        app.get(path, include_in_schema=False)(make_asset(relative, media))


def _app(authority: str | None = None, lifespan=None) -> FastAPI:
    app = FastAPI(
        title="Polytoe" if authority is None else "Polytoe admin",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        lifespan=lifespan,
        responses={
            422: {
                "description": "Invalid request",
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["error", "message"],
                            "properties": {
                                "error": {"type": "string"},
                                "message": {"type": "string"},
                            },
                        }
                    }
                },
            }
        },
    )
    app.add_middleware(_Boundary, authority=authority)

    @app.exception_handler(EngineError)
    async def engine_error(request: Request, exc: EngineError):
        return _error(exc.code, **exc.details)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        return _error("invalid_request")

    @app.exception_handler(HTTPException)
    async def route_error(request: Request, exc: HTTPException):
        code = "not_found" if exc.status_code == 404 else "method_not_allowed"
        return JSONResponse(
            {"error": code, "message": code.replace("_", " ")}, exc.status_code
        )

    return app


def _invalid() -> EngineError:
    return EngineError("invalid_request", "invalid request")


async def _bearer(
    request: Request,
    auth: Annotated[
        HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
    ],
) -> str:
    if (
        len(request.headers.getlist("authorization")) != 1
        or auth is None
        or not is_token(auth.credentials)
    ):
        raise EngineError("invalid_credential", "bearer required")
    return auth.credentials


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise _invalid()
    return obj


def _invalid_number(value: str) -> None:
    raise _invalid()


async def _body(
    request: Request, fields: set[str], *, optional: bool = False
) -> dict[str, Any]:
    if request.query_params:
        raise _invalid()
    types = request.headers.getlist("content-type")
    if (
        len(types) != 1
        or types[0].partition(";")[0].strip().lower() != "application/json"
    ):
        raise _invalid()
    try:
        body = json.loads(
            (await request.body()).decode("utf-8"),
            object_pairs_hook=_object,
            parse_constant=_invalid_number,
        )
    except (ValueError, RecursionError):
        raise _invalid() from None
    if (
        not isinstance(body, dict)
        or body.keys() - fields
        or (not optional and body.keys() != fields)
    ):
        raise _invalid()
    return body


async def _empty(request: Request, *allowed: str) -> None:
    query = request.query_params
    if (
        await request.body()
        or set(query) - set(allowed)
        or len(query.multi_items()) != len(query)
    ):
        raise _invalid()


def _number(value: str) -> int:
    if not value.isascii() or not value.isdecimal():
        raise _invalid()
    try:
        return int(value)
    except ValueError:
        raise _invalid() from None


def _schema(properties: dict, *, optional: bool = False) -> dict:
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if not optional:
        schema["required"] = list(properties)
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": schema}},
        }
    }


def _reads(feed: EventFeed, *, private: bool) -> APIRouter:
    router = APIRouter()
    service = feed.service

    @router.get("/games")
    async def games(request: Request, offset: str = "0", limit: str = "100"):
        await _empty(request, "offset", "limit")
        return await run_in_threadpool(
            service.list_games, offset=_number(offset), limit=_number(limit)
        )

    @router.get("/game/{game_id}")
    async def detail(request: Request, game_id: str):
        await _empty(request)
        return await run_in_threadpool(
            service.admin_get_game if private else service.get_game, game_id
        )

    @router.get("/game/{game_id}/board")
    async def board(request: Request, game_id: str):
        await _empty(request)
        return await run_in_threadpool(service.get_board, game_id)

    @router.get("/game/{game_id}/events")
    async def events(
        request: Request,
        game_id: str,
        after: str = "0",
        timeout: str = "0",
        limit: str = "100",
    ):
        await _empty(request, "after", "timeout", "limit")
        seconds = _number(timeout)
        if seconds > EVENT_TIMEOUT_MAX:
            raise _invalid()
        return await feed.poll(
            request, game_id, _number(after), _number(limit), seconds
        )

    @router.get(
        "/game/{game_id}/stream",
        response_class=Response,
        responses={200: {"content": {"text/event-stream": {}}}},
    )
    async def stream(request: Request, game_id: str, after: str = "0"):
        await _empty(request, "after")
        ids = request.headers.getlist("last-event-id")
        if len(ids) > 1:
            raise _invalid()
        return await feed.stream(game_id, _number(ids[0] if ids else after))

    return router


def public_app(feed: EventFeed) -> FastAPI:
    """Only public routes, public schema and package-local documentation."""
    app = _app()
    service = feed.service
    docs = files("polytoe").joinpath("docs")

    # MCP server for agent clients, mounted on the public listener only.
    # Created manually (not via app.mcp()) because app.mcp() hangs in
    # subprocess environments. Tools take the seat credential as an explicit
    # parameter (FastAPI dependencies do not run for MCP tool calls).
    from .mcp_server import LazyMCPApp

    app.state.mcp_asgi = LazyMCPApp(feed)

    # MCP clients may connect to /mcp without a trailing slash; rewrite the
    # path so the mounted MCP app (which routes at /) receives /mcp/.
    @app.middleware("http")
    async def _mcp_trailing_slash(request: Request, call_next):
        if request.url.path == "/mcp":
            request.scope["path"] = "/mcp/"
        return await call_next(request)

    app.mount("/mcp", app.state.mcp_asgi)

    @app.get("/openapi.json", include_in_schema=False)
    async def schema(request: Request):
        await _empty(request)
        return app.openapi()

    @app.get("/docs", include_in_schema=False)
    async def interactive(request: Request):
        await _empty(request)
        return HTMLResponse(docs.joinpath("openapi.html").read_text(encoding="utf-8"))

    @app.get("/api/docs", response_class=PlainTextResponse)
    async def instructions(request: Request):
        await _empty(request)
        return docs.joinpath("player.txt").read_text(encoding="utf-8")

    @app.put("/api/game/join")
    async def join(request: Request, token: str = Depends(_bearer)):
        await _empty(request)
        return await run_in_threadpool(service.join, token)

    @app.get("/api/game/{game_id}/me")
    async def me(request: Request, game_id: str, token: str = Depends(_bearer)):
        await _empty(request)
        return await run_in_threadpool(service.get_me, game_id, token)

    move_fields = {key: {"type": "integer"} for key in ("turn", "x", "y")}

    @app.post("/api/game/{game_id}/move", openapi_extra=_schema(move_fields))
    async def move(request: Request, game_id: str, token: str = Depends(_bearer)):
        body = await _body(request, set(move_fields))
        return await run_in_threadpool(service.move, game_id, token, **body)

    @app.post(
        "/api/game/{game_id}/chat",
        openapi_extra=_schema({"message": {"type": "string"}}),
    )
    async def chat(request: Request, game_id: str, token: str = Depends(_bearer)):
        body = await _body(request, {"message"})
        return await run_in_threadpool(
            service.send_chat, game_id, token, body["message"]
        )

    _pages(
        app,
        pages={
            "/join": "public/join.html",
            "/": "public/index.html",
            "/game/{game_id}": "public/match.html",
        },
        assets={
            "/static/js/join.js": (
                "public/js/join.js",
                "text/javascript; charset=utf-8",
            ),
            "/static/app.css": ("public/app.css", "text/css; charset=utf-8"),
            "/static/js/fold.js": (
                "public/js/fold.js",
                "text/javascript; charset=utf-8",
            ),
            "/static/js/api.js": ("public/js/api.js", "text/javascript; charset=utf-8"),
            "/static/js/board.js": (
                "public/js/board.js",
                "text/javascript; charset=utf-8",
            ),
            "/static/js/dashboard.js": (
                "public/js/dashboard.js",
                "text/javascript; charset=utf-8",
            ),
            "/static/js/match.js": (
                "public/js/match.js",
                "text/javascript; charset=utf-8",
            ),
        },
    )
    app.include_router(_reads(feed, private=False), prefix="/api")
    return app


def admin_app(feed: EventFeed, authority: str) -> FastAPI:
    """authority is the configured admin host and actual port, not request data."""
    app = _app(authority)
    service = feed.service

    async def authorize(token: str = Depends(_bearer)) -> None:
        if not service.verify_admin(token):
            raise EngineError("invalid_credential", "bearer required")

    private = APIRouter(prefix="/admin", dependencies=[Depends(authorize)])

    @private.get("/openapi.json", include_in_schema=False)
    async def schema(request: Request):
        await _empty(request)
        return app.openapi()

    fields = {
        "name": {"type": "string", "maxLength": 120},
        "labels": {
            "type": "object",
            "additionalProperties": {"type": "string", "maxLength": 120},
        },
        "config": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                name: {"type": "integer", "default": value}
                for name, value in DEFAULTS.items()
            },
        },
    }

    @private.post(
        "/api/game", status_code=201, openapi_extra=_schema(fields, optional=True)
    )
    async def create(request: Request):
        body = await _body(request, set(fields), optional=True)
        if not isinstance(body.get("name", ""), str) or not isinstance(
            body.get("labels", {}), dict
        ):
            raise _invalid()
        if not isinstance(body.get("config", {}), dict):
            raise EngineError("invalid_config", "invalid config")
        return await run_in_threadpool(service.create_game, **body)

    @private.post("/api/game/{game_id}/pause")
    async def pause(request: Request, game_id: str):
        await _empty(request)
        return await run_in_threadpool(service.pause, game_id)

    @private.post("/api/game/{game_id}/resume")
    async def resume(request: Request, game_id: str):
        await _empty(request)
        return await run_in_threadpool(service.resume, game_id)

    @private.post("/api/game/{game_id}/terminate")
    async def terminate(request: Request, game_id: str):
        await _empty(request)
        return await run_in_threadpool(service.terminate, game_id)

    private.include_router(_reads(feed, private=True), prefix="/api")
    app.include_router(private)
    # Only the login shell and its static assets are reachable without the
    # admin bearer; every /admin route above requires authentication.
    _pages(
        app,
        pages={"/": "admin/index.html"},
        assets={
            "/static/admin.css": ("admin/admin.css", "text/css; charset=utf-8"),
            "/static/admin.js": ("admin/admin.js", "text/javascript; charset=utf-8"),
            "/static/live.js": ("admin/live.js", "text/javascript; charset=utf-8"),
            # The admin live view reuses the public read-only fold/board
            # modules; the public app never serves admin assets.
            "/static/js/fold.js": (
                "public/js/fold.js",
                "text/javascript; charset=utf-8",
            ),
            "/static/js/board.js": (
                "public/js/board.js",
                "text/javascript; charset=utf-8",
            ),
        },
    )
    return app

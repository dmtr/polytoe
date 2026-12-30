"""MCP server contract: tools, resources and prompts over the public listener.

Exercises the FastMCP streamable-http endpoint at /mcp with a real loopback
listener, fake clock and temp data dir. Covers all eight tools, error mapping,
resources, the player-task prompt and a full scripted match.
"""

import json

import pytest
from conftest import small_config
from fastmcp import Client

# Import polytoe (which imports uvicorn) before fastmcp to avoid an import-order
# deadlock between fastmcp and uvicorn.
from polytoe.server import listeners

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def arena(tmp_path, clock):
    """One running instance with a fake clock; yields (client_url, service)."""
    async with listeners(tmp_path, clock=clock) as live:
        yield f"{live.public_url}/mcp", live.service


def parse(result) -> dict:
    """Parse a tool result's first content block as JSON."""
    return json.loads(result.content[0].text)


async def create_game(service, **overrides) -> tuple[str, dict[str, str]]:
    out = service.create_game(config=small_config(**overrides))
    game_id = out["game"]["game_id"]
    tokens = {inv["letter"]: inv["token"] for inv in out["invitations"]}
    return game_id, tokens


# ------------------------------------------------------------------
# Discovery: tools, resources, prompts
# ------------------------------------------------------------------


async def test_lists_tools_resources_and_prompts(arena):
    url, _ = arena
    async with Client(url) as client:
        tools = await client.list_tools()
        names = sorted(t.name for t in tools)
        assert names == [
            "get_board",
            "get_events",
            "get_game",
            "get_my_state",
            "join_game",
            "list_games",
            "make_move",
            "send_chat",
        ]
        resources = await client.list_resources()
        uris = sorted(str(r.uri) for r in resources)
        assert "polytoe://games" in uris
        templates = await client.list_resource_templates()
        tmpl_uris = sorted(
            getattr(t, "uri_template", None) or t.uriTemplate for t in templates
        )
        assert "polytoe://game/{game_id}" in tmpl_uris
        assert "polytoe://game/{game_id}/board" in tmpl_uris
        prompts = await client.list_prompts()
        assert [p.name for p in prompts] == ["polytoe_player_task"]


async def test_mcp_endpoint_reachable(tmp_path, clock):
    """The /mcp endpoint must be listed as a route and respond to MCP clients."""
    async with (
        listeners(tmp_path, clock=clock) as live,
        Client(f"{live.public_url}/mcp") as client,
    ):
        tools = await client.list_tools()
        assert len(tools) == 8


# ------------------------------------------------------------------
# Read-only tools
# ------------------------------------------------------------------


async def test_list_games_empty(arena):
    url, _ = arena
    async with Client(url) as client:
        result = parse(await client.call_tool("list_games", {}))
        assert result == {"games": [], "next_offset": None}


async def test_get_game_not_found(arena):
    url, _ = arena
    async with Client(url) as client:
        result = parse(
            await client.call_tool(
                "get_game", {"game_id": "00000000-0000-0000-0000-000000000000"}
            )
        )
        assert result["error"] == "game_not_found"


async def test_get_board_and_game_detail(arena):
    url, service = arena
    game_id, _tokens = await create_game(service)
    async with Client(url) as client:
        detail = parse(await client.call_tool("get_game", {"game_id": game_id}))
        assert detail["game_id"] == game_id
        assert detail["status"] == "waiting"
        assert detail["config"]["board_width"] == 5
        assert len(detail["players"]) == 3

        board = parse(await client.call_tool("get_board", {"game_id": game_id}))
        assert board["width"] == 5
        assert board["height"] == 5
        assert board["win_length"] == 3
        assert len(board["board"]) == 5
        assert all(len(row) == 5 for row in board["board"])


async def test_get_events_pagination(arena):
    url, service = arena
    game_id, tokens = await create_game(service)
    for token in tokens.values():
        service.join(token)
    async with Client(url) as client:
        page = parse(
            await client.call_tool(
                "get_events", {"game_id": game_id, "after": 0, "limit": 3}
            )
        )
        assert len(page["events"]) == 3
        assert page["has_more"] is True
        first_id = page["events"][0]["id"]
        assert first_id == 1

        page2 = parse(
            await client.call_tool(
                "get_events",
                {"game_id": game_id, "after": page["last_event_id"], "limit": 500},
            )
        )
        assert page2["events"][0]["id"] == page["last_event_id"] + 1


async def test_get_events_invalid_cursor(arena):
    url, service = arena
    game_id, _tokens = await create_game(service)
    async with Client(url) as client:
        result = parse(
            await client.call_tool(
                "get_events", {"game_id": game_id, "after": 999, "limit": 10}
            )
        )
        assert result["error"] == "invalid_cursor"


# ------------------------------------------------------------------
# Seat-authenticated tools
# ------------------------------------------------------------------


async def test_join_and_get_my_state(arena):
    url, service = arena
    game_id, tokens = await create_game(service)
    async with Client(url) as client:
        state = parse(await client.call_tool("join_game", {"token": tokens["A"]}))
        assert state["letter"] == "A"
        assert state["joined"] is True
        assert state["status"] == "waiting"

        # Idempotent rejoin
        state2 = parse(await client.call_tool("join_game", {"token": tokens["A"]}))
        assert state2["letter"] == "A"

        me = parse(
            await client.call_tool(
                "get_my_state", {"game_id": game_id, "token": tokens["A"]}
            )
        )
        assert me["letter"] == "A"
        assert me["is_my_turn"] is False  # game not started yet


async def test_join_invalid_token(arena):
    url, _ = arena
    async with Client(url) as client:
        result = parse(await client.call_tool("join_game", {"token": "bad-token"}))
        assert result["error"] == "invalid_credential"


async def test_wrong_game_credential(arena):
    url, service = arena
    _game_id, tokens = await create_game(service)
    # Use the seat token on a different (nonexistent) game id: the credential
    # belongs to a different game.
    async with Client(url) as client:
        result = parse(
            await client.call_tool(
                "get_my_state",
                {
                    "game_id": "00000000-0000-0000-0000-000000000000",
                    "token": tokens["A"],
                },
            )
        )
        assert result["error"] in ("wrong_game", "game_not_found")


async def test_make_move_and_win(arena):
    url, service = arena
    game_id, tokens = await create_game(service, max_moves=25)
    for token in tokens.values():
        service.join(token)
    async with Client(url) as client:
        # A: (0,0) turn 1
        r = parse(
            await client.call_tool(
                "make_move",
                {"game_id": game_id, "token": tokens["A"], "turn": 1, "x": 0, "y": 0},
            )
        )
        assert r["move"]["type"] == "move"
        assert r["move"]["player"] == "A"
        assert r["move"]["x"] == 0 and r["move"]["y"] == 0

        # B: (0,1) turn 2
        await client.call_tool(
            "make_move",
            {"game_id": game_id, "token": tokens["B"], "turn": 2, "x": 0, "y": 1},
        )
        # C: (0,2) turn 3
        await client.call_tool(
            "make_move",
            {"game_id": game_id, "token": tokens["C"], "turn": 3, "x": 0, "y": 2},
        )
        # A: (1,0) turn 4
        await client.call_tool(
            "make_move",
            {"game_id": game_id, "token": tokens["A"], "turn": 4, "x": 1, "y": 0},
        )
        # B: (1,1) turn 5
        await client.call_tool(
            "make_move",
            {"game_id": game_id, "token": tokens["B"], "turn": 5, "x": 1, "y": 1},
        )
        # C: (1,2) turn 6
        await client.call_tool(
            "make_move",
            {"game_id": game_id, "token": tokens["C"], "turn": 6, "x": 1, "y": 2},
        )
        # A: (2,0) turn 7 - winning move (3 in a row horizontally)
        r = parse(
            await client.call_tool(
                "make_move",
                {"game_id": game_id, "token": tokens["A"], "turn": 7, "x": 2, "y": 0},
            )
        )
        assert r["move"]["type"] == "move"

        detail = parse(await client.call_tool("get_game", {"game_id": game_id}))
        assert detail["status"] == "finished"
        assert detail["result"]["reason"] == "line"
        assert detail["result"]["winner"] == "A"


async def test_move_errors(arena):
    url, service = arena
    game_id, tokens = await create_game(service)
    for token in tokens.values():
        service.join(token)
    async with Client(url) as client:
        # Not your turn
        r = parse(
            await client.call_tool(
                "make_move",
                {"game_id": game_id, "token": tokens["B"], "turn": 1, "x": 0, "y": 0},
            )
        )
        assert r["error"] == "not_your_turn"

        # Stale turn (submit wrong turn number)
        r = parse(
            await client.call_tool(
                "make_move",
                {"game_id": game_id, "token": tokens["A"], "turn": 99, "x": 0, "y": 0},
            )
        )
        assert r["error"] == "stale_turn"

        # Out of bounds
        r = parse(
            await client.call_tool(
                "make_move",
                {"game_id": game_id, "token": tokens["A"], "turn": 1, "x": 99, "y": 0},
            )
        )
        assert r["error"] == "out_of_bounds"

        # Valid move then occupied
        await client.call_tool(
            "make_move",
            {"game_id": game_id, "token": tokens["A"], "turn": 1, "x": 0, "y": 0},
        )
        # B tries same cell on turn 2
        r = parse(
            await client.call_tool(
                "make_move",
                {"game_id": game_id, "token": tokens["B"], "turn": 2, "x": 0, "y": 0},
            )
        )
        assert r["error"] == "occupied"


async def test_send_chat(arena):
    url, service = arena
    game_id, tokens = await create_game(service)
    for token in tokens.values():
        service.join(token)
    async with Client(url) as client:
        r = parse(
            await client.call_tool(
                "send_chat",
                {"game_id": game_id, "token": tokens["A"], "message": "hello"},
            )
        )
        assert r["chat"]["type"] == "chat"
        assert r["chat"]["message"] == "hello"
        assert r["chat_messages_remaining"] == 2

        # Blank message rejected
        r = parse(
            await client.call_tool(
                "send_chat",
                {"game_id": game_id, "token": tokens["A"], "message": "   "},
            )
        )
        assert r["error"] == "invalid_request"


async def test_chat_budget_exhausted(arena):
    url, service = arena
    game_id, tokens = await create_game(service, chat_messages_per_round=1)
    for token in tokens.values():
        service.join(token)
    async with Client(url) as client:
        r = parse(
            await client.call_tool(
                "send_chat",
                {"game_id": game_id, "token": tokens["A"], "message": "first"},
            )
        )
        assert r["chat"]["type"] == "chat"
        r = parse(
            await client.call_tool(
                "send_chat",
                {"game_id": game_id, "token": tokens["A"], "message": "second"},
            )
        )
        assert r["error"] == "chat_budget_exhausted"


async def test_move_after_game_over(arena):
    url, service = arena
    game_id, tokens = await create_game(service, max_moves=1)
    for token in tokens.values():
        service.join(token)
    async with Client(url) as client:
        await client.call_tool(
            "make_move",
            {"game_id": game_id, "token": tokens["A"], "turn": 1, "x": 0, "y": 0},
        )
        # Game is now finished (move_limit=1)
        r = parse(
            await client.call_tool(
                "make_move",
                {"game_id": game_id, "token": tokens["B"], "turn": 2, "x": 1, "y": 1},
            )
        )
        assert r["error"] == "game_over"


# ------------------------------------------------------------------
# Resources
# ------------------------------------------------------------------


async def test_resource_games(arena):
    url, service = arena
    game_id, _ = await create_game(service)
    async with Client(url) as client:
        result = await client.read_resource("polytoe://games")
        data = json.loads(result[0].text)
        assert len(data["games"]) == 1
        assert data["games"][0]["game_id"] == game_id


async def test_resource_game_detail(arena):
    url, service = arena
    game_id, _ = await create_game(service)
    async with Client(url) as client:
        result = await client.read_resource(f"polytoe://game/{game_id}")
        data = json.loads(result[0].text)
        assert data["game_id"] == game_id


async def test_resource_board(arena):
    url, service = arena
    game_id, tokens = await create_game(service)
    for token in tokens.values():
        service.join(token)
    async with Client(url) as client:
        await client.call_tool(
            "make_move",
            {"game_id": game_id, "token": tokens["A"], "turn": 1, "x": 2, "y": 2},
        )
        result = await client.read_resource(f"polytoe://game/{game_id}/board")
        data = json.loads(result[0].text)
        assert data["board"][2][2] == "A"


# ------------------------------------------------------------------
# Prompts
# ------------------------------------------------------------------


async def test_player_task_prompt(arena):
    url, _ = arena
    async with Client(url) as client:
        result = await client.get_prompt(
            "polytoe_player_task", {"server_url": "http://127.0.0.1:8080"}
        )
        text = result.messages[0].content.text
        assert "http://127.0.0.1:8080/api/docs" in text
        assert "GAME_TOKEN" in text
        assert "Never disclose your credential" in text


# ------------------------------------------------------------------
# Full match through MCP
# ------------------------------------------------------------------


async def test_full_match_via_mcp(arena):
    """Scripted 3-player match entirely through MCP tools."""
    url, service = arena
    game_id, tokens = await create_game(service, max_moves=25)
    async with Client(url) as client:
        # Join in order C, B, A (last join starts the game)
        for letter in ("C", "B", "A"):
            r = parse(await client.call_tool("join_game", {"token": tokens[letter]}))
            assert r["letter"] == letter

        detail = parse(await client.call_tool("get_game", {"game_id": game_id}))
        assert detail["status"] == "active"
        assert detail["current_player"] == "A"

        moves = [
            ("A", 1, 0, 0),
            ("B", 2, 0, 1),
            ("C", 3, 0, 2),
            ("A", 4, 1, 0),
            ("B", 5, 1, 1),
            ("C", 6, 1, 2),
            ("A", 7, 2, 0),  # A wins with horizontal line
        ]
        for letter, turn, x, y in moves:
            r = parse(
                await client.call_tool(
                    "make_move",
                    {
                        "game_id": game_id,
                        "token": tokens[letter],
                        "turn": turn,
                        "x": x,
                        "y": y,
                    },
                )
            )
            assert "move" in r, f"unexpected error for {letter}: {r}"

        detail = parse(await client.call_tool("get_game", {"game_id": game_id}))
        assert detail["status"] == "finished"
        assert detail["result"]["winner"] == "A"
        assert detail["result"]["reason"] == "line"

        # Events should show the full history
        events = parse(
            await client.call_tool(
                "get_events", {"game_id": game_id, "after": 0, "limit": 500}
            )
        )
        types = [e["type"] for e in events["events"]]
        assert "game_finished" in types
        assert events["events"][-1]["type"] == "game_finished"


# ------------------------------------------------------------------
# MCP not mounted on admin listener
# ------------------------------------------------------------------


async def test_mcp_not_on_admin_listener(tmp_path, clock):
    """Per AGENTS.md: admin routes must never be on the public app and vice
    versa. The MCP endpoint must not exist on the admin listener."""
    import httpx

    async with (
        listeners(tmp_path, clock=clock) as live,
        httpx.AsyncClient(
            base_url=live.admin_url,
            headers={"Authorization": f"Bearer {live.service.admin_token}"},
            trust_env=False,
        ) as admin,
    ):
        response = await admin.get("/mcp")
        assert response.status_code == 404
        response = await admin.get("/mcp/")
        assert response.status_code == 404

"""Gate 3 contracts across both real loopback listeners, never ASGITransport."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from conftest import small_config

from polytoe.server import listeners

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def bearer(value):
    return {"Authorization": f"Bearer {value}"}


@pytest.fixture
async def pair(tmp_path, clock):
    async with (
        listeners(tmp_path, clock=clock) as live,
        httpx.AsyncClient(base_url=live.public_url, trust_env=False) as public,
        httpx.AsyncClient(
            base_url=live.admin_url,
            headers=bearer(live.service.admin_token),
            trust_env=False,
        ) as admin,
    ):
        yield public, admin, live.service


async def create(admin, **config):
    response = await admin.post(
        "/admin/api/game",
        json={
            "name": "private name",
            "labels": {"A": "private label"},
            "config": small_config(**config),
        },
    )
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    data = response.json()
    return "/api/game/" + data["game"]["game_id"], [
        bearer(item["token"]) for item in data["invitations"]
    ]


def check_error(response, status, code):
    assert response.status_code == status
    assert response.json()["error"] == code
    assert response.json()["message"]


async def test_confidentiality_roles_origins_and_local_docs(pair):
    public, admin, service = pair
    path, seats = await create(admin)
    detail = await admin.get(
        "/admin" + path, headers={"Origin": str(admin.base_url).rstrip("/")}
    )
    assert detail.json()["name"] == "private name"
    assert detail.json()["labels"]["A"] == "private label"
    assert "token" not in detail.text
    for headers in [
        {"Host": "elsewhere.invalid"},
        {"Origin": "null"},
        {"Origin": str(public.base_url)},
        [("origin", "null"), ("origin", str(admin.base_url))],
    ]:
        response = await admin.get("/admin" + path, headers=headers)
        check_error(response, 403, "forbidden")
        assert "access-control-allow-origin" not in response.headers
        assert response.headers["cache-control"] == "no-store"
    for private in [
        "/admin/openapi.json",
        "/admin/api/games",
        "/admin" + path,
        "/admin" + path + "/stream",
    ]:
        check_error(
            await admin.get(private, headers=seats[0]), 401, "invalid_credential"
        )
        assert (await public.get(private)).status_code == 404
    assert (await admin.get("/admin/openapi.json")).status_code == 200
    assert (await admin.get("/openapi.json")).status_code == 404
    assert (await public.post("/admin/api/game", json={})).status_code == 404
    check_error(
        await public.put("/api/game/join", headers=bearer(service.admin_token)),
        401,
        "invalid_credential",
    )
    check_error(await public.put("/api/game/join"), 401, "invalid_credential")
    check_error(
        await public.put(
            "/api/game/join", headers=[*seats[0].items(), *seats[1].items()]
        ),
        401,
        "invalid_credential",
    )
    check_error(await public.get(path + "/me", headers=seats[0]), 403, "not_joined")
    for endpoint in [
        "/api/docs",
        "/docs",
        "/openapi.json",
        "/api/games",
        path,
        path + "/board",
        path + "/events",
    ]:
        response = await public.get(endpoint)
        assert response.status_code == 200
        assert all(
            value not in response.text
            for value in [
                "private name",
                "private label",
                "/admin",
                service.admin_token,
                *(h["Authorization"].split()[1] for h in seats),
            ]
        )
    docs = await public.get("/api/docs")
    assert docs.headers["content-type"].startswith("text/plain")
    assert "https://" not in (await public.get("/docs")).text
    schema = (await public.get("/openapi.json")).json()
    for endpoint in schema["paths"]:
        assert (
            endpoint.replace("/api/game/{game_id}", "G") in docs.text
            or endpoint == "/api/docs"
        )
    assert schema["paths"]["/api/game/join"]["put"]["security"]
    assert "requestBody" in schema["paths"]["/api/game/{game_id}/move"]["post"]


async def test_strict_create_real_json_surrogates_no_echo(pair):
    public, admin, _ = pair
    for raw, code in [
        (rb'{"config":{"hidden\ud800":1}}', "invalid_config"),
        (rb'{"config":{"max_moves":"hidden\ud800"}}', "invalid_config"),
        (rb'{"config":{"max_players":true}}', "invalid_config"),
        (rb'{"config":null}', "invalid_config"),
        (rb'{"labels":{"Z":"hidden"}}', "invalid_request"),
        (rb'{"labels":{"A":"hidden\udfff"}}', "invalid_request"),
        (rb'{"name":"hidden\ud800"}', "invalid_request"),
        (rb'{"labels":null}', "invalid_request"),
        (rb'{"name":null}', "invalid_request"),
        (rb'{"name":"hidden","name":"new"}', "invalid_request"),
        (rb'{"hidden\ud800":null}', "invalid_request"),
        (b'{"name":"hidden\xff"}', "invalid_request"),
        (b'{"name":NaN}', "invalid_request"),
        (b"[]", "invalid_request"),
        (b"not-json", "invalid_request"),
    ]:
        response = await admin.post(
            "/admin/api/game", content=raw, headers={"Content-Type": "application/json"}
        )
        check_error(response, 422, code)
        assert "hidden" not in response.text and "\\ud" not in response.text
    for data in [
        {"name": "x" * 121},
        {"labels": {"A": "x" * 121}},
        {"labels": {"A": 7}},
    ]:
        check_error(
            await admin.post("/admin/api/game", json=data), 422, "invalid_request"
        )
    check_error(
        await admin.post("/admin/api/game", content=b"{}"), 422, "invalid_request"
    )
    assert (await public.get("/api/games")).json() == {"games": [], "next_offset": None}
    result = await admin.post("/admin/api/game", json={})
    assert result.status_code == 201
    assert len(result.json()["invitations"]) == 5
    check_error(await admin.post("/admin/api/game", json={}), 409, "game_busy")


async def test_player_contract_and_independent_histories(pair):
    public, admin, _ = pair
    path, seats = await create(admin, chat_messages_per_round=1)
    for seat in seats:
        response = await public.put("/api/game/join", headers=seat)
        assert response.status_code == 200
        assert (
            await public.put("/api/game/join", headers=seat)
        ).json() == response.json()
    me = (await public.get(path + "/me", headers=seats[0])).json()
    assert me["is_my_turn"] and me["letter"] == "A" and me["turn"] == 1
    check_error(
        await public.put("/api/game/join", headers=seats[0], json={}),
        422,
        "invalid_request",
    )
    for body in [
        {"turn": True, "x": 0, "y": 0},
        {"turn": 1, "x": "0", "y": 0},
        {"turn": 1, "x": 0, "y": 0.0},
        {"turn": 1, "x": 0, "y": 0, "letter": "A"},
        {},
    ]:
        check_error(
            await public.post(path + "/move", headers=seats[0], json=body),
            422,
            "invalid_request",
        )
    check_error(
        await public.post(path + "/chat", headers=seats[0], json={"message": " "}),
        422,
        "invalid_request",
    )
    text = " <script>\n💬 "
    chat = await public.post(path + "/chat", headers=seats[1], json={"message": text})
    assert chat.json()["chat"]["message"] == text
    check_error(
        await public.post(path + "/chat", headers=seats[1], json={"message": text}),
        429,
        "chat_budget_exhausted",
    )
    move = {"turn": 1, "x": 0, "y": 1}
    check_error(
        await public.post(path + "/move", headers=seats[1], json=move),
        409,
        "not_your_turn",
    )
    response = await public.post(path + "/move", headers=seats[0], json=move)
    assert response.json()["move"]["id"] + 1 == response.json()["last_event_id"]
    retry = await public.post(path + "/move", headers=seats[0], json=move)
    check_error(retry, 409, "stale_turn")
    assert [
        retry.json()[k] for k in ("expected_turn", "current_turn", "current_player")
    ] == [1, 2, "B"]
    board = (await public.get(path + "/board")).json()
    assert (
        board["board"][1] == "A...."
        and board["last_event_id"] == response.json()["last_event_id"]
    )
    paused = await admin.post("/admin" + path + "/pause")
    assert paused.json()["status"] == "paused"
    check_error(
        await public.post(path + "/chat", headers=seats[0], json={"message": text}),
        409,
        "paused",
    )
    assert (await admin.post("/admin" + path + "/resume")).json()["turn"] == 2
    assert (await admin.post("/admin" + path + "/terminate")).json()[
        "status"
    ] == "terminated"
    terminal = await public.put("/api/game/join", headers=seats[0])
    assert terminal.json()["status"] == "terminated"
    second, _ = await create(admin)
    check_error(
        await public.post(second + "/move", headers=seats[0], json=move),
        403,
        "wrong_game",
    )
    page = (await public.get("/api/games?limit=1")).json()
    assert page["next_offset"] == 1 and page["games"][0]["last_event_id"] == 1
    assert set(page["games"][0]) == set(paused.json())
    assert (await public.get("/api/games?offset=1")).json()["games"][0][
        "status"
    ] == "terminated"
    assert (await public.get(second + "/events")).json()["last_event_id"] == 1


async def test_errors_strict_query_and_missing_game(pair):
    public, admin, _ = pair
    path, _ = await create(admin)
    for suffix in [
        "?limit=0",
        "?limit=501",
        "?after=1.0",
        "?timeout=-1",
        "?timeout=61",
        "?after=0&after=0",
        "?hidden=0",
        "?after=hidden",
    ]:
        response = await public.get(path + "/events" + suffix)
        check_error(response, 422, "invalid_request")
        assert "hidden" not in response.text
    for suffix in ["/events?after=2", "/stream?after=2"]:
        check_error(await public.get(path + suffix), 400, "invalid_cursor")
    check_error(await public.get("/api/game/" + str(uuid4())), 404, "game_not_found")
    response = await public.get("/api/game/hidden")
    check_error(response, 422, "invalid_request")
    assert "hidden" not in response.text
    assert (await public.get("/api/games/")).status_code == 404


async def waiting(service, count):
    async with asyncio.timeout(3):
        while len(service.notifier._async_waiters) != count:
            await asyncio.sleep(0.005)


async def test_poll_disconnect_backfill_sse_resume_and_terminal(pair, clock):
    public, admin, service = pair
    path, seats = await create(admin)
    poll = path + "/events?after=1&timeout=60"
    pending = asyncio.create_task(public.get(poll))
    await waiting(service, 1)
    clock.advance(60)
    assert (await pending).json() == {
        "events": [],
        "last_event_id": 1,
        "has_more": False,
    }
    dropped = asyncio.create_task(public.get(poll))
    await waiting(service, 1)
    dropped.cancel()
    with pytest.raises(asyncio.CancelledError):
        await dropped
    await waiting(service, 0)
    async with public.stream("GET", path + "/stream?after=1") as live:
        assert live.headers["content-type"].startswith("text/event-stream")
        await waiting(service, 1)
    await waiting(service, 0)
    pending = asyncio.create_task(public.get(poll))
    async with admin.stream("GET", "/admin" + path + "/stream") as live:
        await waiting(service, 2)
        for seat in seats:
            await public.put("/api/game/join", headers=seat)
        first = (await pending).json()["events"][0]
        assert first["id"] == 2
        finish = (await admin.post("/admin" + path + "/terminate")).json()
        lines = [line async for line in live.aiter_lines() if not line.startswith(":")]
    history = (await public.get(path + "/events")).json()["events"]
    assert len(history) == finish["last_event_id"]
    assert first == history[1]
    assert [
        item
        for event in history
        for item in [
            f"id: {event['id']}",
            "event: message",
            f"data: {json.dumps(event)}",
            "",
        ]
    ] == lines
    page = (await public.get(path + "/events?after=1&limit=2")).json()
    assert page == {"events": history[1:3], "last_event_id": 3, "has_more": True}
    resumed = await public.get(
        path + "/stream?after=99", headers={"Last-Event-ID": "3"}
    )
    assert [
        json.loads(line[6:])
        for line in resumed.text.splitlines()
        if line.startswith("data: ")
    ] == history[3:]
    end = finish["last_event_id"]
    assert (await public.get(path + f"/events?after={end}&timeout=60")).json()[
        "events"
    ] == []
    assert (await public.get(path + f"/stream?after={end}")).text == ""


async def test_commit_between_snapshot_and_async_wait_cannot_be_lost(pair, monkeypatch):
    public, admin, service = pair
    path, seats = await create(admin)
    wait = service.notifier.wait_async
    entered = asyncio.Event()
    proceed = asyncio.Event()

    async def delayed_wait(version, timeout):
        entered.set()
        await proceed.wait()
        await wait(version, timeout)

    monkeypatch.setattr(service.notifier, "wait_async", delayed_wait)
    async with asyncio.timeout(3):
        pending = asyncio.create_task(public.get(path + "/events?after=1&timeout=60"))
        await entered.wait()
        joined = await public.put("/api/game/join", headers=seats[0])
        proceed.set()
        page = (await pending).json()
    assert page["last_event_id"] == joined.json()["last_event_id"] == 2
    assert page["events"][0]["type"] == "player_joined"


async def test_terminal_sse_drains_multiple_bounded_pages_without_detail_load(
    pair, monkeypatch
):
    public, admin, service = pair
    path, seats = await create(admin, chat_messages_per_round=100)
    for seat in seats:
        await public.put("/api/game/join", headers=seat)
    for index in range(100):
        response = await public.post(
            path + "/chat",
            headers=seats[0],
            json={"message": f"{index}\n\nid: 500\n💬"},
        )
        assert response.status_code == 200
    await admin.post("/admin" + path + "/terminate")

    def no_detail(*args):
        raise AssertionError("unexpected full history load")

    monkeypatch.setattr(service, "_load_locked", no_detail)
    terminal = await public.get(path + "/stream")
    data = [
        json.loads(line[6:])
        for line in terminal.text.splitlines()
        if line.startswith("data: ")
    ]
    assert len(data) == 107
    assert data == (await public.get(path + "/events?limit=500")).json()["events"]
    assert data[-1]["type"] == "game_terminated"
    assert "\nid: 500" not in terminal.text


async def test_storage_exception_is_not_reflected_or_logged(pair, monkeypatch, caplog):
    public, _, service = pair

    def fail(**kwargs):
        raise RuntimeError("private diagnostic")

    monkeypatch.setattr(service, "list_games", fail)
    response = await public.get("/api/games")
    check_error(response, 500, "internal_error")
    assert "private diagnostic" not in response.text + caplog.text

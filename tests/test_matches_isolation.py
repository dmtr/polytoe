"""PLAN.md gate 6 (offline): two isolated data dirs, distinct port pairs,
independent histories and cross-game credential rejection.

Both instances run real loopback listeners on ephemeral ports with their own
generated admin credential files and fake clocks. Players use only the
public API; only the harness drives admin endpoints and the clocks.
"""

from __future__ import annotations

import pytest
from helpers import T0, Arena

from polytoe.clock import FakeClock

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def join_and_move(arena: Arena, tokens: dict[str, str]) -> None:
    """Join C,B,A and place one A mark through public endpoints only."""
    bots = {letter: arena.bot(tokens[letter]) for letter in "ABC"}
    try:
        for letter in ("C", "B", "A"):
            await bots[letter].join()
        assert (await bots["A"].move(1, 0, 0)).status_code == 200
    finally:
        for bot in bots.values():
            await bot.close()


async def test_two_isolated_instances_and_cross_game_credentials(tmp_path, clock):
    clock2 = FakeClock(T0)
    async with (
        Arena(tmp_path / "one", clock) as one,
        Arena(tmp_path / "two", clock2) as two,
    ):
        # Distinct port pairs: four different ephemeral loopback ports.
        public1, admin1 = one.ports()
        public2, admin2 = two.ports()
        assert len({public1, admin1, public2, admin2}) == 4
        # Independently generated admin credential files.
        token1 = (one.data_dir / "admin_token").read_text(encoding="ascii")
        token2 = (two.data_dir / "admin_token").read_text(encoding="ascii")
        assert token1 != token2

        async with (
            one.admin_client() as admin_one,
            two.admin_client() as admin_two,
        ):
            game1, seats1 = await one.create_game(admin_one)
            game2, seats2 = await two.create_game(
                admin_two,
                board_width=4,
                board_height=4,
                win_length=2,
                max_moves=4,
                turn_timeout_seconds=30,
            )
            await join_and_move(one, seats1)
            await join_and_move(two, seats2)

            async with one.public_client() as pub1, two.public_client() as pub2:
                # Independent listings: each instance sees only its own game.
                list1 = (await pub1.get("/api/games")).json()["games"]
                list2 = (await pub2.get("/api/games")).json()["games"]
                assert [g["game_id"] for g in list1] == [game1]
                assert [g["game_id"] for g in list2] == [game2]
                # Independent histories: event ids restart at 1 per game,
                # and the configs differ per instance.
                hist1 = await one.history(game1)
                hist2 = await two.history(game2)
                assert [e["id"] for e in hist1] == list(range(1, len(hist1) + 1))
                assert [e["id"] for e in hist2] == list(range(1, len(hist2) + 1))
                assert hist1[0]["config"] != hist2[0]["config"]
                assert {e["type"] for e in hist1} >= {"move", "turn_started"}
                assert {e["type"] for e in hist2} >= {"move", "turn_started"}

                # Cross-instance credential rejection: the other data dir
                # does not know this verifier at all.
                response = await pub2.get(
                    f"/api/game/{game2}/me", headers=bearer(seats1["A"])
                )
                assert response.status_code == 401
                assert response.json()["error"] == "invalid_credential"
                response = await pub2.put("/api/game/join", headers=bearer(seats1["A"]))
                assert response.status_code == 401
                assert response.json()["error"] == "invalid_credential"
                # Admin credentials never act as seat credentials either.
                response = await pub2.put("/api/game/join", headers=one.admin_headers())
                assert response.status_code == 401
                assert response.json()["error"] == "invalid_credential"

                # Same-instance cross-game rejection: terminate game1, start
                # game1b, and the old seat credential is wrong_game on game1b.
                terminated = await admin_one.post(f"/admin/api/game/{game1}/terminate")
                assert terminated.status_code == 200
                game1b, seats1b = await one.create_game(
                    admin_one,
                    board_width=6,
                    board_height=6,
                    win_length=3,
                    max_moves=9,
                )
                response = await pub1.get(
                    f"/api/game/{game1b}/me", headers=bearer(seats1["A"])
                )
                assert response.status_code == 403
                assert response.json()["error"] == "wrong_game"
                response = await pub1.post(
                    f"/api/game/{game1b}/move",
                    headers=bearer(seats1["A"]),
                    json={"turn": 1, "x": 0, "y": 0},
                )
                assert response.status_code == 403
                assert response.json()["error"] == "wrong_game"
                # The old credential still resolves to its own terminated
                # game on join (idempotent), never to game1b.
                response = await pub1.put("/api/game/join", headers=bearer(seats1["A"]))
                assert response.status_code == 200
                assert response.json()["game_id"] == game1
                assert response.json()["status"] == "terminated"
                # A fresh seat credential belongs to game1b instead.
                fresh = one.bot(seats1b["B"])
                try:
                    state = await fresh.join()
                    assert state["game_id"] == game1b and state["letter"] == "B"
                    response = await pub1.get(
                        f"/api/game/{game1b}/me", headers=bearer(seats1b["B"])
                    )
                    assert response.status_code == 200
                    assert response.json()["letter"] == "B"
                finally:
                    await fresh.close()
                # Both games on instance one keep independent histories.
                listing = (await pub1.get("/api/games?limit=10")).json()["games"]
                assert [g["game_id"] for g in listing] == [game1b, game1]
                assert [g["status"] for g in listing] == ["waiting", "terminated"]
                hist1b = await one.history(game1b)
                assert hist1b[0]["id"] == 1 and hist1b[0]["game_id"] == game1b
                assert hist1b != hist1

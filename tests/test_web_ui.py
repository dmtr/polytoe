"""Gate 5 UI unit tests: page/asset routes, role separation, bundle hygiene
and JavaScript fold parity against the Python engine (via system node)."""

import asyncio
import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import httpx
import pytest
from conftest import started

from polytoe.engine import Game
from polytoe.server import listeners

WEB = files("polytoe").joinpath("web")


def _run(coro):
    return asyncio.run(coro)


def test_public_pages_and_assets_served(tmp_path, clock):
    async def run():
        async with listeners(tmp_path, clock=clock) as live:
            game_id, _ = started(live.service)
            async with httpx.AsyncClient(
                base_url=live.public_url, trust_env=False
            ) as client:
                root = await client.get("/")
                assert root.status_code == 200
                assert "text/html" in root.headers["content-type"]
                assert "Polytoe" in root.text
                match = await client.get(f"/game/{game_id}")
                assert match.status_code == 200 and "board" in match.text
                css = await client.get("/static/app.css")
                assert css.status_code == 200
                assert css.headers["content-type"].startswith("text/css")
                js = await client.get("/static/js/match.js")
                assert js.status_code == 200
                assert js.headers["content-type"].startswith("text/javascript")
                # Whitelist only: unknown or traversal asset names 404.
                assert (await client.get("/static/nope.js")).status_code == 404
                assert (await client.get("/static/../http.py")).status_code == 404
                assert (await client.get("/static/")).status_code == 404
                # No admin routes or admin assets on the public listener.
                assert (await client.get("/admin/api/games")).status_code == 404
                assert (await client.get("/admin")).status_code == 404
                assert (await client.get("/static/admin.js")).status_code == 404
                assert (await client.get("/static/admin.css")).status_code == 404
                assert (await client.get("/static/live.js")).status_code == 404

    _run(run())


def test_web_assets_ship_in_installed_package():
    """Every web file under src is present in the installed package data."""
    web = files("polytoe").joinpath("web")
    expected = {
        "public/index.html",
        "public/match.html",
        "public/app.css",
        "public/js/api.js",
        "public/js/board.js",
        "public/js/dashboard.js",
        "public/js/fold.js",
        "public/js/match.js",
        "admin/index.html",
        "admin/admin.css",
        "admin/admin.js",
        "admin/live.js",
    }
    present = {str(p.relative_to(web)) for p in web.rglob("*") if p.is_file()}
    assert expected <= present


def test_admin_shell_public_but_api_protected(tmp_path, clock):
    async def run():
        async with listeners(tmp_path, clock=clock) as live:
            token = (tmp_path / "admin_token").read_text(encoding="ascii").strip()
            async with httpx.AsyncClient(
                base_url=live.admin_url, trust_env=False
            ) as client:
                shell = await client.get("/")
                assert shell.status_code == 200 and "Admin" in shell.text
                assert (await client.get("/static/admin.js")).status_code == 200
                assert (await client.get("/static/admin.css")).status_code == 200
                # The admin live view is served from the admin allowlist,
                # including the shared public fold/board modules.
                assert (await client.get("/static/live.js")).status_code == 200
                assert (await client.get("/static/js/fold.js")).status_code == 200
                assert (await client.get("/static/js/board.js")).status_code == 200
                # Admin assets are login-shell only: no seat or public URLs.
                admin_js = (await client.get("/static/admin.js")).text
                assert '"/api/game/join"' not in admin_js  # no seat endpoints
                assert "/move" not in admin_js and "/chat" not in admin_js
                assert (await client.get("/admin/api/games")).status_code == 401
                authed = await client.get(
                    "/admin/api/games", headers={"Authorization": f"Bearer {token}"}
                )
                assert authed.status_code == 200
                # Seat credential endpoints do not exist on the admin listener.
                assert (await client.put("/api/game/join")).status_code == 404

    _run(run())


def test_web_bundle_hygiene():
    """No innerHTML anywhere, no secrets, no cross-listener URLs in bundles."""
    public = WEB.joinpath("public")
    admin = WEB.joinpath("admin")
    for path in sorted(public.rglob("*")) + sorted(admin.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert "innerHTML" not in text, f"innerHTML in {path.name}"
        assert "admin_token" not in text, f"admin token reference in {path.name}"
        assert "localStorage" not in text and "sessionStorage" not in text
        assert "document.cookie" not in text
    for path in sorted(public.rglob("*")):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert "/admin" not in text, f"admin reference in public bundle {path.name}"


def _node_events_fold(node, events_path, fold_path):
    script = (
        "import { readFileSync } from 'node:fs';\n"
        "const { fold } = await import(process.argv[1]);\n"
        "const events = JSON.parse(readFileSync(process.argv[2], 'utf8'));\n"
        "const s = fold(events);\n"
        "console.log(JSON.stringify({phase: s.phase, turn: s.turn, "
        "currentPlayer: s.currentPlayer, moveCount: s.moveCount, "
        "outcome: s.outcome, lastEventId: s.lastEventId, marks: s.marks, "
        "seats: Object.fromEntries(Object.entries(s.seats).map(([k, v]) => [k, "
        "{joined: v.joined, eliminated: v.eliminated, "
        "consecutiveTimeouts: v.consecutiveTimeouts, moves: v.moves, "
        "messages: v.messages, longestLine: v.longestLine}]))}));\n"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", script, fold_path, events_path],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _require_node():
    # Required JS checks fail loudly when system node is absent; they are
    # never silently skipped.
    node = shutil.which("node")
    if node is None:
        pytest.fail("system node is required for the JS fold/syntax checks")
    return node


def test_js_fold_parity_with_engine(tmp_path):
    """The browser fold must reproduce the Python engine fold exactly."""
    _require_node()
    from polytoe.service import PolytoeService

    with PolytoeService.open(tmp_path / "data") as service:
        game_id, tokens = started(service, max_moves=7)
        service.move(game_id, tokens["A"], 1, 0, 0)
        service.move(game_id, tokens["B"], 2, 0, 1)
        service.send_chat(game_id, tokens["C"], "<img src=x onerror=alert(1)>")
        service.move(game_id, tokens["C"], 3, 0, 2)
        service.move(game_id, tokens["A"], 4, 1, 0)
        service.move(game_id, tokens["B"], 5, 1, 1)
        service.move(game_id, tokens["C"], 6, 1, 2)
        service.move(game_id, tokens["A"], 7, 2, 0)  # A wins with a line
        events = service.event_batch(game_id, after=0, limit=500)[0]["events"]

    game = Game.from_events(events)
    expected = {
        "phase": game.phase,
        "turn": game.turn,
        "currentPlayer": game.current_player,
        "moveCount": game.move_count,
        "outcome": game.outcome,
        "lastEventId": game.last_event_id,
        "marks": {f"{x},{y}": l for (x, y), l in game.marks.items()},
        "seats": {
            letter: {
                "joined": s.joined,
                "eliminated": s.eliminated,
                "consecutiveTimeouts": s.consecutive_timeouts,
                "moves": s.moves,
                "messages": s.messages,
                "longestLine": s.longest_line,
            }
            for letter, s in game.seats.items()
        },
    }
    events_path = tmp_path / "events.json"
    events_path.write_text(json.dumps(events), encoding="utf-8")
    fold_path = str(Path(str(WEB.joinpath("public/js/fold.js"))))
    actual = _node_events_fold(shutil.which("node"), str(events_path), fold_path)
    assert actual == expected


def test_js_modules_syntax(tmp_path):
    """Bounded syntax check of every shipped JS module via node --check."""
    node = _require_node()
    for path in sorted(WEB.rglob("*.js")):
        target = tmp_path / (path.stem + ".mjs")
        target.write_bytes(path.read_bytes())
        result = subprocess.run(
            [node, "--check", str(target)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, f"{path.name}: {result.stderr}"

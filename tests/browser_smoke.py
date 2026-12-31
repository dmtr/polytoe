"""Browser smoke for the Polytoe UI (PLAN.md gate 5).

Usage: python tests/browser_smoke.py <chromium-headless-shell-executable>

Runs a real headless Chromium against two ephemeral loopback listeners from
polytoe.server.listeners, with a generated admin credential and a fake clock
owned by the test harness. Fresh isolated browser context per viewport; no
screenshots, no external URLs, no visible UI. If the executable is absent the
script FAILS (exit 1) instead of downloading anything.
"""

import asyncio
import re
import sys
import tempfile
import threading
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

HOSTILE = "<img src=x onerror=window.__pwned=1>"

results = []


def check(name, condition):
    results.append((name, bool(condition)))
    print(f"{'PASS' if condition else 'FAIL'}  {name}", flush=True)


class SmokeServer:
    """Owns the listeners, fake clock, admin creation and bots in one thread."""

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.loop = None
        self.arena = None
        self.game_id = None
        self.bots = None

    def _run(self):
        from polytoe.clock import FakeClock
        from tests.helpers.harness import T0, Arena, match_config

        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

        async def setup():
            self.arena = Arena(self.data_dir, FakeClock(T0))
            await self.arena.start()
            async with self.arena.admin_client() as admin:
                response = await admin.post(
                    "/admin/api/game",
                    json={
                        "name": "smoke game",
                        "labels": {"A": "alpha", "B": "bravo", "C": "charlie"},
                        "config": match_config(),
                    },
                )
                assert response.status_code == 201, response.text
                data = response.json()
                self.game_id = data["game"]["game_id"]
                self.tokens = {
                    item["letter"]: item["token"] for item in data["invitations"]
                }
            self.bots = {
                letter: self.arena.bot(self.tokens[letter]) for letter in "CBA"
            }
            for letter in ("C", "B", "A"):
                await self.bots[letter].join()
            response = await self.bots["A"].chat(HOSTILE)
            assert response.status_code == 200, response.text
            await self.bots["A"].poll(timeout=1)

        try:
            self.loop.run_until_complete(setup())
            self.ready.set()
            self.loop.run_forever()
        finally:

            async def teardown():
                for bot in (self.bots or {}).values():
                    await bot.close()
                if self.arena is not None:
                    await self.arena.stop()

            try:
                self.loop.run_until_complete(teardown())
            finally:
                self.loop.close()

    def start(self):
        self.thread.start()
        if not self.ready.wait(timeout=30):
            raise RuntimeError("server thread did not become ready")

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=30)

    def call(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=30)

    # Scenario steps driven from the browser thread.
    def move(self, letter, turn, x, y):
        async def step():
            response = await self.bots[letter].move(turn, x, y)
            assert response.status_code == 200, response.text
            await self.bots[letter].poll(timeout=1)

        self.call(step())

    def control(self, action):
        async def step():
            async with self.arena.admin_client() as admin:
                response = await admin.post(f"/admin/api/game/{self.game_id}/{action}")
                assert response.status_code == 200, response.text

        self.call(step())

    def create_terminated(self, n):
        """Create and immediately terminate n games (finished-history pages)."""
        from tests.helpers.harness import match_config

        async def step():
            async with self.arena.admin_client() as admin:
                for _ in range(n):
                    response = await admin.post(
                        "/admin/api/game", json={"config": match_config()}
                    )
                    assert response.status_code == 201, response.text
                    game_id = response.json()["game"]["game_id"]
                    done = await admin.post(f"/admin/api/game/{game_id}/terminate")
                    assert done.status_code == 200, done.text

        self.call(step())

    @property
    def public_url(self):
        return self.arena.public_url

    @property
    def admin_url(self):
        return self.arena.admin_url

    @property
    def admin_token(self):
        # Harness-owned credential; never printed or put in a URL.
        return self.arena.admin_headers()["Authorization"].split(" ", 1)[1]


def wait_for(page, fn, timeout=10000):
    page.wait_for_function(fn, timeout=timeout)


def run_browser(executable):
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="polytoe-smoke-") as data_dir:
        server = SmokeServer(data_dir)
        server.start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path=executable, args=["--no-sandbox"]
                )
                try:
                    desktop = browser.new_context(
                        viewport={"width": 1280, "height": 800}
                    )
                    page = desktop.new_page()
                    page_errors = []
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.goto(f"{server.public_url}/game/{server.game_id}")
                    wait_for(
                        page,
                        "() => window.__polytoe && document.querySelector('#board-wrap').dataset.phase === 'active'",
                    )
                    # --- live rendering (desktop) ---
                    check(
                        "match renders board canvas",
                        page.locator("#board").count() == 1,
                    )
                    check(
                        "match renders minimap", page.locator("#minimap").count() == 1
                    )
                    check(
                        "roster lists three seats",
                        page.locator("#roster table tr").count() == 4,
                    )
                    status = page.locator("#status-bar").inner_text()
                    check(
                        "status shows moves/turn/current",
                        "Moves 0/7" in status
                        and "Turn 1" in status
                        and "Current: A" in status,
                    )
                    check(
                        "countdown running",
                        page.locator("#st-countdown").get_attribute("data-frozen")
                        == "false",
                    )
                    check(
                        "hostile chat rendered as literal text",
                        HOSTILE in page.locator("#chat-log").inner_text(),
                    )
                    check(
                        "hostile markup is not DOM",
                        page.locator("#chat-log img").count() == 0,
                    )
                    check(
                        "hostile onerror never ran",
                        page.evaluate("() => window.__pwned") is None,
                    )
                    check(
                        "no replay controls while active",
                        page.locator("#replay-controls").is_hidden(),
                    )

                    # --- zoom / pan / fit / minimap ---
                    z0 = float(page.locator("#board-wrap").get_attribute("data-zoom"))
                    page.click("#zoom-in")
                    z1 = float(page.locator("#board-wrap").get_attribute("data-zoom"))
                    check("zoom button changes scale", z1 > z0)
                    page.click("#zoom-out")
                    page.click("#fit-board")
                    z2 = float(page.locator("#board-wrap").get_attribute("data-zoom"))
                    check(
                        "fit board restores overview", abs(z2 - z0) < 0.01 or z2 <= z1
                    )
                    page.click("#fit-occupied")  # empty board falls back to full
                    page.locator("#minimap").click(position={"x": 10, "y": 10})
                    check(
                        "minimap click navigates, never plays",
                        page.locator("#board-wrap").get_attribute("data-marks") == "0",
                    )
                    page.mouse.move(640, 400)
                    page.mouse.wheel(0, -240)
                    z4 = float(page.locator("#board-wrap").get_attribute("data-zoom"))
                    check("wheel zoom around pointer works", z4 > z2)

                    # --- chat scroll is preserved and jump-to-newest is meaningful ---
                    page.evaluate(
                        """() => {
                          const c = document.getElementById('chat-log');
                          c.style.maxHeight = '72px';
                          c.scrollTop = 0;
                          c.dispatchEvent(new Event('scroll'));
                        }"""
                    )
                    check(
                        "scrolling up offers jump to newest",
                        page.locator("#jump-newest").is_visible(),
                    )

                    # --- SSE: new event appears without reload ---
                    server.move("A", 1, 0, 0)
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '1'",
                    )
                    check("SSE delivers new move", True)
                    check(
                        "chat update preserves an older scroll position",
                        page.locator("#chat-log").evaluate("(c) => c.scrollTop") == 0
                        and page.locator("#jump-newest").is_visible(),
                    )
                    page.click("#jump-newest")
                    check(
                        "jump to newest scrolls down and hides itself",
                        page.locator("#jump-newest").is_hidden()
                        and page.locator("#chat-log").evaluate(
                            "(c) => c.scrollTop + c.clientHeight >= c.scrollHeight - 24"
                        ),
                    )

                    # --- disconnect / reconnect with no lost updates ---
                    page.evaluate("() => window.__polytoe.closeStream()")
                    server.move("B", 2, 0, 1)
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '2'",
                    )
                    wait_for(
                        page,
                        "() => window.__polytoe.streamStatus === 'live'",
                        timeout=15000,
                    )
                    check("reconnect backfills with no lost updates", True)

                    # --- follow mode: toggle stays on, manual navigation clears ---
                    page.click("#follow")
                    check(
                        "follow toggle enables and tracks aria-pressed",
                        page.evaluate("() => window.__polytoe.following") is True
                        and page.locator("#follow").get_attribute("aria-pressed")
                        == "true",
                    )

                    # --- stream gap: an ID jump triggers backfill, not contiguous apply ---
                    page.evaluate(
                        """() => {
                          window.__gapIds = [];
                          window.__gapStatus = null;
                          window.__gapStream = window.__polytoe.openStream(0,
                            (evs) => window.__gapIds.push(...evs.map((e) => e.id)),
                            (st) => { window.__gapStatus = st; });
                        }"""
                    )
                    wait_for(
                        page,
                        "() => window.__gapIds.length >= 2 && window.__gapStatus === 'live'",
                    )
                    page.evaluate("() => { window.__gapStream.cursor -= 1; }")
                    server.move("C", 3, 0, 2)
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '3'",
                    )
                    wait_for(
                        page,
                        "() => window.__gapStatus === 'live' && window.__gapIds.includes(window.__polytoe.state.lastEventId)",
                        timeout=15000,
                    )
                    check(
                        "ID jump > cursor+1 backfills through REST and recovers",
                        True,
                    )
                    check(
                        "follow stays on across live marks",
                        page.evaluate("() => window.__polytoe.following") is True
                        and page.locator("#follow").get_attribute("aria-pressed")
                        == "true",
                    )
                    page.mouse.move(640, 400)
                    page.mouse.wheel(0, -240)
                    check(
                        "manual wheel navigation disables follow",
                        page.evaluate("() => window.__polytoe.following") is False
                        and page.locator("#follow").get_attribute("aria-pressed")
                        == "false",
                    )

                    # --- accessible event list: player and (x, y) as text ---
                    check(
                        "event log exposes move player and coordinates",
                        "move · C (0, 2)" in page.locator("#event-log").inner_text(),
                    )

                    # --- minimap shows every seat color on a fresh background ---
                    minimap_colors = page.evaluate(
                        """() => {
                          const c = document.getElementById('minimap');
                          const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                          const colors = new Set();
                          for (let i = 0; i < d.length; i += 4) {
                            colors.add(d[i] + ',' + d[i+1] + ',' + d[i+2]);
                          }
                          return colors.size;
                        }"""
                    )
                    check(
                        "minimap shows all seat colors (background reset)",
                        minimap_colors >= 5,  # background + viewport rect + 3 seats
                    )

                    # --- admin page in a fresh context: authenticated live view ---
                    admin_ctx = browser.new_context(
                        viewport={"width": 1280, "height": 800}
                    )
                    apage = admin_ctx.new_page()
                    apage.on("pageerror", lambda e: page_errors.append(str(e)))
                    apage.on("dialog", lambda d: d.accept())
                    apage.goto(server.admin_url + "/")
                    check(
                        "admin shell hides private body before login",
                        apage.locator("#admin-body").is_hidden()
                        and apage.locator("#login-panel").is_visible(),
                    )
                    apage.fill("#token", server.admin_token)
                    apage.click("#login")
                    wait_for(
                        apage,
                        "() => !document.querySelector('#admin-body').hidden",
                    )
                    check("admin login with harness credential works", True)
                    wait_for(
                        apage,
                        "() => !document.querySelector('#live-panel').hidden && document.querySelector('#live-status').dataset.phase === 'active'",
                        timeout=15000,
                    )
                    check("admin live view follows the active game", True)
                    check(
                        "admin live board initially fits its viewport",
                        apage.evaluate("() => window.__polytoeAdmin.liveScale") > 1,
                    )
                    check(
                        "admin explains automatic start after the last join",
                        "turn 1 starts automatically"
                        in apage.locator("#auto-start-note").inner_text()
                        and "no manual start"
                        in apage.locator("#auto-start-note").inner_text(),
                    )
                    check(
                        "admin roster shows joined seats with private labels",
                        apage.locator("#live-roster table tr").count() == 4
                        and "alpha" in apage.locator("#live-roster").inner_text()
                        and "bravo" in apage.locator("#live-roster").inner_text()
                        and "charlie" in apage.locator("#live-roster").inner_text(),
                    )
                    check(
                        "admin chat shows public messages as literal text",
                        HOSTILE in apage.locator("#live-chat").inner_text()
                        and apage.locator("#live-chat img").count() == 0,
                    )
                    check(
                        "admin current panel shows private name and labels",
                        "smoke game" in apage.locator("#current").inner_text()
                        and "alpha" in apage.locator("#current").inner_text(),
                    )
                    check(
                        "admin controls legal only for current phase",
                        not apage.locator("#btn-pause").is_disabled()
                        and apage.locator("#btn-resume").is_disabled()
                        and not apage.locator("#btn-terminate").is_disabled(),
                    )

                    # --- live update on the admin page via the authenticated stream ---
                    server.move("A", 4, 1, 0)
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '4'",
                    )
                    wait_for(
                        apage,
                        "() => document.querySelector('#live-status').dataset.marks === '4'",
                        timeout=15000,
                    )
                    check(
                        "admin live view updates from the authenticated stream",
                        True,
                    )

                    # --- legal pause/resume through the admin page ---
                    apage.click("#btn-pause")
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.phase === 'paused'",
                    )
                    wait_for(
                        apage,
                        "() => document.querySelector('#live-status').dataset.phase === 'paused'",
                        timeout=15000,
                    )
                    check("admin pause reaches the public page", True)
                    wait_for(
                        apage,
                        "() => document.querySelector('#pause-note').textContent.includes('by admin')",
                    )
                    check(
                        "admin pause note explains the reason",
                        "by admin" in apage.locator("#pause-note").inner_text(),
                    )
                    c1 = page.locator("#st-countdown").inner_text()
                    frozen1 = page.locator("#st-countdown").get_attribute("data-frozen")
                    page.wait_for_timeout(700)
                    c2 = page.locator("#st-countdown").inner_text()
                    check(
                        "paused countdown frozen",
                        frozen1 == "true" and c1 == c2 and "paused" in c1,
                    )
                    apage.click("#btn-resume")
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.phase === 'active'",
                    )
                    wait_for(
                        apage,
                        "() => document.querySelector('#live-status').dataset.phase === 'active'",
                        timeout=15000,
                    )
                    check(
                        "admin resume unfreezes countdown",
                        page.locator("#st-countdown").get_attribute("data-frozen")
                        == "false",
                    )

                    # --- failed initial history fetch stops safely; active-game
                    # logout/re-login resets and restarts the same live view ---
                    errors_before = len(page_errors)
                    apage.route(
                        "**/admin/api/game/*/events?**",
                        lambda route: route.abort(),
                    )
                    apage.click("#logout")
                    apage.fill("#token", server.admin_token)
                    apage.click("#login")
                    wait_for(
                        apage,
                        "() => document.querySelector('#live-conn').dataset.status === 'error'",
                    )
                    check(
                        "admin initial history failure stops safely",
                        apage.locator("#live-panel").is_hidden()
                        and len(page_errors) == errors_before,
                    )
                    apage.unroute("**/admin/api/game/*/events?**")
                    apage.click("#logout")
                    apage.fill("#token", server.admin_token)
                    apage.click("#login")
                    wait_for(
                        apage,
                        "() => !document.querySelector('#live-panel').hidden && document.querySelector('#live-status').dataset.phase === 'active'",
                        timeout=15000,
                    )
                    check(
                        "active-game logout and re-login restarts the live view",
                        apage.evaluate("() => window.__polytoeAdmin.liveGameId")
                        == server.game_id
                        and apage.evaluate("() => window.__polytoeAdmin.refreshLoops")
                        == 1,
                    )

                    # --- narrow mobile viewport ---
                    mobile = browser.new_context(viewport={"width": 390, "height": 844})
                    mpage = mobile.new_page()
                    mpage.on("pageerror", lambda e: page_errors.append(str(e)))
                    mpage.goto(server.public_url + "/")
                    wait_for(
                        mpage,
                        "() => document.querySelectorAll('#unfinished .game-card').length === 1",
                    )
                    check(
                        "dashboard shows the unfinished game",
                        "watch live" in mpage.locator("#unfinished").inner_text(),
                    )
                    mpage.goto(f"{server.public_url}/game/{server.game_id}")
                    wait_for(
                        mpage,
                        "() => window.__polytoe && document.querySelector('#board-wrap').dataset.phase === 'active'",
                    )
                    check(
                        "mobile match renders board/roster/status",
                        mpage.locator("#roster table tr").count() == 4
                        and "Turn" in mpage.locator("#status-bar").inner_text(),
                    )
                    mobile.close()

                    # --- finish the game, live page follows to terminal ---
                    server.move("B", 5, 1, 1)
                    server.move("C", 6, 1, 2)
                    server.move("A", 7, 2, 0)  # A wins with a line
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.phase === 'finished'",
                        timeout=15000,
                    )
                    check("live page reaches finished via SSE", True)
                    wait_for(
                        page, "() => !document.querySelector('#replay-controls').hidden"
                    )
                    check(
                        "replay controls appear on active-to-terminal transition", True
                    )
                    check(
                        "replay cursor set to terminal history end",
                        page.evaluate("() => window.__polytoe.replayIndex")
                        == page.evaluate(
                            "() => window.__polytoe.state.events.length - 1"
                        ),
                    )
                    check(
                        "outcome banner shown",
                        "Finished: line" in page.locator("#outcome").inner_text(),
                    )

                    # --- winning lines drawn red on the canvas ---
                    has_red = page.evaluate(
                        """() => {
                          const c = document.getElementById('board');
                          const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                          for (let i = 0; i < d.length; i += 4) {
                            if (d[i] > 180 && d[i+1] < 90 && d[i+2] < 90) return true;
                          }
                          return false;
                        }"""
                    )
                    check("winning lines are red on the canvas", has_red)

                    # --- replay move stepping from a non-move cursor ---
                    page.evaluate(
                        "() => document.activeElement && document.activeElement.blur()"
                    )
                    page.keyboard.press("Shift+ArrowLeft")
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '7'",
                    )
                    page.keyboard.press("Shift+ArrowLeft")
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '6'",
                    )
                    page.keyboard.press("Shift+ArrowRight")
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '7'",
                    )
                    check(
                        "move stepping from terminal cursor finds adjacent moves",
                        True,
                    )
                    step_from_chat = page.evaluate(
                        """() => {
                          const ev = window.__polytoe.state.events;
                          const chatIdx = ev.findIndex((e) => e.type === 'chat');
                          const firstMoveAfter = ev.findIndex((e, i) => i > chatIdx && e.type === 'move');
                          const s = document.querySelector('#rp-slider');
                          s.value = String(chatIdx);
                          s.dispatchEvent(new Event('input'));
                          document.querySelector('#rp-next-move').click();
                          return { chatIdx, firstMoveAfter, landed: window.__polytoe.replayIndex };
                        }"""
                    )
                    check(
                        "next move from a chat cursor is the first move after it",
                        step_from_chat["landed"] == step_from_chat["firstMoveAfter"]
                        and step_from_chat["firstMoveAfter"]
                        > step_from_chat["chatIdx"],
                    )

                    # --- replay clock frozen at the replayed event timestamp ---
                    frozen_clock = page.evaluate(
                        """() => {
                          const ev = window.__polytoe.state.events;
                          let idx = -1;
                          for (let i = 0; i < ev.length; i++) if (ev[i].type === 'turn_started') idx = i;
                          const s = document.querySelector('#rp-slider');
                          s.value = String(idx);
                          s.dispatchEvent(new Event('input'));
                          const cd = document.querySelector('#st-countdown');
                          return { frozen: cd.dataset.frozen, text: cd.textContent };
                        }"""
                    )
                    check(
                        "replay clock is frozen at the replayed event time",
                        frozen_clock["frozen"] == "true"
                        and frozen_clock["text"].startswith("⏱"),
                    )

                    # Native Space activation on the focused End button must
                    # still work; the global replay shortcut must not cancel it.
                    page.evaluate(
                        """() => {
                          window.__spaceDefaultPrevented = null;
                          document.addEventListener('keydown', (e) => {
                            if (e.code === 'Space') window.__spaceDefaultPrevented = e.defaultPrevented;
                          }, { once: true });
                        }"""
                    )
                    page.focus("#rp-end")
                    page.keyboard.press("Space")
                    wait_for(
                        page,
                        "() => window.__polytoe.replayIndex === Number(document.querySelector('#rp-slider').max)",
                    )
                    check(
                        "Space does not hijack a focused button",
                        page.evaluate("() => window.__spaceDefaultPrevented") is False,
                    )
                    page.evaluate(
                        "() => document.activeElement && document.activeElement.blur()"
                    )

                    # --- replay: seek hides future facts; end parity ---
                    page.evaluate("""() => {
                      const s = document.querySelector('#rp-slider');
                      s.value = '9'; s.dispatchEvent(new Event('input'));
                    }""")
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '2'",
                    )
                    check("replay seek hides future marks", True)
                    chat_text = page.locator("#chat-log").inner_text()
                    check("replay keeps already-sent chat only", HOSTILE in chat_text)
                    page.click("#rp-end")
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '7'",
                    )
                    wait_for(
                        page,
                        "() => document.querySelector('#parity').dataset.ok === 'true'",
                    )
                    check("replay end state matches server snapshot", True)
                    page.evaluate(
                        "() => document.activeElement && document.activeElement.blur()"
                    )
                    page.keyboard.press("Home")
                    wait_for(
                        page,
                        "() => document.querySelector('#board-wrap').dataset.marks === '0'",
                    )
                    check("keyboard Home seeks to start", True)

                    # --- backfill delivering a terminal event never goes live after stop ---
                    terminal_stream = page.evaluate(
                        """async () => {
                          let status = null;
                          const ids = [];
                          const s = window.__polytoe.openStream(0,
                            (evs) => ids.push(...evs.map((e) => e.id)),
                            (st) => { status = st; });
                          const deadline = Date.now() + 8000;
                          while (status !== 'done' && Date.now() < deadline) {
                            await new Promise((r) => setTimeout(r, 50));
                          }
                          const stopped = s.stopped;
                          s.stop();
                          return { status, count: ids.length,
                                   total: Number(document.querySelector('#rp-slider').max) + 1,
                                   stopped };
                        }"""
                    )
                    check(
                        "backfilled terminal event stops the stream without going live",
                        terminal_stream["status"] == "done"
                        and terminal_stream["stopped"]
                        and terminal_stream["count"] == terminal_stream["total"],
                    )

                    # --- dashboard: pagination preserved across refresh, game ID shown ---
                    server.create_terminated(21)
                    page.goto(server.public_url + "/")
                    # The 21 newer terminated games fill page one; the
                    # original finished game is expected on page two.
                    wait_for(
                        page,
                        "() => document.querySelectorAll('#finished .game-card').length === 20 && !document.querySelector('#load-more').hidden",
                        timeout=15000,
                    )
                    check("dashboard paginates finished games", True)
                    page.click("#load-more")
                    wait_for(
                        page,
                        "() => document.querySelectorAll('#finished .game-card').length === 22",
                        timeout=15000,
                    )
                    check("load more appends the next page", True)
                    check(
                        "dashboard lists finished game for replay",
                        server.game_id in page.locator("#finished").inner_text()
                        and "finished"
                        in page.locator("#finished").inner_text().lower(),
                    )
                    check(
                        "public cards show dimensions and result",
                        "5×5" in page.locator("#finished").inner_text()
                        and "line" in page.locator("#finished").inner_text(),
                    )
                    check(
                        "public cards show the game ID",
                        server.game_id in page.locator("#finished").inner_text(),
                    )
                    page.wait_for_timeout(5600)  # let the periodic refresh run
                    check(
                        "refresh preserves pages loaded with Load more",
                        page.locator("#finished .game-card").count() == 22,
                    )

                    # --- admin page: create with name/labels/all nine settings ---
                    wait_for(
                        apage,
                        "() => !document.querySelector('#btn-create').disabled",
                        timeout=15000,
                    )
                    apage.fill("#f-name", "second game")
                    apage.fill("#f-public-url", server.public_url)
                    apage.fill("#label-A", "label-a")
                    apage.fill("#label-B", "label-b")
                    apage.fill("#label-C", "label-c")
                    settings = {
                        "board_width": "6",
                        "board_height": "6",
                        "max_players": "3",
                        "win_length": "3",
                        "max_moves": "9",
                        "turn_timeout_seconds": "90",
                        "max_consecutive_timeouts": "2",
                        "chat_max_length": "200",
                        "chat_messages_per_round": "2",
                    }
                    for name, value in settings.items():
                        apage.fill(f"#cfg-{name}", value)
                    apage.click("#btn-create")
                    wait_for(
                        apage,
                        "() => !document.querySelector('#invitations-panel').hidden",
                        timeout=15000,
                    )
                    wait_for(
                        apage,
                        "() => document.querySelector('#current').textContent.includes('second game') && document.querySelector('#current').textContent.includes('0/9 moves')",
                    )
                    check(
                        "authenticated create with name, labels and nine settings works",
                        apage.locator("#invitations .inv-row").count() == 3
                        and "second game" in apage.locator("#current").inner_text()
                        and "0/9 moves" in apage.locator("#current").inner_text(),
                    )
                    check(
                        "one-time invitations show a copy button per seat",
                        apage.locator("#invitations .inv-row button").count() == 3,
                    )
                    task_text = apage.locator("#task-template").inner_text()
                    check(
                        "task text has the public URL and no token combined",
                        server.public_url in task_text
                        and "#token=" in task_text
                        and all(t not in task_text for t in server.tokens.values())
                        and "Bearer" not in task_text,
                    )
                    # Keep generated credentials off the system clipboard.
                    apage.evaluate(
                        "() => { navigator.clipboard.writeText = async text => { window.invite = text; }; }"
                    )
                    links = []
                    for index, letter in enumerate("ABC"):
                        apage.locator("#invitations button").nth(index).click()
                        message = apage.evaluate("window.invite")
                        prefix, _, link = message.rpartition("\n")
                        check(
                            f"seat {letter} invitation includes instructions and one private link",
                            prefix
                            == f"{task_text}\n\nPrivate join link for seat {letter}"
                            and "Monitor game events" in task_text
                            and "/join#token=" not in task_text
                            and bool(
                                re.fullmatch(
                                    re.escape(server.public_url)
                                    + r"/join#token=pt_[A-Za-z0-9_-]+",
                                    link,
                                )
                            ),
                        )
                        links.append(link)
                    check("each seat receives a distinct link", len(set(links)) == 3)
                    guest = apage.context.new_page()
                    guest.goto(links[0])
                    guest.wait_for_selector("#match:visible", timeout=5000)
                    check(
                        "link joins seat A and clears fragment",
                        guest.url == server.public_url + "/join"
                        and "seat A" in guest.locator("#status").inner_text(),
                    )
                    check(
                        "spectator link contains no seat credential",
                        bool(
                            re.fullmatch(
                                r"/game/[0-9a-f-]{36}",
                                guest.locator("#match").get_attribute("href"),
                            )
                        ),
                    )
                    guest.reload()
                    guest.wait_for_selector("#status[data-error]", timeout=5000)
                    guest.close()
                    apage.click("#dismiss-invitations")  # dialog auto-accepted
                    wait_for(
                        apage,
                        "() => document.querySelector('#invitations-panel').hidden",
                    )
                    check(
                        "dismissal warns and removes token buttons from the DOM",
                        apage.locator("#invitations .inv-row").count() == 0
                        and apage.locator("#invitations").inner_text() == "",
                    )
                    # Terminate the waiting game through the admin page (legal control).
                    wait_for(
                        apage,
                        "() => document.querySelector('#live-status').dataset.phase === 'waiting'",
                        timeout=15000,
                    )
                    apage.click("#btn-terminate")  # confirm dialog auto-accepted
                    wait_for(
                        apage,
                        "() => document.querySelector('#btn-create') && !document.querySelector('#btn-create').disabled",
                        timeout=15000,
                    )
                    check(
                        "admin terminate ends the unfinished game legally",
                        apage.locator("#btn-terminate").is_disabled(),
                    )

                    # --- logout stops loops; repeated login does not stack them ---
                    apage.click("#logout")
                    check(
                        "logout clears the session and stops the refresh loop",
                        apage.locator("#admin-body").is_hidden()
                        and apage.locator("#login-panel").is_visible()
                        and apage.evaluate("() => window.__polytoeAdmin.refreshLoops")
                        == 0
                        and apage.evaluate("() => window.__polytoeAdmin.signedIn")
                        is False,
                    )
                    # Two full login/logout cycles: no duplicate loops may stack.
                    for _ in range(2):
                        apage.fill("#token", server.admin_token)
                        apage.click("#login")
                        wait_for(
                            apage,
                            "() => !document.querySelector('#admin-body').hidden",
                        )
                        apage.click("#logout")
                    apage.fill("#token", server.admin_token)
                    apage.click("#login")
                    wait_for(
                        apage,
                        "() => !document.querySelector('#admin-body').hidden && window.__polytoeAdmin.refreshLoops === 1",
                        timeout=15000,
                    )
                    check(
                        "repeated login keeps exactly one refresh loop",
                        apage.evaluate("() => window.__polytoeAdmin.refreshLoops") == 1,
                    )
                    admin_ctx.close()

                    # --- role separation ---
                    import httpx

                    with httpx.Client(trust_env=False) as http:
                        check(
                            "no admin API on public listener",
                            http.get(f"{server.public_url}/admin/api/games").status_code
                            == 404,
                        )
                        check(
                            "admin API rejects missing bearer",
                            http.get(f"{server.admin_url}/admin/api/games").status_code
                            == 401,
                        )
                        shell = http.get(f"{server.admin_url}/")
                        check(
                            "admin login shell served without credentials",
                            shell.status_code == 200 and "Admin" in shell.text,
                        )
                        check(
                            "no admin assets on the public listener",
                            http.get(f"{server.public_url}/static/admin.js").status_code
                            == 404
                            and http.get(
                                f"{server.public_url}/static/live.js"
                            ).status_code
                            == 404,
                        )
                        public_detail = http.get(
                            f"{server.public_url}/api/game/{server.game_id}"
                        ).json()
                        check(
                            "no admin-only data (name/labels) on public reads",
                            "name" not in public_detail
                            and "labels" not in public_detail,
                        )

                    # --- authenticated admin reads/stream (harness owns the token) ---
                    admin_headers = server.arena.admin_headers()
                    with httpx.Client(trust_env=False, timeout=10.0) as http:
                        check(
                            "admin stream rejects missing bearer",
                            http.get(
                                f"{server.admin_url}/admin/api/game/{server.game_id}/stream?after=0"
                            ).status_code
                            == 401,
                        )
                        with http.stream(
                            "GET",
                            f"{server.admin_url}/admin/api/game/{server.game_id}/stream?after=0",
                            headers=admin_headers,
                        ) as admin_stream:
                            check(
                                "authenticated admin SSE stream opens",
                                admin_stream.status_code == 200
                                and admin_stream.headers["content-type"].startswith(
                                    "text/event-stream"
                                ),
                            )
                            payload = b""
                            for chunk in admin_stream.iter_bytes():
                                payload += chunk
                                if (
                                    b"game_finished" in payload
                                    or b"game_terminated" in payload
                                ):
                                    break
                            check(
                                "admin SSE sees the same committed history",
                                b"game_created" in payload and b"move" in payload,
                            )
                        authed_detail = http.get(
                            f"{server.admin_url}/admin/api/game/{server.game_id}",
                            headers=admin_headers,
                        )
                        check(
                            "authenticated admin detail read works with private fields",
                            authed_detail.status_code == 200
                            and authed_detail.json()["status"] == "finished"
                            and authed_detail.json()["labels"]
                            == {
                                "A": "alpha",
                                "B": "bravo",
                                "C": "charlie",
                            },
                        )

                    # --- cold load of the finished page still replays ---
                    cold = desktop.new_page()
                    cold.on("pageerror", lambda e: page_errors.append(str(e)))
                    cold.goto(f"{server.public_url}/game/{server.game_id}")
                    wait_for(
                        cold,
                        "() => window.__polytoe && !document.querySelector('#replay-controls').hidden",
                    )
                    check(
                        "cold-loaded finished page shows replay controls",
                        True,
                    )
                    wait_for(
                        cold,
                        "() => document.querySelector('#board-wrap').dataset.marks === '7'",
                    )
                    wait_for(
                        cold,
                        "() => document.querySelector('#parity').dataset.ok === 'true'",
                    )
                    check(
                        "cold terminal page starts at history end",
                        cold.locator("#parity").get_attribute("data-ok") == "true",
                    )
                    cold.evaluate("""() => {
                      const s = document.querySelector('#rp-slider');
                      s.value = '9'; s.dispatchEvent(new Event('input'));
                    }""")
                    wait_for(
                        cold,
                        "() => document.querySelector('#board-wrap').dataset.marks === '2'",
                    )
                    cold.click("#rp-restart")
                    wait_for(
                        cold,
                        "() => document.querySelector('#board-wrap').dataset.marks === '0'",
                    )
                    check(
                        "restart-from-beginning is explicit (cursor 0, empty board)",
                        cold.evaluate("() => window.__polytoe.replayIndex") == 0,
                    )
                    cold.close()

                    # --- uncaught page errors are failures, not prints ---
                    for error in page_errors:
                        print(f"PAGEERROR {error}", flush=True)
                    check("no uncaught page errors", not page_errors)
                finally:
                    browser.close()
        finally:
            server.stop()


def main():
    if len(sys.argv) < 2:
        print(
            "FAIL: no chromium executable passed (usage: browser_smoke.py <executable>)"
        )
        return 1
    executable = sys.argv[1]
    if not Path(executable).is_file():
        print(
            f"FAIL: chromium executable not found at {executable}; nothing was installed or downloaded"
        )
        return 1
    try:
        run_browser(executable)
    except Exception as error:  # noqa: BLE001 - report, never leak tokens
        check(
            f"smoke run completed without harness error ({type(error).__name__})", False
        )
    failed = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} browser checks passed")
    if failed:
        print("failed: " + "; ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

# Polytoe implementation gates

Gates 1-6 are implemented and validated (281 pytest tests, Ruff clean, 82/82
headless-Chromium smoke checks); gate 7 is pending. Keep each milestone
independently testable. Follow [conventions](AGENTS.md). Use deterministic
clocks, temporary storage and local clients; no paid inference for these gates.

1. **Scaffold and engine.** Done. Package with uv, Python 3.11+, Ruff, pytest,
   CLI and typed config. Implement [pure rules](DESIGN.md) and event fold.
   Test non-square boards, all boundaries, gaps, no wrap, overlines, forks,
   last permitted winning move, full board, draw, alphabetical wrap after
   elimination, skipped turns, chat allowance timing and immutable marks.
2. **Durable service.** Done. SQLite WAL, one writer service, atomic projections
   and ordered events, invitation verifiers, injected deadlines. Race duplicate
   moves, last joins, creates, timer vs move at deadline, stale timers after
   pause/resume and simultaneous final actions. Inject rollback/crash. Restart
   during active play must pause before timers. Replay equals persisted state.
3. **Two listeners and [API](API.md).** Done. Test real local HTTP with random ports.
   Verify idempotent join, wrong-game rejection, no label/token leaks, admin
   endpoints absent on public port, independent game histories, consistent
   snapshots, cursor pagination, empty polls, disconnects, reconnect, no lost
   wakeups, terminal streams and agent docs matching actual responses.
4. **Scripted players.** Done. Three independent clients using only documented
   endpoints. Join C,B,A; with win_length=3 and max_moves=7 on a 5×5 board,
   A takes (0,0),(1,0),(2,0), B takes (0,1),(1,1), C takes (0,2),(1,2)
   in round-robin order. Expect A victory, not draw. Add separate capped
   draw, timeout elimination, chat quota and restart-resume runs. Bots are
   test clients, never strategic server endpoints.
5. **[Browser](UI.md).** Done: dashboard, live canvas, minimap, chat, roster,
   admin controls and terminal replay are implemented and smoke-tested in a
   real headless Chromium (82/82 checks). Exercise narrow and desktop layouts,
   zoom, pointer mapping, keyboard controls, hostile message text, SSE
   disconnect, clock display, role separation and end-to-end replay parity.
6. **Release candidate.** Done. Offline gates and the documented fresh-install
   workflow passed. Two isolated data dirs and distinct port pairs are covered.
   Exact version, effective settings, task template and reproducible bot traces
   are in docs/baseline.md. Token handling was reviewed before publication.
7. **MCP server.** Done. The public listener mounts an MCP server at /mcp
   (FastMCP streamable-http, stateless) exposing the eight public tools, three
   resources and the player-task prompt documented in API.md. fastmcp is imported
   lazily so CLI subprocesses that never hit /mcp are unaffected. Covered by
   tests/test_mcp.py (21 tests).
8. **Baseline handoff.** Pending (out of scope for now). With explicit
   authorization, run existing agent
   frameworks as independent processes before changing their memory designs.
   Same operational prompt; rotate seats, record model/config, timing, outcome,
   token cost and timeout failures. Repeat after architectural changes.
   Do not infer a memory advantage just from winning or cumulative prompt size.

Out of scope: live rewind, multi-match hosting in one instance, tournaments,
private chat, agent orchestration, forced sandboxing and model-specific code.

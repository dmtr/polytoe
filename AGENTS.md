# Working on Polytoe

Implementation through gate 6 (offline release) is complete; gate 7 remains.
Read README.md, DESIGN.md, API.md, UI.md and PLAN.md for the authoritative
decisions. Keep decisions and public docs synchronized; call out changed game
semantics before implementation. Independent reviews always use Antigravity
Gemini Neon at medium thinking; do not substitute another reviewer without an
explicit user decision.

- Independent Python 3.11+ project with uv, FastAPI, Pydantic, Uvicorn, SQLite
  WAL. Vanilla HTML, CSS, JS modules and Canvas. No Node build, container,
  external server, model SDK or Arian dependency required.
- Pure deterministic engine. Inject time. One service serializes deadlines and
  actions. Durable append-only events and projections in one transaction.
  REST long polls and browser SSE must see the same post-commit order.
- Never mount admin routes or private assets on the public app. Allowlist
  public fields. No credentials in fixtures, URLs, logs or screenshots. Treat
  player messages as untrusted text, never HTML. Default loopback only.
- Tests use temporary data dirs, fake clocks, generated test credentials,
  deterministic bots and ephemeral ports. No real agents or paid inference
  unless explicitly requested. Test failure and race paths, not just victories.
- Once scaffolded, run uv sync --locked, uv run pytest, uv run ruff check .
  and uv run ruff format --check . before handoff. Check Python 3.11 and
  perform a browser smoke test for UI changes. Record any unrun checks.
- No tactical assistance in the server or instructions. The documented HTTP
  contract is the only integration. Keep unfinished-game scope and terminal
  replay scope small; do not add tournaments or generalized game plugins.

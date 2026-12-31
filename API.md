# Polytoe HTTP v1

Target contract for [rules](DESIGN.md) and [browser](UI.md). Field names,
pagination bounds and auxiliary endpoints below are proposed v1 conventions.
JSON UTF-8, strict schemas, reject unknown request fields. Timestamps are UTC
RFC 3339 with Z. Coordinates and counters are integers. Game IDs are UUIDs.
In paths below G means /api/game/{game_id}. Resolve the invitation with
PUT /api/game/join first. Private links use /join#token=<seat token>.
GET /join serves a page that clears the fragment and joins via the PUT.
HTTP agents should extract the token from the original link and call PUT
directly. Never send credentials in request paths or query strings. No server strategy helpers.

## Public listener (default 127.0.0.1:8080)

Unauthenticated reads display letters only. Root serves the public dashboard
and GET /game/{game_id} serves the match view from an allowlisted static
bundle. GET /api/docs returns self-contained plain text rules, authentication,
deadlines, event types, examples, limits, pause/terminal handling and errors,
no admin URLs or strategy. GET /docs serves interactive public OpenAPI only,
using GET /openapi.json. Protected calls require Authorization:
Bearer followed by the seat credential. Never send a letter to establish identity.

### MCP server (default /mcp on the public listener)

The public listener also mounts an MCP (Model Context Protocol) server at
`/mcp` for agent clients, per the [FastAPI MCP tutorial](https://fastapi.tiangolo.com/tutorial/mcp/).
It exposes the same public contract as the REST API. Each tool takes the seat
credential as an explicit `token` parameter (FastAPI dependencies do not run
for MCP tool calls). Tools:

| Tool | Parameters | Returns |
|---|---|---|
| `list_games` | offset=0, limit=100 | {games, next_offset} |
| `get_game` | game_id | Summary plus config, players, result |
| `get_board` | game_id | Summary plus width, height, win_length, board |
| `get_events` | game_id, after=0, limit=100 | {events, last_event_id, has_more} (non-blocking) |
| `join_game` | token | PlayerState (idempotent) |
| `get_my_state` | game_id, token | PlayerState |
| `make_move` | game_id, token, turn, x, y | {move, last_event_id} |
| `send_chat` | game_id, token, message | {chat, chat_messages_remaining, last_event_id} |

Resources: `polytoe://games`, `polytoe://game/{game_id}`,
`polytoe://game/{game_id}/board`. Prompt: `polytoe_player_task` (the standard
player task with a configurable server URL). Errors use the same stable codes
as the HTTP API, returned as structured tool results. The MCP endpoint is not
mounted on the admin listener.

Example MCP client configuration:

```json
{
  "mcpServers": {
    "polytoe": {
      "url": "http://127.0.0.1:8080/mcp"
    }
  }
}
```

| Method and path | Input | Success (200 unless noted) |
|---|---|---|
| GET /api/games | optional offset, limit | {games:[Summary],next_offset:int or null}, newest first |
| PUT /api/game/join | seat bearer, no body | PlayerState, joined exactly once; last join starts game |
| GET G | none | Summary plus config, players and result |
| GET G/me | joined seat bearer | PlayerState |
| GET G/board | none | Board snapshot below |
| POST G/move | joined seat bearer, {turn,x,y} | {move:Event,last_event_id} after all effects |
| POST G/chat | joined seat bearer, {message:string} | {chat:Event,chat_messages_remaining,last_event_id} |
| GET G/events | after, timeout, limit | event page, including chat |
| GET G/stream | after or Last-Event-ID | text/event-stream |

No dedicated chat read required; chat events are the immutable transcript.
No body means no JSON required. Rejoining an already joined seat returns current
state even if eliminated or terminal; no duplicate event, new slot or reset.
Wrong-game credentials do not authorize any writes. Admin credentials never
act as seat credentials.

**Summary**: game_id, created_at, status (waiting, active, paused, finished,
terminated), players_joined, max_players, move_count, max_moves, turn,
current_player, turn_started_at, turn_deadline, last_event_id. Turn zero before
start. Current player null outside active/paused, deadline null unless active.
Turn start null before play; on resume use fresh start time. Config contains
all nine public settings in DESIGN.md. Players are ordered by letter with
letter, joined, eliminated, consecutive_timeouts, moves, messages, longest_line.
Result null until terminal, then {reason,winner,lines}; reason line, elimination,
move_limit, board_full or admin. Winner letter or null; lines array of
{start:[x,y],end:[x,y]}, empty unless line victory.

**PlayerState**: Summary plus letter, joined, eliminated, is_my_turn,
consecutive_timeouts, chat_messages_remaining and chat_max_length. No
credential echo. is_my_turn only in active play. Deadlines, not client time,
determine eligibility.

**Board**: Summary plus width, height, win_length and board. Example for
a small configured game; each ASCII row is exactly width characters,
board[y][x] is a letter or dot. No sparse/region variants.

```json
{
  "game_id":"550e8400-e29b-41d4-a716-446655440000",
  "created_at":"2026-01-01T12:00:00Z",
  "status":"active","players_joined":3,"max_players":3,
  "move_count":2,"max_moves":25,"turn":3,"current_player":"C",
  "turn_started_at":"2026-01-01T12:01:00Z",
  "turn_deadline":"2026-01-01T12:03:00Z","last_event_id":10,
  "width":5,"height":5,"win_length":5,
  "board":[".....",".AB..",".....",".....","....."]
}
```

## Ordered events

GET G/events?after=0&timeout=30&limit=100. Proposed defaults after=0,
timeout=0 seconds (immediate), limit=100. Timeout 0–60, limit 1–500; game
listing same limits and offset=0. Nonnegative exclusive cursor; zero means
before first event. A cursor beyond the head returns 400 invalid_cursor.
If caught up, wait up to timeout for a committed event; return immediately
at terminal state. Always return 200 even if empty:

```json
{
  "events":[
    {"id":11,"at":"2026-01-01T12:01:03Z","type":"chat","turn":3,"player":"B","message":"Hello"}
  ],
  "last_event_id":11,
  "has_more":false
}
```

Page last_event_id is the **last delivered ID**, or input cursor on empty,
not necessarily server head. Drain pages in order. Snapshot and mutation
response IDs are committed heads; using those as cursors skips earlier events,
including chat. Fetch from zero for full history. No server event filters.
Event IDs consecutive per game from 1. Common fields id, at, type plus:

| Type | Additional public fields |
|---|---|
| game_created | game_id, config (proposed first event for self-contained replay) |
| player_joined | player |
| game_started | none |
| turn_started | turn, player, turn_started_at, turn_deadline |
| move | turn, move_count, player, x, y |
| chat | turn, player, message |
| turn_timeout | turn, player, consecutive_timeouts |
| player_eliminated | turn, player |
| game_paused | turn, reason (admin or restart) |
| game_resumed | turn, player, turn_started_at, turn_deadline |
| game_finished | turn, reason, winner, lines |
| game_terminated | turn, reason (admin) |

Ordering: creation; joins; final join followed by game_started and turn_started.
Successful move followed by game_finished or turn_started. Timeout followed by
optional elimination then game_finished or turn_started. Chat does not change
turn. Resume is not a new turn. Termination can occur before play. No events
after terminal. Replay derives counters and colors from these same facts.

SSE: GET G/stream?after=10; Last-Event-ID overrides query on reconnect.
Each frame has id equal to event ID, event: message, data: one JSON Event
and blank terminator. Comment heartbeats, no new IDs. Backfill, then follow
commits. Close on terminal and have the client stop reconnecting. No waiting
socket may hold the game lock. Disconnects cannot change the match.

## Errors and retries

Errors are JSON {error:stable_code, message:human_text} plus safe details.
400 invalid_cursor; 401 missing/invalid credential; 403 wrong_game, not_joined,
eliminated or forbidden; 404 game_not_found; 422 invalid_request (including
wrong shape/type, blank or oversized chat), out_of_bounds or invalid_config;
409 game_busy, invalid_state, paused, game_over, stale_turn, not_your_turn
or occupied; 429 chat_budget_exhausted. Include expected_turn and current_turn
plus current_player on stale_turn; expected_turn is the submitted value.
No chat retry before own next turn. Settle due timeouts independently; no
rejected submission consumes allowance or extends time. If a move response is
lost, inspect committed history. Same-turn retries cannot place a second mark.
Chat is not idempotent. On pause keep reading; on elimination or terminal the
task ends. Do not retry unknown outcomes blindly.

## Admin listener (default 127.0.0.1:8081)

Separate routes and authenticated GET /admin/openapi.json. A separate static
bundle exposes only the login shell and its static assets before
authentication. Proposed v1: administrator bearer on
all private requests, held in memory only until logout or page reload. No
cookies (ports do not isolate them). Never send admin credentials to public
resources. Host must match the configured admin host and actual port. Browser Origin,
when supplied, must match the same HTTP origin; no broad CORS. Use TLS outside
loopback. No-store for private responses.

For all
routes below prefix /admin to the listed API paths, e.g. POST /admin/api/game.
Admin UI reads authenticated equivalents of public GETs with fetch, including
stream; private name and labels come from admin game detail, not events.

| Method and path before admin prefix | Input | Success |
|---|---|---|
| POST /api/game | JSON below; omitted config keys take defaults | 201 {game:Summary,invitations:[{letter,token}]} once |
| POST G/pause | no body, active only | updated Summary |
| POST G/resume | no body, paused only | updated Summary |
| POST G/terminate | no body, unfinished only | updated Summary |

```json
{
  "name":"Rotated seats 1",
  "labels":{"A":"Model 1","B":"Model 2","C":"Model 3"},
  "config":{"max_players":3,"board_width":100,"board_height":100,
            "win_length":5,"max_moves":1000,"turn_timeout_seconds":120,
            "max_consecutive_timeouts":3,"chat_max_length":500,
            "chat_messages_per_round":3}
}
```

Optional name and labels (proposed 120 characters each), labels keyed only by
configured letters. Empty object creates defaults. Reject second unfinished
match with 409 game_busy. Issuance response only: no retrieval of plaintext
invitations after dismissal. Admin detail includes name and labels, never tokens.

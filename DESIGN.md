# Polytoe v1: rules and persistence

One unfinished match per server, unlimited historical matches. Finite rectangular
board, not an infinite plane. No matchmaking, ratings, cross-game accounts,
groups, private chat, strategic hints or framework integration. See [API](API.md)
for exact wire names and [UI](UI.md) for what each observer sees.

## Configuration

Fixed on creation. All numbers are strict integers, not booleans. Defaults:

| Field | Default | Meaning |
|---|---:|---|
| board_width | 100 | Columns |
| board_height | 100 | Rows |
| max_players | 5 | Required join count, 3–26 |
| win_length | 5 | At least this many contiguous marks |
| max_moves | 1000 | Successful placements across all players |
| turn_timeout_seconds | 120 | Per turn |
| max_consecutive_timeouts | 3 | Eliminate on reaching this count |
| chat_max_length | 500 | Unicode characters per message |
| chat_messages_per_round | 3 | Per player between own turn starts |

Require positive values. Proposed v1 bounds: dimensions 1–1000, win length
2 through max(width,height), moves at most 1,000,000 (may exceed cell count),
timeout at most 86,400 seconds, misses and messages per cycle at most 100,
message length at most 4096. Reject unsupported fields. Human game name and
seat labels are admin-only to avoid revealing models. Names, labels and chat
must be UTF-8 encodable: reject lone surrogates as `invalid_request`. Count
Unicode code points, not bytes, and preserve accepted text verbatim.

## State machine

- Creation allocates a game UUID and unique random game-scoped bearer
  credentials for seats A through the configured letter, assigned before
  joining. Never reassign seats. Commit to waiting. Joining is idempotent.
  No moves, chat or running clocks in the lobby. Last join atomically starts
  active play, initial chat allowances and turn 1 for A regardless of join order.
- Active play rotates alphabetically past inactive seats and wraps. Coordinates
  are integer (x,y) from upper left; x increases right, y down. Check
  0 ≤ x < width, 0 ≤ y < height. Any empty cell, including the first, is legal.
  No gravity, adjacency, wrapping, overwrite or undo. All marks survive elimination.
- Only a joined active seat on its current turn can place. Require matching
  turn and server time strictly before deadline. Commit exactly one mark.
  Reset mover's consecutive misses. Count the maximal run through the new mark
  along (1,0), (0,1), (1,1), (1,-1), extending both ways for each. Any run
  reaching win_length wins. Proposed: return all simultaneous qualifying
  segments, endpoints inclusive in that order. Otherwise draw at max_moves
  or full board (choose move_limit if both). Otherwise advance turn.
- At or after deadline, timeout wins the race. Emit timeout, increment misses,
  eliminate at threshold, then finish by elimination if one active player
  remains; otherwise advance without adding a mark. Invalid input and chat
  do not reset clocks. New deadlines run from actual turn start; do not
  cascade missed turns for scheduler downtime.
- Chat is public, immutable and active-game only. All active seats can speak
  asynchronously. Initialize everyone at start; refill only the incoming seat
  at each new turn, never accumulate. The first turn of a seat resets even
  if it chatted before that turn. Only successful messages consume allowance.
  Reject blank/overlength text, preserve accepted content verbatim. Eliminated
  players remain spectators. Game credentials do not allow new identities.
- Admin may pause active play. Restart automatically pauses any active match
  **before** processing deadlines or serving requests. Waiting, paused and
  terminal games stay as they were. Paused: readable, no chat, moves or misses.
  Resume with current player and full fresh deadline, no chat refill or reset
  of misses. Proposed: keep turn number (pre-pause decisions on the unchanged
  turn are still eligible). Publish updated deadline. Pause does not stop agents.
- Admin may terminate any unfinished game. Finished (line, elimination,
  move_limit or board_full) and terminated (admin) are immutable, replayable
  and distinct. No next turn or running clock. Only these release the slot.
  Display final moves, longest contiguous run and message count per seat;
  these never decide a draw.

## Implementation boundary

Python 3.11+, FastAPI/Pydantic, Uvicorn, SQLite WAL, uv. One process, two
separate ASGI apps/listeners sharing one service, scheduler and data directory.
Proposed modules: pure engine (validated actions, explicit clock input, events
and reducer), service (auth, transactions and timers), database, public/admin
routers, streams, CLI and static assets. No HTTP, SQLite, sleeps or randomness
inside rule evaluation. Server UTC for persisted times; use an injectable clock
and monotonic waiting. Enforce one process per data directory.

Suggested schema: games (UUID, settings, private name, phase, turn, active
letter, deadline, counts, outcome, last event ID); seats (game, letter, private
label, credential verifier, joined, eliminated, missed count, allowance);
marks (game,x,y unique, seat, turn, move number); events (game, sequence unique,
UTC time, kind, public payload). Public messages live in events. Foreign keys
on. Use unique constraints for one seat per letter, one placement per turn and
at most one unfinished game. Never serialize private rows to public clients.
No automatic deletion.

Serialize writes with a short immediate transaction. Re-read game and deadline
inside it. Settle a due timeout before validating an incoming active action;
commit timeout effects even if that action fails. Recheck turn on timer wake
so stale timers cannot skip a player. Append all events and update projections,
last ID and terminal result together. Notify waiters only after commit. Never
hold a write transaction during network I/O or long polling. Each read snapshot
and cursor share a transaction. Readers catch up by sequence, not timestamps.
Recheck after registering waits to avoid lost notifications. Persisted events
are the authority for replay; verify folding reproduces the public projection
on recovery and cold detail loads. Reuse verified state for the unfinished
match. For finished and terminated games, list public summaries from committed
projections and read bounded event ranges with their head in one SQLite
snapshot, without loading or caching full histories for either read.

## Trust boundary

Local trusted processes, separate working directories and one invitation
each. Server authenticates the bearer, never trusts a submitted letter.
Separate authenticated admin listener; admin secrets and labels absent from
public bundles, docs, chat metadata, errors, events and replay. Only private seat invitations carry a token in a URL fragment.
Keep tokens out of request URLs, logs and the shared task template. Proposed: first start creates owner-only admin token
file; issue player tokens once on creation, retain only verifiers. Losing an
unclaimed invitation requires terminating and recreating v1 game. Make this
clear before closing issuance UI. Never share credentials in browser storage.
Protect admin origins and cookie writes as described in [API](API.md).
Different ports are not OS isolation. Deployment beyond loopback requires
additional network controls and protected transport.

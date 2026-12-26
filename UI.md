# Polytoe browser experience

Two listeners, same visual grammar. HTML, CSS, vanilla JS modules and Canvas;
no build pipeline. [API](API.md) defines snapshots, historical events and
permissions. Spectators cannot make moves, chat or inspect private metadata.

**Status: implemented as specified** (gate 5). The pages and assets ship
inside the uv-built package and are served from a server-side whitelist. The
match page holds one replay state: the cursor is `null` while following the
live tail and an inclusive event index once replay is active, so "restart"
always seeks explicitly to the first event and the active-to-finished
transition sets the cursor to the terminal history end exactly once. The
headless-Chromium smoke test in `tests/browser_smoke.py` exercises every
screen above, including terminal replay and end-state parity.

## Screens

**Dashboard** shows the one unfinished game, if any, plus paginated finished
and terminated games. Public cards: game ID, phase, dimensions, joined/required,
turn, moves vs cap, result, watch/replay. No hints about seat models. Show
empty, loading, connection error and reconnect states. No active-game replay.

**Admin** requires authentication on its own listener. Add private names and
seat labels and create form for every setting in [design](DESIGN.md), with
defaults and field-specific validation. Show alphabetical order and private
labels before creation. Disable creation while a game is unfinished. On success
show a Copy invitation button per seat. Each message contains the shared
[instructions](README.md) and that seat’s private join URL. Preview only
the shared instructions. Warn before dismissing unsaved invitations.
Clear the fragment before joining via the player API. Never log secrets, persist them in web storage or
put them on spectator links. Show joined status; explain automatic start.
Offer pause, resume or confirmed terminate only for legal phases. No manual
start, rule editing or retroactive board changes. Show restart pause reason.

**Match** uses a flexible board area, compact status bar and roster/chat
rail, stacked or collapsible on narrow screens. Show game ID, dimensions,
win length, moves vs cap, turn, active letter, countdown and connection
state. Use timestamps to estimate remaining time; only server events change
turns. Freeze/replace countdown on pause and display outcome on completion.
Roster shows letters, color, join/active/eliminated status, placement and miss
counts and private labels only on admin. Never claim to know agent reasoning.

## Board interaction

- Fit board initially. Wheel/pinch around pointer, drag pan, double-click
  center, zoom buttons, fit board, fit occupied bounds (empty falls back to
  full), optional follow latest. Manual navigation disables follow.
- Clip rendering to viewport, account for device pixel ratio and resize.
  Use the same coordinate transforms for painting, hit testing and minimap.
  At overview show colored marks; add grid, letters and axis labels when
  legible. Stable per-letter palette shared with roster/chat. Provide text,
  shapes and accessible move list as alternatives to color.
- Clickable minimap always shows full occupied distribution and viewport
  rectangle. Clicking navigates, never plays. Inspect cell coordinates on
  hover/focus; occupied cells include seat, ordinal and timestamp. Selecting
  a player highlights its marks. Muted eliminated marks stay occupied.
- Brief pulse on live placement and persistent outline on latest mark. Respect
  reduced-motion preferences. Draw all winning segments through cell centers.
  On terminal show reason, winner if any and per-seat longest line, moves and
  message count. No tie-breaker scoring.
- Chat lists timestamp, letter and literal message. Never render HTML from
  players. Preserve scroll position when reading; offer jump to newest.
  Show joins, timeouts, eliminations and pauses as distinct system events.

## Synchronization and replay

Use ordered events from creation to build chat, move metadata and derived
state. Page to a consistent head, connect SSE after last applied ID, discard
duplicates, backfill gaps through REST before continuing. Snapshot coordinates
and counters can check the fold; never skip chat by assuming board includes it.
Reconnect without clearing view. Paused is live observation, not playback.

Only finished or terminated games get historical controls. Reuse the same
reducer and renderer offline against fetched history. Provide play/pause,
restart, back/forward by move and individual event, slider, speed and end.
Original timing or compressed idle gaps; proposed shortcuts Space, arrows,
Shift+arrows, Home/End outside form fields. Clicking a message or event seeks
to that cursor. Align board, roster, chat, counters and clock; hide all future
facts. No writes or new gameplay on replay. Validate end state against final
server snapshot. No integration with any agent's internal visualizer in v1.

// Match view: live SSE observation and terminal-only replay (UI.md).
// Chat is rendered with textContent only; replay hides all future facts and
// never writes.

import { getJSON, fetchHistory, GameStream } from "./api.js";
import { applyEvent, fold, isTerminal, seatLetters, parseTs } from "./fold.js";
import { BoardView, letterColor } from "./board.js";

const gameId = location.pathname.split("/").filter(Boolean).pop();
document.getElementById("game-id").textContent = gameId;

const els = {
  banner: document.getElementById("banner"),
  dims: document.getElementById("st-dims"),
  moves: document.getElementById("st-moves"),
  turn: document.getElementById("st-turn"),
  player: document.getElementById("st-player"),
  countdown: document.getElementById("st-countdown"),
  conn: document.getElementById("st-conn"),
  outcome: document.getElementById("outcome"),
  wrap: document.getElementById("board-wrap"),
  inspector: document.getElementById("inspector"),
  roster: document.getElementById("roster"),
  chat: document.getElementById("chat-log"),
  events: document.getElementById("event-log"),
  jump: document.getElementById("jump-newest"),
  replay: document.getElementById("replay-controls"),
  parity: document.getElementById("parity"),
};

const followBtn = document.getElementById("follow");
const board = new BoardView(document.getElementById("board"), document.getElementById("minimap"), {
  onInspect(x, y) { inspect(x, y); },
  onSelect() {},
  onFollowChange(on) { followBtn.setAttribute("aria-pressed", String(on)); },
});
board.onHover = (x, y) => inspect(x, y);
board.onViewChange = () => {
  const s = shown();
  if (s && s.config) renderStatus(s);
};

let live = null; // folded live state
let detail = null; // server snapshot for cross-checks
let stream = null;
let playing = false;
let playTimer = null;

// Single replay state, terminal-only. `cursor` is null while the page
// follows the live tail; once replay is active it is an inclusive integer
// index into live.events. There is no "-1 means live" ambiguity: restart
// from the beginning is an explicit seek to cursor 0.
const replay = { bound: false, cursor: null };

function banner(text, isError) {
  els.banner.hidden = !text;
  els.banner.textContent = text;
  els.banner.classList.toggle("error", Boolean(isError));
}

function shown() {
  return replay.cursor === null ? live : fold(live.events.slice(0, replay.cursor + 1));
}

function inspect(x, y) {
  const s = shown();
  if (!s || !s.config) return;
  const letter = s.marks[`${x},${y}`];
  if (!letter) {
    els.inspector.textContent = `Cell (${x}, ${y}) is empty.`;
    return;
  }
  const move = [...s.events].reverse().find((e) => e.type === "move" && e.x === x && e.y === y);
  const seat = s.seats[letter];
  els.inspector.textContent =
    `Cell (${x}, ${y}): seat ${letter}` +
    (move ? `, move #${move.move_count}, turn ${move.turn}, at ${move.at}` : "") +
    (seat && seat.eliminated ? " (eliminated)" : "");
}

function renderStatus(s) {
  const c = s.config;
  els.dims.textContent = `${c.board_width}×${c.board_height} board · win ${c.win_length}`;
  els.moves.textContent = `Moves ${s.moveCount}/${c.max_moves}`;
  els.turn.textContent = `Turn ${s.turn}`;
  els.player.textContent =
    s.phase === "active" && s.currentPlayer ? `Current: ${s.currentPlayer}`
    : s.phase === "paused" ? "Paused"
    : s.phase;
  if (s.phase === "active" && s.turnDeadline) {
    // Replay shows historical states: "now" is the replayed event's own
    // timestamp and the clock is frozen there, never Date.now().
    const now = replay.cursor === null ? Date.now() : parseTs(live.events[replay.cursor].at);
    const remain = Math.max(0, (parseTs(s.turnDeadline) - now) / 1000);
    els.countdown.textContent = `⏱ ${formatClock(remain)}`;
    els.countdown.dataset.frozen = String(replay.cursor !== null);
  } else if (s.phase === "paused") {
    els.countdown.textContent = "paused — countdown frozen";
    els.countdown.dataset.frozen = "true";
  } else if (isTerminal(s)) {
    els.countdown.textContent = "game over";
    els.countdown.dataset.frozen = "true";
  } else {
    els.countdown.textContent = "";
    els.countdown.dataset.frozen = "true";
  }
  els.outcome.hidden = !isTerminal(s);
  if (isTerminal(s) && s.outcome) {
    const o = s.outcome;
    els.outcome.textContent =
      (s.phase === "terminated" ? "Terminated by admin." : `Finished: ${o.reason}.`) +
      (o.winner ? ` Winner: ${o.winner}.` : " No winner.") +
      " Per-seat longest line, moves and messages are listed in the roster.";
  }
  els.wrap.dataset.phase = s.phase;
  els.wrap.dataset.marks = String(Object.keys(s.marks).length);
  els.wrap.dataset.zoom = String(Math.round(board.view.scale * 100) / 100);
}

function formatClock(seconds) {
  const m = Math.floor(seconds / 60), r = Math.floor(seconds % 60);
  return `${m}:${String(r).padStart(2, "0")}`;
}

function renderRoster(s) {
  const rows = seatLetters(s).map((letter) => {
    const seat = s.seats[letter];
    const status = !seat.joined ? "not joined" : seat.eliminated ? "eliminated" : "active";
    return { letter, seat, status };
  });
  const table = document.createElement("table");
  const head = document.createElement("tr");
  for (const h of ["Seat", "Status", "Moves", "Misses", "Longest", "Msgs"]) {
    const th = document.createElement("th");
    th.textContent = h;
    head.append(th);
  }
  table.append(head);
  for (const { letter, seat, status } of rows) {
    const tr = document.createElement("tr");
    if (board.selected === letter) tr.classList.add("selected");
    const sw = document.createElement("span");
    sw.className = "swatch";
    sw.style.background = letterColor(letter);
    const tdSeat = document.createElement("td");
    tdSeat.append(sw, document.createTextNode(letter));
    const cells = [status, seat.moves, seat.consecutiveTimeouts, seat.longestLine, seat.messages];
    tr.append(tdSeat, ...cells.map((v) => {
      const td = document.createElement("td");
      td.textContent = String(v);
      return td;
    }));
    tr.addEventListener("click", () => {
      board.selected = board.selected === letter ? null : letter;
      board.render();
      renderRoster(shown());
    });
    table.append(tr);
  }
  els.roster.replaceChildren(table);
}

const SYSTEM_TEXT = {
  game_started: () => "Game started.",
  player_joined: (e) => `Seat ${e.player} joined.`,
  turn_timeout: (e) => `Seat ${e.player} timed out (${e.consecutive_timeouts} consecutive).`,
  player_eliminated: (e) => `Seat ${e.player} was eliminated.`,
  game_paused: (e) => `Game paused (${e.reason}).`,
  game_resumed: (e) => `Game resumed; turn ${e.turn} continues.`,
  game_finished: (e) => `Game finished: ${e.reason}${e.winner ? `, winner ${e.winner}` : ""}.`,
  game_terminated: () => "Game terminated by admin.",
};

function renderChat(s) {
  const previousScrollTop = els.chat.scrollTop;
  const atBottom = previousScrollTop + els.chat.clientHeight >= els.chat.scrollHeight - 24;
  els.chat.replaceChildren();
  for (const event of s.events) {
    const div = document.createElement("div");
    if (event.type === "chat") {
      div.className = "msg clickable";
      const time = document.createElement("span");
      time.className = "time";
      time.textContent = event.at.slice(11, 19);
      const who = document.createElement("span");
      who.className = "who";
      who.textContent = `${event.player}: `;
      const body = document.createElement("span");
      body.textContent = event.message; // never HTML from players
      div.append(time, who, body);
    } else if (SYSTEM_TEXT[event.type]) {
      div.className = "sys";
      div.textContent = `${event.at.slice(11, 19)} — ${SYSTEM_TEXT[event.type](event)}`;
    } else {
      continue;
    }
    div.dataset.eventId = String(event.id);
    div.addEventListener("click", () => seekTo(event.id - 1));
    els.chat.append(div);
  }
  els.events.replaceChildren();
  for (const event of s.events) {
    const div = document.createElement("div");
    div.className = "ev clickable";
    // Text accessible move list: player letter and (x, y) as plain text.
    div.textContent = event.type === "move"
      ? `#${event.id} move · ${event.player} (${event.x}, ${event.y})`
      : `#${event.id} ${event.type}`;
    div.dataset.eventId = String(event.id);
    div.addEventListener("click", () => seekTo(event.id - 1));
    els.events.append(div);
  }
  if (atBottom || replay.cursor !== null) {
    els.chat.scrollTop = els.chat.scrollHeight;
  } else {
    els.chat.scrollTop = Math.min(previousScrollTop, els.chat.scrollHeight);
  }
  els.jump.hidden = atBottom || replay.cursor !== null;
}

function render(pulse = false) {
  const s = shown();
  if (!s || !s.config) return;
  // Pulse only on the live tail; replay seeks never pulse.
  board.setState(s, { pulse: pulse && replay.cursor === null });
  renderStatus(s);
  renderRoster(s);
  renderChat(s);
  updateReplayUI();
}

// ---------------------------------------------------------------- replay
function updateReplayUI() {
  const total = live ? live.events.length : 0;
  const pos = replay.cursor === null ? total - 1 : replay.cursor;
  document.getElementById("rp-slider").max = String(Math.max(0, total - 1));
  document.getElementById("rp-slider").value = String(Math.max(0, pos));
  document.getElementById("rp-pos").textContent = `event ${pos + 1}/${total}`;
  document.getElementById("rp-play").textContent = playing ? "Pause" : "Play";
}

function seekTo(index) {
  if (!live || !isTerminal(live)) return; // replay is terminal-only
  stopPlaying();
  replay.cursor = Math.max(0, Math.min(live.events.length - 1, index));
  render();
  checkParity();
}

function stepEvent(delta) {
  const total = live.events.length;
  const pos = replay.cursor === null ? total - 1 : replay.cursor;
  seekTo(pos + delta);
}

function stepMove(delta) {
  const total = live.events.length;
  const pos = replay.cursor === null ? total - 1 : replay.cursor;
  const moveIdx = live.events.map((e, i) => (e.type === "move" ? i : -1)).filter((i) => i >= 0);
  if (!moveIdx.length) return;
  // From any cursor (move, chat, turn or terminal event): next is the first
  // move index greater than pos, previous the last move index less than pos.
  const next = delta > 0
    ? moveIdx.find((i) => i > pos)
    : [...moveIdx].reverse().find((i) => i < pos);
  if (next === undefined) return; // already at the first/last move
  seekTo(next);
}

function stopPlaying() {
  playing = false;
  if (playTimer) clearTimeout(playTimer);
  playTimer = null;
}

function scheduleNext() {
  if (!playing) return;
  const total = live.events.length;
  const pos = replay.cursor === null ? total - 1 : replay.cursor;
  if (pos >= total - 1) { stopPlaying(); render(); checkParity(); return; }
  const timing = document.getElementById("rp-timing").value;
  const speed = Number(document.getElementById("rp-speed").value);
  const gapMs = parseTs(live.events[pos + 1].at) - parseTs(live.events[pos].at);
  const wait = timing === "original" ? gapMs / speed : Math.min(gapMs, 1500) / speed;
  playTimer = setTimeout(() => {
    replay.cursor = pos + 1;
    render();
    if (replay.cursor >= live.events.length - 1) { stopPlaying(); checkParity(); }
    else scheduleNext();
  }, Math.max(30, wait));
}

function checkParity() {
  if (!live || !detail || replay.cursor === null) return;
  if (replay.cursor < live.events.length - 1) { els.parity.textContent = ""; return; }
  const s = shown();
  const ok =
    s.phase === detail.status &&
    s.moveCount === detail.move_count &&
    JSON.stringify(s.outcome) === JSON.stringify(detail.result);
  els.parity.textContent = ok
    ? "End state matches the final server snapshot."
    : "End state differs from the server snapshot.";
  els.parity.dataset.ok = String(ok);
}

// Called exactly once per page, either from a cold load of a terminal game
// or from the live active->terminal transition in the stream callback. Binds
// the replay listeners once, moves the cursor to the terminal history end and
// stops the live stream safely. Later stream callbacks (there are none after
// terminal) must never rebind or overwrite the seek position.
async function onTerminalReached() {
  if (replay.bound) return;
  replay.bound = true;
  if (replay.cursor === null) replay.cursor = live.events.length - 1;
  if (stream) {
    stream.stop();
    stream = null;
  }
  bindReplay();
  render();
  // End-state parity is checked against the FINAL server snapshot, which may
  // differ from the snapshot taken at page load (UI.md).
  try {
    detail = await getJSON(`/api/game/${gameId}`);
  } catch { /* keep the load-time snapshot if the refetch fails */ }
  checkParity();
}

function bindReplay() {
  els.replay.hidden = false;
  const $ = (id) => document.getElementById(id);
  $("rp-play").addEventListener("click", () => {
    if (replay.cursor === null) replay.cursor = live.events.length - 1;
    if (playing) { stopPlaying(); render(); return; }
    if (replay.cursor >= live.events.length - 1) replay.cursor = 0; // play from end restarts
    playing = true;
    render();
    scheduleNext();
  });
  $("rp-restart").addEventListener("click", () => { stopPlaying(); seekTo(0); }); // restart from beginning
  $("rp-prev-event").addEventListener("click", () => stepEvent(-1));
  $("rp-next-event").addEventListener("click", () => stepEvent(1));
  $("rp-prev-move").addEventListener("click", () => stepMove(-1));
  $("rp-next-move").addEventListener("click", () => stepMove(1));
  $("rp-end").addEventListener("click", () => { stopPlaying(); seekTo(live.events.length - 1); });
  $("rp-slider").addEventListener("input", (e) => { stopPlaying(); seekTo(Number(e.target.value)); });
  document.addEventListener("keydown", (e) => {
    // Never hijack any focused interactive element (button, link, form field,
    // the board canvas, ...), not only form fields.
    if (e.target.closest("button, a, input, textarea, select, canvas, [contenteditable], [role='button']")) return;
    if (!live || !isTerminal(live)) return;
    if (e.code === "Space") { e.preventDefault(); $("rp-play").click(); }
    else if (e.key === "ArrowLeft" && e.shiftKey) stepMove(-1);
    else if (e.key === "ArrowRight" && e.shiftKey) stepMove(1);
    else if (e.key === "ArrowLeft") stepEvent(-1);
    else if (e.key === "ArrowRight") stepEvent(1);
    else if (e.key === "Home") { stopPlaying(); seekTo(0); }
    else if (e.key === "End") { stopPlaying(); seekTo(live.events.length - 1); }
  });
}

// ------------------------------------------------------------------ live
async function main() {
  try {
    detail = await getJSON(`/api/game/${gameId}`);
    const events = await fetchHistory("", gameId);
    live = fold(events);
  } catch (error) {
    banner(`Could not load the game: ${error.message}`, true);
    return;
  }
  render();
  board.fitBoard(); // fit board initially (UI.md)
  render();
  if (isTerminal(live)) {
    await onTerminalReached(); // cold load of a finished/terminated game replays
  } else {
    stream = new GameStream("", gameId, live.lastEventId, (events) => {
      for (const event of events) applyEvent(live, event); // shared fold step
      render(events.some((e) => e.type === "move")); // pulse on live placement
      if (isTerminal(live)) onTerminalReached(); // active -> terminal transition
    }, (status) => {
      els.conn.textContent = status === "live" ? "live" : status;
      els.conn.dataset.status = status;
      banner(
        status === "error" ? "Connection lost; reconnecting without clearing the view…" : "",
        status === "error",
      );
    });
    stream.start();
  }
  setInterval(() => { const s = shown(); if (s && s.config) renderStatus(s); }, 250);
}

document.getElementById("zoom-in").addEventListener("click", () => {
  const r = els.wrap.getBoundingClientRect();
  board.zoomAt(r.width / 2, r.height / 2, 1.4);
  render();
});
document.getElementById("zoom-out").addEventListener("click", () => {
  const r = els.wrap.getBoundingClientRect();
  board.zoomAt(r.width / 2, r.height / 2, 1 / 1.4);
  render();
});
document.getElementById("fit-board").addEventListener("click", () => { board.fitBoard(); render(); });
document.getElementById("fit-occupied").addEventListener("click", () => { board.fitOccupied(); render(); });
followBtn.addEventListener("click", () => {
  board.setFollow(!board.follow); // onFollowChange keeps aria-pressed in sync
  followBtn.setAttribute("aria-pressed", String(board.follow));
});
els.chat.addEventListener("scroll", () => {
  const atBottom = els.chat.scrollTop + els.chat.clientHeight >= els.chat.scrollHeight - 24;
  els.jump.hidden = atBottom || replay.cursor !== null;
});
els.jump.addEventListener("click", () => { els.chat.scrollTop = els.chat.scrollHeight; els.jump.hidden = true; });

// Debug/testing handle: exposes no credentials, only view state.
window.__polytoe = {
  get state() { return shown(); },
  get replayIndex() { return replay.cursor; },
  closeStream() { if (stream) stream.closeForTest(); },
  get streamStatus() { return els.conn.dataset.status || ""; },
  get following() { return board.follow; },
  // Opens an extra follow stream (used by tests to exercise gap backfill).
  openStream(cursor, onEvents, onStatus) {
    const s = new GameStream("", gameId, cursor, onEvents, onStatus);
    s.start();
    return s;
  },
};

main();

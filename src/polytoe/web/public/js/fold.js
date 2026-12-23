// Pure client-side fold of the committed Polytoe event stream (API.md).
// Mirrors src/polytoe/engine.py Game._apply exactly; no DOM, no network,
// so the same module drives the live view, terminal replay and tests.

export const PHASES = ["waiting", "active", "paused", "finished", "terminated"];

export function createState() {
  return {
    gameId: null,
    config: null,
    createdAt: null,
    phase: "waiting",
    turn: 0,
    currentPlayer: null,
    turnStartedAt: null,
    turnDeadline: null,
    moveCount: 0,
    outcome: null,
    lastEventId: 0,
    seats: {}, // letter -> {joined, eliminated, consecutiveTimeouts, moves, messages, chatRemaining, longestLine}
    marks: {}, // "x,y" -> letter
    events: [],
  };
}

function parseTs(text) {
  // RFC 3339 Z -> epoch milliseconds.
  return Date.parse(text);
}

export function applyEvent(state, event) {
  const kind = event.type;
  switch (kind) {
    case "game_created": {
      state.gameId = event.game_id;
      state.config = event.config;
      state.createdAt = event.at;
      const letters = [];
      for (let i = 0; i < event.config.max_players; i++) {
        letters.push(String.fromCharCode(65 + i));
      }
      state.seats = {};
      for (const letter of letters) {
        state.seats[letter] = {
          letter,
          joined: false,
          eliminated: false,
          consecutiveTimeouts: 0,
          moves: 0,
          messages: 0,
          chatRemaining: 0,
          longestLine: 0,
        };
      }
      break;
    }
    case "player_joined":
      state.seats[event.player].joined = true;
      break;
    case "game_started":
      state.phase = "active";
      for (const seat of Object.values(state.seats)) {
        seat.chatRemaining = state.config.chat_messages_per_round;
      }
      break;
    case "turn_started":
      state.turn = event.turn;
      state.currentPlayer = event.player;
      state.turnStartedAt = event.turn_started_at;
      state.turnDeadline = event.turn_deadline;
      state.seats[event.player].chatRemaining = state.config.chat_messages_per_round;
      break;
    case "move": {
      state.marks[`${event.x},${event.y}`] = event.player;
      state.moveCount = event.move_count;
      const seat = state.seats[event.player];
      seat.moves += 1;
      seat.consecutiveTimeouts = 0;
      seat.longestLine = Math.max(seat.longestLine, longestRunThrough(state, event.player, event.x, event.y));
      break;
    }
    case "chat": {
      const seat = state.seats[event.player];
      seat.messages += 1;
      seat.chatRemaining -= 1;
      break;
    }
    case "turn_timeout":
      state.seats[event.player].consecutiveTimeouts = event.consecutive_timeouts;
      break;
    case "player_eliminated":
      state.seats[event.player].eliminated = true;
      break;
    case "game_paused":
      state.phase = "paused";
      state.turnDeadline = null;
      state.pauseReason = event.reason;
      break;
    case "game_resumed":
      state.phase = "active";
      state.currentPlayer = event.player;
      state.turnStartedAt = event.turn_started_at;
      state.turnDeadline = event.turn_deadline;
      delete state.pauseReason;
      break;
    case "game_finished":
      state.phase = "finished";
      state.outcome = { reason: event.reason, winner: event.winner, lines: event.lines };
      state.turnDeadline = null;
      break;
    case "game_terminated":
      state.phase = "terminated";
      state.outcome = { reason: "admin", winner: null, lines: [] };
      state.turnDeadline = null;
      break;
    default:
      throw new Error(`unknown event type ${kind}`);
  }
  state.lastEventId = event.id;
  state.events.push(event);
  return state;
}

export function fold(events) {
  const state = createState();
  for (const event of events) applyEvent(state, event);
  return state;
}

const DIRECTIONS = [[1, 0], [0, 1], [1, 1], [1, -1]];

export function longestRunThrough(state, letter, x, y) {
  let best = 1;
  for (const [dx, dy] of DIRECTIONS) {
    let back = 0;
    while (state.marks[`${x - dx * (back + 1)},${y - dy * (back + 1)}`] === letter) back++;
    let fwd = 0;
    while (state.marks[`${x + dx * (fwd + 1)},${y + dy * (fwd + 1)}`] === letter) fwd++;
    best = Math.max(best, back + fwd + 1);
  }
  return best;
}

export function boardRows(state) {
  const { board_width: w, board_height: h } = state.config;
  const rows = [];
  for (let y = 0; y < h; y++) {
    let row = "";
    for (let x = 0; x < w; x++) {
      row += state.marks[`${x},${y}`] || ".";
    }
    rows.push(row);
  }
  return rows;
}

export function occupiedBounds(state) {
  const keys = Object.keys(state.marks);
  if (!keys.length) return null;
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const key of keys) {
    const [x, y] = key.split(",").map(Number);
    minX = Math.min(minX, x); maxX = Math.max(maxX, x);
    minY = Math.min(minY, y); maxY = Math.max(maxY, y);
  }
  return { minX, minY, maxX, maxY };
}

export function seatLetters(state) {
  return Object.keys(state.seats).sort();
}

export function isTerminal(state) {
  return state.phase === "finished" || state.phase === "terminated";
}

export { parseTs };

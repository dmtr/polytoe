// Admin live match view: authenticated REST backfill plus an authenticated
// fetch-based stream (EventSource cannot send the bearer). Reuses the public
// fold and board modules, which the admin app allowlists from public/*.
// The bearer is never stored here: every request goes through fetchAuthed,
// which adds the in-memory Authorization header for this admin origin only.

import { applyEvent, fold, isTerminal, seatLetters, parseTs } from "/static/js/fold.js";
import { BoardView, letterColor } from "/static/js/board.js";

const TERMINAL_TYPES = new Set(["game_finished", "game_terminated"]);

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export function createLiveView(els, fetchAuthed) {
  let gameId = null;
  let detail = null; // admin detail (private name/labels) for the current game
  let state = null; // shared fold state
  let cursor = 0;
  let board = null;
  let stopped = true;
  let runId = 0;
  let reader = null;

  async function authedJSON(path) {
    const response = await fetchAuthed(path);
    if (response.status === 401) throw new Error("invalid credential");
    if (!response.ok) throw new Error(`request failed (${response.status})`);
    return response.json();
  }

  function setConn(text) {
    els.conn.textContent = text;
    els.conn.dataset.status = text;
  }

  function apply(events) {
    const hadMove = events.some((e) => e.type === "move");
    for (const event of events) applyEvent(state, event);
    render(hadMove);
  }

  async function backfill(myRun) {
    // Ordered gap backfill through REST; has_more is never ignored.
    for (;;) {
      const page = await authedJSON(
        `/admin/api/game/${gameId}/events?after=${cursor}&timeout=0&limit=500`,
      );
      if (stopped || myRun !== runId) return;
      if (page.events.length) {
        cursor = page.events[page.events.length - 1].id;
        apply(page.events);
      } else {
        cursor = page.last_event_id;
      }
      if (!page.has_more) return;
    }
  }

  async function readStream(myRun) {
    const response = await fetchAuthed(`/admin/api/game/${gameId}/stream?after=${cursor}`);
    if (myRun !== runId || stopped) {
      if (response.body) await response.body.cancel().catch(() => {});
      return;
    }
    if (response.status === 401) throw new Error("invalid credential");
    if (!response.ok) throw new Error(`stream failed (${response.status})`);
    const myReader = response.body.getReader();
    reader = myReader;
    const decoder = new TextDecoder();
    let buffer = "";
    try {
      for (;;) {
        const { done, value } = await myReader.read();
        if (myRun !== runId || stopped) return;
        if (done) return; // server closed; the loop reconnects by cursor
        buffer += decoder.decode(value, { stream: true });
        let index;
        while ((index = buffer.indexOf("\n\n")) >= 0) {
          const frame = buffer.slice(0, index);
          buffer = buffer.slice(index + 2);
          const data = frame
            .split("\n")
            .filter((line) => line.startsWith("data:"))
            .map((line) => line.slice(5).trim())
            .join("");
          if (!data) continue; // heartbeat or comment
          const event = JSON.parse(data);
          if (event.id <= cursor) continue; // discard duplicates
          if (event.id > cursor + 1) return; // gap: let the loop backfill first
          cursor = event.id;
          apply([event]);
          if (TERMINAL_TYPES.has(event.type)) {
            setConn("done"); // terminal stops reconnects
            return;
          }
        }
      }
    } finally {
      if (reader === myReader) reader = null;
    }
  }

  async function run(myRun) {
    while (!stopped && myRun === runId) {
      try {
        await backfill(myRun);
        if (stopped || myRun !== runId) return;
        if (isTerminal(state)) {
          setConn("done");
          return;
        }
        setConn("live");
        await readStream(myRun);
        if (stopped || myRun !== runId) return;
        if (isTerminal(state)) {
          setConn("done");
          return;
        }
      } catch (error) {
        if (stopped || myRun !== runId) return;
        setConn(error.message === "invalid credential" ? "unauthorized" : "reconnecting");
        await sleep(1000);
      }
    }
  }

  function renderStatus() {
    const s = state;
    if (!s || !s.config) return;
    const c = s.config;
    let countdown = "";
    if (s.phase === "active" && s.turnDeadline) {
      const remain = Math.max(0, (parseTs(s.turnDeadline) - Date.now()) / 1000);
      countdown = ` · ⏱ ${Math.floor(remain / 60)}:${String(Math.floor(remain % 60)).padStart(2, "0")}`;
    } else if (s.phase === "paused") {
      countdown = " · paused";
    }
    els.status.textContent =
      `Game ${gameId} · ${s.phase} · turn ${s.turn}` +
      ` · ${s.moveCount}/${c.max_moves} moves` +
      (s.phase === "active" && s.currentPlayer ? ` · current ${s.currentPlayer}` : "") +
      countdown;
    els.status.dataset.phase = s.phase;
    els.status.dataset.marks = String(Object.keys(s.marks).length);
    els.outcome.hidden = !isTerminal(s);
    if (isTerminal(s) && s.outcome) {
      els.outcome.textContent = s.phase === "terminated"
        ? "Terminated by admin."
        : `Finished: ${s.outcome.reason}${s.outcome.winner ? `, winner ${s.outcome.winner}` : ""}.`;
    }
  }

  function renderRoster() {
    const s = state;
    if (!s || !s.config) return;
    const labels = (detail && detail.labels) || {};
    const table = document.createElement("table");
    const head = document.createElement("tr");
    for (const h of ["Seat", "Label (private)", "Status", "Moves", "Longest", "Msgs"]) {
      const th = document.createElement("th");
      th.textContent = h;
      head.append(th);
    }
    table.append(head);
    for (const letter of seatLetters(s)) {
      const seat = s.seats[letter];
      const status = !seat.joined ? "not joined" : seat.eliminated ? "eliminated" : "active";
      const tr = document.createElement("tr");
      const sw = document.createElement("span");
      sw.className = "swatch";
      sw.style.background = letterColor(letter);
      const tdSeat = document.createElement("td");
      tdSeat.append(sw, document.createTextNode(letter));
      const cells = [labels[letter] || "", status, seat.moves, seat.longestLine, seat.messages];
      tr.append(tdSeat, ...cells.map((v) => {
        const td = document.createElement("td");
        td.textContent = String(v);
        return td;
      }));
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

  function renderChat() {
    const s = state;
    if (!s) return;
    els.chat.replaceChildren();
    for (const event of s.events) {
      const div = document.createElement("div");
      if (event.type === "chat") {
        div.className = "msg";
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
      els.chat.append(div);
    }
    els.chat.scrollTop = els.chat.scrollHeight;
  }

  function inspect(x, y) {
    if (!state || !state.config) return;
    const letter = state.marks[`${x},${y}`];
    els.inspector.textContent = letter
      ? `Cell (${x}, ${y}): seat ${letter}`
      : `Cell (${x}, ${y}) is empty.`;
  }

  function render(pulse = false) {
    if (!state || !state.config) return;
    board.setState(state, { pulse });
    renderStatus();
    renderRoster();
    renderChat();
  }

  return {
    async start(nextGameId) {
      this.stop();
      gameId = nextGameId;
      const myRun = ++runId;
      stopped = false;
      try {
        detail = await authedJSON(`/admin/api/game/${gameId}`);
        if (stopped || myRun !== runId) return;
        const events = [];
        let after = 0;
        for (;;) {
          const page = await authedJSON(
            `/admin/api/game/${gameId}/events?after=${after}&timeout=0&limit=500`,
          );
          if (stopped || myRun !== runId) return;
          events.push(...page.events);
          after = page.last_event_id;
          if (!page.has_more) break;
        }
        state = fold(events);
        cursor = state.lastEventId;
      } catch (error) {
        if (stopped || myRun !== runId) return;
        setConn(error.message === "invalid credential" ? "unauthorized" : "error");
        state = null;
        cursor = 0;
        return;
      }
      if (stopped || myRun !== runId) return;
      // The board must be visible before measuring and fitting its viewport.
      els.panel.hidden = false;
      if (!board) {
        board = new BoardView(els.board, els.minimap, {
          onInspect(x, y) { inspect(x, y); },
        });
      }
      board.resize();
      board.setState(state);
      board.fitBoard();
      render();
      run(myRun);
    },
    stop() {
      stopped = true;
      runId += 1;
      if (reader) {
        reader.cancel().catch(() => {});
        reader = null;
      }
      els.panel.hidden = true;
      gameId = null;
      detail = null;
      state = null;
      cursor = 0;
    },
    get gameId() { return gameId; },
    get cursor() { return cursor; },
    get scale() { return board ? board.view.scale : 0; },
  };
}

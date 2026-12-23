// REST reads and the SSE follow loop with REST backfill (UI.md).
// Reconnects without clearing the view; deduplicates by cursor.

export async function getJSON(url) {
  const response = await fetch(url, { credentials: "omit" });
  if (!response.ok) {
    const error = new Error(`GET ${url} -> ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

export async function fetchHistory(base, gameId) {
  // Full committed history from cursor 0, drained page by page (API.md).
  const events = [];
  let after = 0;
  for (;;) {
    const page = await getJSON(
      `${base}/api/game/${gameId}/events?after=${after}&timeout=0&limit=500`,
    );
    events.push(...page.events);
    after = page.last_event_id;
    if (!page.has_more) return events;
  }
}

export async function fetchGamesPage(base, offset, limit = 20) {
  return getJSON(`${base}/api/games?offset=${offset}&limit=${limit}`);
}

// Follows committed events from `cursor`, calling onEvents(events, terminal).
// Backfills gaps through REST before reconnecting the stream; stops on
// terminal events or stop(). closeForTest() simulates a dropped connection.
export class GameStream {
  constructor(base, gameId, cursor, onEvents, onStatus) {
    this.base = base;
    this.gameId = gameId;
    this.cursor = cursor;
    this.onEvents = onEvents;
    this.onStatus = onStatus || (() => {});
    this.source = null;
    this.stopped = false;
    this.timer = null;
    this.terminal = false;
  }

  async backfill() {
    for (;;) {
      const page = await getJSON(
        `${this.base}/api/game/${this.gameId}/events?after=${this.cursor}&timeout=0&limit=500`,
      );
      if (page.events.length) {
        this.cursor = page.events[page.events.length - 1].id;
        this.onEvents(page.events);
        if (page.events.some((e) => e.type === "game_finished" || e.type === "game_terminated")) {
          this.terminal = true;
        }
      } else {
        this.cursor = page.last_event_id;
      }
      if (!page.has_more) return;
    }
  }

  // After a backfill: a terminal event stops reconnects for good, and a
  // stopped stream must never be reported live again.
  _afterBackfill() {
    if (this.terminal) {
      this.onStatus("done");
      this.stop();
      return;
    }
    if (this.stopped) return;
    this.onStatus("live");
    this.connect();
  }

  _scheduleRecover(delay) {
    this.timer = setTimeout(async () => {
      try {
        await this.backfill();
        this._afterBackfill();
      } catch {
        this.onStatus("error");
        if (!this.stopped && !this.terminal) {
          this.timer = setTimeout(() => this.recover(), 1500);
        }
      }
    }, delay);
  }

  connect() {
    if (this.stopped || this.terminal) return;
    if (this.source) {
      // Never leak a previous EventSource: close it before replacing.
      this.source.onerror = null;
      this.source.onmessage = null;
      this.source.onopen = null;
      this.source.close();
      this.source = null;
    }
    this.onStatus("connecting");
    const url = `${this.base}/api/game/${this.gameId}/stream?after=${this.cursor}`;
    const source = new EventSource(url);
    this.source = source;
    source.onopen = () => {
      if (this.source !== source) return; // stale callback
      this.onStatus("live");
    };
    source.onmessage = (message) => {
      if (this.source !== source) return; // stale callback cannot touch state
      const event = JSON.parse(message.data);
      if (event.id <= this.cursor) return; // discard duplicates
      if (event.id > this.cursor + 1) {
        // A gap means committed events were missed: never apply a jump as
        // contiguous. Close this source and backfill through REST first.
        this.source = null;
        source.onerror = null;
        source.onmessage = null;
        source.onopen = null;
        source.close();
        if (!this.stopped && !this.terminal) {
          this.onStatus("reconnecting");
          this._scheduleRecover(0);
        }
        return;
      }
      this.cursor = event.id;
      if (event.type === "game_finished" || event.type === "game_terminated") {
        this.terminal = true;
      }
      this.onEvents([event]);
      if (this.terminal) {
        this.onStatus("done");
        this.stop();
      }
    };
    source.onerror = () => {
      // Dropped connection: backfill the gap through REST, then follow again.
      // Guard the close: a stale source can error after this.source was nulled.
      if (this.source === source) {
        this.source = null;
        source.close();
      }
      if (this.stopped || this.terminal) return;
      this.onStatus("reconnecting");
      this._scheduleRecover(250);
    };
  }

  async recover() {
    try {
      await this.backfill();
      this._afterBackfill();
    } catch {
      this.onStatus("error");
      if (!this.stopped && !this.terminal) {
        this.timer = setTimeout(() => this.recover(), 1500);
      }
    }
  }

  start() {
    this.stopped = false;
    // recover() ends with connect(); do not connect a second time here, or a
    // leaked first EventSource would error later against a nulled this.source.
    this.recover();
  }

  closeForTest() {
    // Simulates a silent connection drop: the follow loop must recover via REST.
    if (this.source) {
      this.source.onerror = null;
      this.source.close();
      this.source = null;
    }
    this.onStatus("reconnecting");
    if (!this.stopped && !this.terminal) {
      this.timer = setTimeout(() => this.recover(), 250);
    }
  }

  stop() {
    this.stopped = true;
    if (this.timer) clearTimeout(this.timer);
    if (this.source) {
      this.source.close();
      this.source = null;
    }
  }
}

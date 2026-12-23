// Public dashboard: the one unfinished game plus paginated history (UI.md).

import { fetchGamesPage, getJSON } from "./api.js";

const PAGE = 20;
const banner = document.getElementById("banner");
const unfinished = document.getElementById("unfinished");
const finished = document.getElementById("finished");
const loadMore = document.getElementById("load-more");

function showBanner(text, isError) {
  banner.hidden = !text;
  banner.textContent = text;
  banner.classList.toggle("error", Boolean(isError));
}

function muted(text) {
  return Object.assign(document.createElement("p"), { className: "muted", textContent: text });
}

function card(game, action) {
  const a = document.createElement("a");
  a.className = "game-card";
  a.href = `/game/${game.game_id}`;
  const phase = document.createElement("span");
  phase.className = "phase";
  phase.textContent = game.status;
  const meta = document.createElement("span");
  meta.className = "meta";
  meta.textContent =
    ` · ${game.game_id} · ${game.config.board_width}×${game.config.board_height}` +
    ` · ${game.move_count}/${game.max_moves} moves · turn ${game.turn}` +
    ` · ${game.players_joined}/${game.max_players} joined` +
    ` · ${game.result ? game.result.reason : "unfinished"} · ${action}`;
  a.append(phase, meta);
  return a;
}

async function readPage(offset) {
  const page = await fetchGamesPage("", offset, PAGE);
  // /api/games intentionally returns only Summary. Fetch each public detail
  // for the card's dimensions and result without changing that API shape.
  const games = await Promise.all(
    page.games.map(async (game) => {
      const detail = await getJSON(`/api/game/${game.game_id}`);
      return { ...game, config: detail.config, result: detail.result };
    }),
  );
  return { ...page, games };
}

// Games accumulated from every page loaded so far; the periodic refresh
// reloads all of them instead of replacing the list with the first page.
let loaded = [];
let nextOffset = null;
let loading = false;

function renderLoaded() {
  const live = loaded.find((g) => !["finished", "terminated"].includes(g.status));
  const history = loaded.filter((g) => ["finished", "terminated"].includes(g.status));
  unfinished.replaceChildren(
    live
      ? card(live, live.status === "waiting" ? "waiting for players" : "watch live")
      : muted("No unfinished game."),
  );
  finished.replaceChildren();
  if (!history.length) finished.append(muted("No finished games yet."));
  for (const game of history) finished.append(card(game, "replay"));
  nextOffset === null ? (loadMore.hidden = true) : (loadMore.hidden = false);
  showBanner("", false);
}

async function load() {
  // Append the next page (initial load and "Load more").
  if (loading) return;
  loading = true;
  try {
    const page = await readPage(loaded.length);
    loaded.push(...page.games);
    nextOffset = page.next_offset;
    renderLoaded();
  } catch (error) {
    if (!loaded.length) {
      unfinished.replaceChildren(muted("No unfinished game."));
      finished.replaceChildren(muted("Could not load games."));
    }
    showBanner(`Connection problem (${error.message}). Retrying…`, true);
    setTimeout(load, 2000);
  } finally {
    loading = false;
  }
}

async function refresh() {
  // Periodic refresh: re-fetch every page already loaded so games brought in
  // with "Load more" survive the refresh.
  if (loading) return;
  loading = true;
  try {
    const want = Math.max(1, Math.ceil(loaded.length / PAGE));
    const games = [];
    let offset = 0;
    let next = null;
    let pages = 0;
    do {
      const page = await readPage(offset);
      games.push(...page.games);
      next = page.next_offset;
      offset += page.games.length;
      pages += 1;
    } while (next !== null && pages < want);
    loaded = games;
    nextOffset = next;
    renderLoaded();
  } catch (error) {
    showBanner(`Connection problem (${error.message}). Retrying…`, true);
    setTimeout(refresh, 2000);
  } finally {
    loading = false;
  }
}

loadMore.addEventListener("click", load);
load();
setInterval(() => { if (!loading) refresh(); }, 5000);

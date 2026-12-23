// Canvas board renderer: one transform shared by painting, hit testing and
// the minimap; device-pixel-ratio aware; clipped to the viewport (UI.md).

import { occupiedBounds, seatLetters } from "./fold.js";

export function letterColor(letter) {
  const hue = (letter.charCodeAt(0) * 47) % 360;
  return `hsl(${hue} 65% 42%)`;
}

function letterShape(index) {
  return ["circle", "square", "triangle", "diamond", "cross", "ring"][index % 6];
}

export class BoardView {
  constructor(canvas, minimap, opts = {}) {
    this.canvas = canvas;
    this.minimap = minimap;
    this.ctx = canvas.getContext("2d");
    this.mctx = minimap ? minimap.getContext("2d") : null;
    this.state = null; // folded state
    this.view = { scale: 1, tx: 0, ty: 0 }; // screen = board * scale + t
    this.onInspect = opts.onInspect || (() => {});
    this.onSelect = opts.onSelect || (() => {});
    this.onFollowChange = opts.onFollowChange || (() => {});
    this.selected = null;
    this.focusCell = null; // keyboard inspection cursor {x, y}
    this.follow = false;
    this.pulseUntil = 0;
    this.reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    // Canvas ignores CSS var() in fill/stroke styles, so resolve the palette
    // once from computed styles and always draw with concrete colors.
    const cs = getComputedStyle(document.documentElement);
    const pick = (name, fallback) => {
      const value = cs.getPropertyValue(name).trim();
      return value || fallback;
    };
    this.colors = {
      grid: pick("--grid", "#9aa4b2"),
      axis: pick("--axis", "#6b7280"),
      latest: pick("--latest", "#111827"),
      win: pick("--win", "#dc2626"),
      minimapBg: pick("--minimap-bg", "#eef1f5"),
      minimapRect: pick("--minimap-rect", "#111827"),
    };
    this._drag = null;
    this._pointers = new Map();
    this._pinch = null;
    this._bindPointer();
    this._bindKeyboard();
    this._resize = new ResizeObserver(() => this.resize());
    this._resize.observe(canvas.parentElement || canvas);
    this.resize();
  }

  setState(state, { pulse = false } = {}) {
    const prevCount = Object.keys(this.state ? this.state.marks : {}).length;
    this.state = state;
    if (pulse && Object.keys(state.marks).length > prevCount && !this.reducedMotion) {
      this.pulseUntil = performance.now() + 600;
      this._animate();
    }
    // Follow only re-fits; it is cleared exclusively by manual navigation.
    if (this.follow) this._fitOccupied();
    this.render();
  }

  _setFollow(on) {
    on = Boolean(on);
    if (this.follow === on) return;
    this.follow = on;
    this.onFollowChange(on);
  }

  resize() {
    for (const [canvas, ctx] of [[this.canvas, this.ctx], [this.minimap, this.mctx]]) {
      if (!canvas) continue;
      const dpr = window.devicePixelRatio || 1;
      const rect = canvas.getBoundingClientRect();
      canvas.width = Math.max(1, Math.round(rect.width * dpr));
      canvas.height = Math.max(1, Math.round(rect.height * dpr));
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    this.render();
  }

  boardSize() {
    const rect = this.canvas.getBoundingClientRect();
    return { w: rect.width, h: rect.height };
  }

  // screen px -> board cell coordinates (shared inverse transform).
  toBoard(sx, sy) {
    const { scale, tx, ty } = this.view;
    return { x: (sx - tx) / scale, y: (sy - ty) / scale };
  }

  toScreen(bx, by) {
    const { scale, tx, ty } = this.view;
    return { x: bx * scale + tx, y: by * scale + ty };
  }

  fitRect(minX, minY, maxX, maxY) {
    const { w, h } = this.boardSize();
    const bw = maxX - minX + 1, bh = maxY - minY + 1;
    const scale = Math.max(0.5, Math.min(w / (bw + 1), h / (bh + 1)));
    this.view = {
      scale,
      tx: (w - bw * scale) / 2 - minX * scale,
      ty: (h - bh * scale) / 2 - minY * scale,
    };
    this.render();
  }

  fitBoard() {
    if (!this.state) return;
    this._setFollow(false); // manual navigation disables follow
    const { board_width: w, board_height: h } = this.state.config;
    this.fitRect(0, 0, w - 1, h - 1);
  }

  fitOccupied() {
    this._setFollow(false); // manual navigation disables follow
    this._fitOccupied();
  }

  _fitOccupied() {
    if (!this.state) return;
    const b = occupiedBounds(this.state);
    const { board_width: w, board_height: h } = this.state.config;
    if (!b) return this.fitRect(0, 0, w - 1, h - 1);
    this.fitRect(b.minX, b.minY, b.maxX, b.maxY);
  }

  zoomAt(sx, sy, factor) {
    this._setFollow(false); // manual navigation disables follow
    const { scale, tx, ty } = this.view;
    const next = Math.min(200, Math.max(0.05, scale * factor));
    const k = next / scale;
    this.view = { scale: next, tx: sx - (sx - tx) * k, ty: sy - (sy - ty) * k };
    this.render();
  }

  centerOn(bx, by) {
    const { w, h } = this.boardSize();
    const { scale } = this.view;
    this.view.tx = w / 2 - bx * scale;
    this.view.ty = h / 2 - by * scale;
    this.render();
  }

  setFollow(on) {
    // Enabling follow re-fits without clearing it, so follow stays on and
    // the toggle's aria-pressed keeps tracking the real state.
    this._setFollow(on);
    if (on) this._fitOccupied();
  }

  _animate() {
    if (this.reducedMotion) return;
    if (performance.now() < this.pulseUntil) {
      this.render();
      requestAnimationFrame(() => this._animate());
    } else {
      this.render();
    }
  }

  _bindPointer() {
    const c = this.canvas;
    c.addEventListener("wheel", (e) => {
      e.preventDefault();
      const rect = c.getBoundingClientRect();
      this.zoomAt(e.clientX - rect.left, e.clientY - rect.top, e.deltaY < 0 ? 1.2 : 1 / 1.2);
    }, { passive: false });
    c.addEventListener("pointerdown", (e) => {
      this._pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      try { c.setPointerCapture(e.pointerId); } catch { /* already released */ }
      if (this._pointers.size === 2) {
        // Two pointers: pinch zoom around their midpoint; drag is suspended.
        const [a, b] = [...this._pointers.values()];
        this._drag = null;
        this._pinch = {
          d0: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)),
          scale0: this.view.scale,
        };
        return;
      }
      if (this._pointers.size === 1) {
        this._drag = { x: e.clientX, y: e.clientY, moved: false };
      }
    });
    c.addEventListener("pointermove", (e) => {
      const rect = c.getBoundingClientRect();
      if (this._pointers.has(e.pointerId)) {
        this._pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      }
      if (this._pinch && this._pointers.size >= 2) {
        const [a, b] = [...this._pointers.values()];
        const d = Math.max(1, Math.hypot(a.x - b.x, a.y - b.y));
        const mx = (a.x + b.x) / 2 - rect.left, my = (a.y + b.y) / 2 - rect.top;
        const next = Math.min(200, Math.max(0.05, this._pinch.scale0 * (d / this._pinch.d0)));
        // Same shared transform as wheel zoom: zoom around the pinch midpoint.
        const k = next / this.view.scale;
        this._setFollow(false);
        this.view = {
          scale: next,
          tx: mx - (mx - this.view.tx) * k,
          ty: my - (my - this.view.ty) * k,
        };
        this.render();
        return;
      }
      if (this._drag) {
        const dx = e.clientX - this._drag.x, dy = e.clientY - this._drag.y;
        if (Math.abs(dx) + Math.abs(dy) > 3) this._drag.moved = true;
        if (this._drag.moved) {
          this._setFollow(false); // manual pan disables follow
          this.view.tx += dx;
          this.view.ty += dy;
          this._drag.x = e.clientX;
          this._drag.y = e.clientY;
          this.render();
        }
        return;
      }
      if (this.state && this.onHover) {
        const p = this.toBoard(e.clientX - rect.left, e.clientY - rect.top);
        const x = Math.floor(p.x), y = Math.floor(p.y);
        const { board_width: w, board_height: h } = this.state.config;
        if (x >= 0 && x < w && y >= 0 && y < h) this.onHover(x, y);
      }
    });
    const release = (e) => {
      this._pointers.delete(e.pointerId);
      const wasPinch = this._pinch !== null;
      if (this._pointers.size < 2) this._pinch = null;
      const wasDrag = this._drag && this._drag.moved;
      if (this._pointers.size === 0) this._drag = null;
      if (wasDrag || wasPinch || this._pointers.size > 0) return;
      const rect = c.getBoundingClientRect();
      const p = this.toBoard(e.clientX - rect.left, e.clientY - rect.top);
      const x = Math.floor(p.x), y = Math.floor(p.y);
      const { board_width: w, board_height: h } = this.state ? this.state.config : { board_width: 0, board_height: 0 };
      if (x >= 0 && x < w && y >= 0 && y < h) this.onInspect(x, y);
    };
    c.addEventListener("pointerup", release);
    c.addEventListener("pointercancel", release);
    c.addEventListener("dblclick", (e) => {
      e.preventDefault();
      const rect = c.getBoundingClientRect();
      const p = this.toBoard(e.clientX - rect.left, e.clientY - rect.top);
      this._setFollow(false); // manual navigation disables follow
      this.centerOn(p.x + 0.5, p.y + 0.5);
    });
    if (this.minimap) {
      this.minimap.addEventListener("pointerdown", (e) => {
        if (!this.state) return;
        const rect = this.minimap.getBoundingClientRect();
        const fx = (e.clientX - rect.left) / rect.width;
        const fy = (e.clientY - rect.top) / rect.height;
        const { board_width: w, board_height: h } = this.state.config;
        this._setFollow(false); // minimap navigation disables follow
        this.centerOn(fx * w, fy * h); // clicking navigates, never plays
      });
    }
  }

  // Keyboard inspection: arrow keys move a focus cell, Enter/Space inspects.
  _bindKeyboard() {
    const c = this.canvas;
    c.addEventListener("keydown", (e) => {
      if (!this.state || !this.state.config) return;
      const { board_width: w, board_height: h } = this.state.config;
      const cell = this.focusCell || { x: Math.floor(w / 2), y: Math.floor(h / 2) };
      let x = cell.x, y = cell.y;
      if (e.key === "ArrowLeft") x = Math.max(0, x - 1);
      else if (e.key === "ArrowRight") x = Math.min(w - 1, x + 1);
      else if (e.key === "ArrowUp") y = Math.max(0, y - 1);
      else if (e.key === "ArrowDown") y = Math.min(h - 1, y + 1);
      else if (e.key === "Enter" || e.key === " ") {
        e.preventDefault(); // keep the page from scrolling; inspect the cell
        this.focusCell = { x: cell.x, y: cell.y };
        this.onInspect(cell.x, cell.y);
        this.render();
        return;
      } else return;
      e.preventDefault();
      this.focusCell = { x, y };
      this.onInspect(x, y);
      this.render();
    });
  }

  render() {
    if (!this.state) return;
    const { board_width: w, board_height: h } = this.state.config;
    const { w: cw, h: ch } = this.boardSize();
    const ctx = this.ctx;
    const { scale, tx, ty } = this.view;
    ctx.clearRect(0, 0, cw, ch);
    ctx.save();
    ctx.beginPath();
    ctx.rect(0, 0, cw, ch);
    ctx.clip();
    ctx.translate(tx, ty);
    ctx.scale(scale, scale);
    // Grid when legible.
    if (scale >= 12) {
      ctx.strokeStyle = this.colors.grid;
      ctx.lineWidth = 1 / scale;
      ctx.beginPath();
      for (let x = 0; x <= w; x++) { ctx.moveTo(x, 0); ctx.lineTo(x, h); }
      for (let y = 0; y <= h; y++) { ctx.moveTo(0, y); ctx.lineTo(w, y); }
      ctx.stroke();
      if (scale >= 22) {
        ctx.fillStyle = this.colors.axis;
        ctx.font = `${Math.min(0.5, 14 / scale)}px system-ui`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        for (let x = 0; x < w; x++) ctx.fillText(String(x), x + 0.5, -0.4);
        for (let y = 0; y < h; y++) ctx.fillText(String(y), -0.4, y + 0.5);
      }
    }
    // Marks: stable per-letter color plus shape and letter (not color alone).
    const letters = seatLetters(this.state);
    const cell = 1;
    for (const [key, letter] of Object.entries(this.state.marks)) {
      const [x, y] = key.split(",").map(Number);
      const eliminated = this.state.seats[letter] && this.state.seats[letter].eliminated;
      const color = letterColor(letter);
      ctx.save();
      ctx.globalAlpha = eliminated ? 0.35 : 1;
      ctx.translate(x + 0.5, y + 0.5);
      const r = 0.32;
      const shape = letterShape(letters.indexOf(letter));
      ctx.fillStyle = color;
      ctx.strokeStyle = color;
      ctx.lineWidth = 0.07;
      ctx.beginPath();
      if (shape === "circle") ctx.arc(0, 0, r, 0, Math.PI * 2);
      else if (shape === "square") ctx.rect(-r, -r, 2 * r, 2 * r);
      else if (shape === "diamond") { ctx.moveTo(0, -r); ctx.lineTo(r, 0); ctx.lineTo(0, r); ctx.lineTo(-r, 0); ctx.closePath(); }
      else if (shape === "triangle") { ctx.moveTo(0, -r); ctx.lineTo(r, r); ctx.lineTo(-r, r); ctx.closePath(); }
      else if (shape === "cross") {
        ctx.moveTo(-r, -r); ctx.lineTo(r, r); ctx.moveTo(r, -r); ctx.lineTo(-r, r);
        ctx.stroke();
      } else { // ring
        ctx.arc(0, 0, r, 0, Math.PI * 2);
        ctx.stroke();
      }
      if (shape !== "cross" && shape !== "ring") ctx.fill();
      if (scale >= 16) {
        ctx.fillStyle = eliminated ? "#374151" : "#ffffff";
        ctx.font = `bold ${Math.min(0.55, 18 / scale)}px system-ui`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(letter, 0, 0.03);
      }
      ctx.restore();
      if (this.selected === letter) {
        ctx.strokeStyle = "#111827";
        ctx.lineWidth = 0.06;
        ctx.strokeRect(x + 0.06, y + 0.06, cell - 0.12, cell - 0.12);
      }
    }
    // Latest mark: persistent outline; fresh placement pulses.
    const events = this.state.events;
    const lastMove = [...events].reverse().find((e) => e.type === "move");
    if (lastMove) {
      const pulsing = performance.now() < this.pulseUntil;
      ctx.strokeStyle = this.colors.latest;
      ctx.lineWidth = (pulsing ? 0.12 : 0.07);
      ctx.strokeRect(lastMove.x + 0.04, lastMove.y + 0.04, 0.92, 0.92);
    }
    // Keyboard focus cell outline.
    if (this.focusCell && this.canvas.matches(":focus")) {
      const { x, y } = this.focusCell;
      ctx.strokeStyle = this.colors.latest;
      ctx.lineWidth = 0.05;
      ctx.setLineDash([0.15, 0.1]);
      ctx.strokeRect(x + 0.03, y + 0.03, 0.94, 0.94);
      ctx.setLineDash([]);
    }
    // Winning segments through cell centers.
    if (this.state.outcome && this.state.outcome.lines) {
      ctx.strokeStyle = this.colors.win;
      ctx.lineWidth = 0.12;
      for (const line of this.state.outcome.lines) {
        const [sx, sy] = line.start, [ex, ey] = line.end;
        ctx.beginPath();
        ctx.moveTo(sx + 0.5, sy + 0.5);
        ctx.lineTo(ex + 0.5, ey + 0.5);
        ctx.stroke();
      }
    }
    ctx.restore();
    this._renderMinimap();
    if (this.onViewChange) this.onViewChange();
  }

  _renderMinimap() {
    if (!this.mctx || !this.state) return;
    const { board_width: w, board_height: h } = this.state.config;
    const rect = this.minimap.getBoundingClientRect();
    const mw = rect.width, mh = rect.height;
    const ctx = this.mctx;
    const dpr = window.devicePixelRatio || 1;
    // Reset the context fully so no previous mark color can tint the
    // background: every seat's marks must stay visible on the minimap.
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalAlpha = 1;
    ctx.clearRect(0, 0, this.minimap.width, this.minimap.height);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = this.colors.minimapBg;
    ctx.fillRect(0, 0, mw, mh);
    const sx = mw / w, sy = mh / h;
    for (const [key, letter] of Object.entries(this.state.marks)) {
      const [x, y] = key.split(",").map(Number);
      ctx.fillStyle = letterColor(letter);
      ctx.globalAlpha = this.state.seats[letter].eliminated ? 0.35 : 1;
      ctx.fillRect(x * sx, y * sy, Math.max(1, sx), Math.max(1, sy));
      ctx.globalAlpha = 1;
    }
    // Viewport rectangle from the same transform.
    const { scale, tx, ty } = this.view;
    const { w: cw, h: ch } = this.boardSize();
    const x0 = Math.max(0, -tx / scale), y0 = Math.max(0, -ty / scale);
    const x1 = Math.min(w, (cw - tx) / scale), y1 = Math.min(h, (ch - ty) / scale);
    ctx.strokeStyle = this.colors.minimapRect;
    ctx.lineWidth = 1.5;
    ctx.strokeRect(x0 * sx, y0 * sy, Math.max(0, (x1 - x0) * sx), Math.max(0, (y1 - y0) * sy));
  }
}

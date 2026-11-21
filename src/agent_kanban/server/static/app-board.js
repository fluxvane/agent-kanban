"use strict";
/* The board view: columns and cards, drag and drop, filter and search wiring. */

// ---------------------------------------------------------------- board
const colNodes = new Map();
const cardCache = new Map(); // id -> {node, key, u: updated_at, s: status}
// what the board showed at the last paint: a later paint of the same filters with new data is a live change
let paintedData = null;
let paintedScope = "";
const FLY_MAX = 8; // a bulk change (more cards than this) only highlights, it does not fly

function cardGhost(node, rect) {
  const g = node.cloneNode(true);
  for (const a of ["tabindex", "draggable", "role", "data-id"]) g.removeAttribute(a);
  g.setAttribute("aria-hidden", "true");
  g.classList.remove("card-enter", "card-flash", "dragging");
  g.classList.add("card-ghost");
  g.style.left = rect.left + "px";
  g.style.top = rect.top + "px";
  g.style.width = rect.width + "px";
  g.style.height = rect.height + "px";
  document.body.append(g);
  return g;
}
// `before`: id -> {rect, node, u, s} of every card on screen before this paint
function animateBoard(before, bumped) {
  const moved = [];
  for (const [id, c] of cardCache) {
    const node = c.node;
    if (!node.isConnected) continue;
    const was = before.get(id);
    if (!was) {
      flash(node, "card-enter");
      continue;
    }
    const r = node.getBoundingClientRect();
    const dx = was.rect.left - r.left;
    const dy = was.rect.top - r.top;
    if (was.s !== c.s && Math.hypot(dx, dy) > 8) moved.push({ node, was, dx, dy });
    else if (Math.abs(dy) > 2 && Math.abs(dx) < 2) node.animate([{ transform: `translateY(${dy}px)` }, { transform: "none" }], { duration: 260, easing: EASE_OUT });
    if (was.s !== c.s || was.u !== c.u) flash(node, "card-flash");
  }
  if (moved.length <= FLY_MAX) {
    for (const m of moved) {
      // the card itself is clipped by its column, so a copy flies across the board and the real one fades in
      const g = cardGhost(m.was.node, m.was.rect);
      const done = () => g.remove();
      g.animate([{ transform: "none" }, { transform: `translate(${-m.dx}px, ${-m.dy}px)` }], { duration: 420, easing: EASE_OUT }).finished.then(done, done);
      m.node.animate([{ opacity: 0 }, { opacity: 0, offset: 0.8 }, { opacity: 1 }], { duration: 460 });
    }
  }
  const gone = [...before].filter(([id]) => !cardCache.has(id));
  if (gone.length <= FLY_MAX) {
    for (const [, was] of gone) {
      const g = cardGhost(was.node, was.rect);
      const done = () => g.remove();
      g.animate([{ opacity: 1, transform: "none" }, { opacity: 0, transform: "translateY(8px) scale(.96)" }], { duration: 320, easing: "ease-in" }).finished.then(done, done);
    }
  }
  for (const n of bumped) flash(n, "bump", 500);
}

function validTargets(status) {
  // OWNER may move anywhere except paused (needs a time) and claimed (agents claim).
  return (meta ? meta.statuses : Object.keys(STATUS_LABEL)).filter((s) => s !== status && s !== "paused" && s !== "claimed");
}
function isStaleHolder(t) {
  const p = t.assignee && presence.get(t.assignee);
  return !!(p && p.level === "bad" && !CLOSED.has(t.status) && t.status !== "todo");
}

function leaseEl(t) {
  const w = el(
    "div",
    { class: "lease", "data-exp": t.lease_expires_at, "data-len": t.lease_secs || 1200 },
    el("div", { class: "lease-row" }, el("span", { text: "Lease" }), el("b", { class: "lease-left" })),
    el("div", { class: "lease-bar" }, el("div", { class: "lease-fill" }))
  );
  tickLease(w);
  return w;
}
function tickLease(w) {
  const left = +w.dataset.exp - now();
  const frac = Math.max(0, Math.min(1, left / (+w.dataset.len || 1200)));
  $(".lease-fill", w).style.width = (frac * 100).toFixed(1) + "%";
  $(".lease-left", w).textContent = left <= 0 ? "expired" : dur(left) + " left";
  w.dataset.level = left < 180 ? "bad" : frac < 0.4 ? "warn" : "ok";
}

function buildCard(t, showBoard) {
  const stale = isStaleHolder(t);
  const card = el("div", {
    class: "card" + (stale ? " stale" : ""),
    draggable: "true",
    tabindex: "0",
    role: "button",
    "data-id": t.id,
    "data-status": t.status,
    "aria-label": `#${t.id} ${t.title}, ${label(t.status)}`,
  });
  card.append(
    el(
      "div",
      { class: "card-top" },
      prio(t.priority),
      el("span", { class: "card-id", text: "#" + t.id }),
      showBoard ? el("span", { class: "card-board", text: t.board }) : null
    ),
    el("div", { class: "card-title", text: t.title })
  );
  const tags = el("div", { class: "card-tags" }, laneTag(t.lane));
  if (t.repo) tags.append(el("span", { class: "tag repo", text: t.repo }));
  card.append(tags);

  // one alert per card: an expired lease already says who holds it, the stale-holder line would repeat it
  if (t.stale) {
    const p = presence.get(t.assignee);
    const seen = stale && p ? ` (last seen ${ago(p.last_seen)})` : "";
    card.append(el("div", { class: "card-alert bad" }, icon("alert", "sm"), el("span", { text: `Lease expired, still held by ${t.assignee || "?"}${seen}` })));
  } else if (stale) {
    const p = presence.get(t.assignee);
    card.append(el("div", { class: "card-alert bad" }, icon("userx", "sm"), el("span", { text: `${t.assignee} stale · seen ${ago(p.last_seen)}` })));
  }
  if (t.status === "paused" && t.paused_until) {
    card.append(
      el(
        "div",
        { class: "card-alert warn" },
        icon("pause", "sm"),
        el("span", { class: "until", "data-until": t.paused_until, text: "Resumes in " + dur(t.paused_until - now()) }),
        t.resume_hint ? el("span", { text: "· " + t.resume_hint }) : null
      )
    );
  }
  if (t.reaped_at && t.status === "todo" && now() - t.reaped_at < 86400) {
    card.append(el("div", { class: "card-alert bad" }, icon("rotate", "sm"), el("span", { text: "Returned to queue " + ago(t.reaped_at) })));
  }
  if (LEASED.has(t.status) && t.lease_expires_at && !t.stale) card.append(leaseEl(t));

  const foot = el("div", { class: "card-foot" });
  if (t.assignee) {
    const p = presence.get(t.assignee);
    foot.append(el("span", { class: "who" }, avatar(t.assignee, p ? p.level : null), el("span", { text: t.assignee })));
  } else foot.append(el("span", { class: "who muted", text: "Unassigned" }));
  if ((t.links || []).length) foot.append(el("span", { class: "links", title: t.links.map((l) => l.label).join(", ") }, icon("link", "sm"), t.links.length));
  foot.append(el("span", { class: "when ago", "data-ts": t.updated_at, title: absTime(t.updated_at), text: ago(t.updated_at) }));
  card.append(foot);
  return card;
}

function syncChildren(parent, nodes) {
  // Reorder/insert with the fewest DOM moves so scroll positions survive refreshes.
  nodes.forEach((n, i) => {
    if (parent.children[i] !== n) parent.insertBefore(n, parent.children[i] || null);
  });
  while (parent.children.length > nodes.length) parent.lastElementChild.remove();
}

function makeCol(s) {
  const col = el(
    "div",
    { class: "col", "data-status": s },
    el("div", { class: "col-head" }, el("span", { class: "dot" }), el("span", { class: "col-name", text: label(s) }), el("span", { class: "col-count" })),
    el("div", { class: "cards" })
  );
  colNodes.set(s, col);
  return col;
}

function renderBoard() {
  if (!data) {
    setBusy($("#board"), true);
    // column-shaped placeholders until the first /api/board lands
    const sk = (meta ? meta.statuses : Object.keys(STATUS_LABEL)).filter((s) => !CLOSED.has(s));
    syncChildren(
      $("#board"),
      sk.map((s) =>
        el(
          "div",
          { class: "col sk-col", "data-status": s },
          el("div", { class: "col-head" }, el("span", { class: "dot" }), el("div", { class: "sk-line wide" })),
          el("div", { class: "cards" }, skEl("div", "card sk-card", [1, 0.6]), skEl("div", "card sk-card", [0.8, 1]), skEl("div", "card sk-card", [1]))
        )
      )
    );
    return;
  }
  setBusy($("#board"), false);
  const scope = [state.board, state.closed, state.lane, state.repo, state.assignee, state.q].join("|");
  const live = !!paintedData && paintedData !== data && paintedScope === scope && motionOK();
  const before = new Map();
  if (live) for (const [id, c] of cardCache) if (c.node.isConnected) before.set(id, { rect: c.node.getBoundingClientRect(), node: c.node, u: c.u, s: c.s });
  const bumped = [];
  const showBoard = state.board === "*";
  const by = {};
  for (const t of filteredTasks()) (by[t.status] = by[t.status] || []).push(t);
  const statuses = data.statuses.filter((s) => state.closed || !CLOSED.has(s));
  const seen = new Set();
  const cols = statuses.map((s) => {
    const col = colNodes.get(s) || makeCol(s);
    const ts = by[s] || [];
    const count = $(".col-count", col);
    if (live && count.textContent !== String(ts.length)) bumped.push(count);
    count.textContent = ts.length;
    const nodes = ts.map((t) => {
      seen.add(t.id);
      const p = t.assignee && presence.get(t.assignee);
      const key = [t.updated_at, showBoard, p ? p.level : "", t.links ? t.links.length : 0].join("|");
      let c = cardCache.get(t.id);
      if (!c || c.key !== key) {
        c = { node: buildCard(t, showBoard), key, u: t.updated_at, s: t.status };
        cardCache.set(t.id, c);
      }
      return c.node;
    });
    if (!nodes.length) nodes.push(el("div", { class: "col-empty", text: "No tasks" }));
    syncChildren($(".cards", col), nodes);
    return col;
  });
  syncChildren($("#board"), cols);
  for (const id of [...cardCache.keys()]) if (!seen.has(id)) cardCache.delete(id);
  if (live) animateBoard(before, bumped);
  paintedData = data;
  paintedScope = scope;
}

// drag & drop between columns
let drag = null;
const boardEl = $("#board");
boardEl.addEventListener("dragstart", (e) => {
  const card = e.target.closest(".card");
  if (!card) return;
  drag = { id: +card.dataset.id, from: card.dataset.status, card };
  e.dataTransfer.effectAllowed = "move";
  e.dataTransfer.setData("text/plain", String(drag.id));
  requestAnimationFrame(() => card.classList.add("dragging"));
  const ok = new Set(validTargets(drag.from));
  for (const col of $$(".col", boardEl)) col.classList.toggle("dim", col.dataset.status !== drag.from && !ok.has(col.dataset.status));
});
boardEl.addEventListener("dragend", () => {
  if (drag) drag.card.classList.remove("dragging");
  drag = null;
  for (const col of $$(".col", boardEl)) col.classList.remove("dim", "over");
});
boardEl.addEventListener("dragover", (e) => {
  const col = e.target.closest(".col");
  if (!col || !drag || !validTargets(drag.from).includes(col.dataset.status)) return;
  e.preventDefault();
  for (const c of $$(".col.over", boardEl)) if (c !== col) c.classList.remove("over");
  col.classList.add("over");
});
boardEl.addEventListener("dragleave", (e) => {
  const col = e.target.closest(".col");
  if (col && !col.contains(e.relatedTarget)) col.classList.remove("over");
});
boardEl.addEventListener("drop", async (e) => {
  const col = e.target.closest(".col");
  if (!col || !drag) return;
  e.preventDefault();
  const { id, from, card } = drag;
  const to = col.dataset.status;
  col.classList.remove("over");
  if (!validTargets(from).includes(to)) return;
  const wrap = $(".cards", col);
  const empty = $(".col-empty", wrap);
  if (empty) empty.remove();
  wrap.prepend(card); // optimistic
  try {
    await post("/api/update", { id, status: to });
    toast(`Moved #${id} to ${label(to)}`);
  } catch (err) {
    fail(err);
  }
  scheduleRefresh(0);
});
boardEl.addEventListener("click", (e) => {
  const card = e.target.closest(".card");
  if (card) openDrawer(+card.dataset.id);
});
boardEl.addEventListener("keydown", (e) => {
  const card = e.target.closest(".card");
  if (card && (e.key === "Enter" || e.key === " ")) {
    e.preventDefault();
    openDrawer(+card.dataset.id);
  }
});

// filter wiring
for (const [id, key] of [
  ["f-lane", "lane"],
  ["f-repo", "repo"],
  ["f-assignee", "assignee"],
]) {
  $("#" + id).addEventListener("change", (e) => {
    state[key] = e.target.value;
    writeURL();
    renderFilters();
    renderBoard();
  });
}
$("#f-closed").addEventListener("change", (e) => {
  state.closed = e.target.checked;
  writeURL();
  refresh().catch(fail);
});
$("#f-board").addEventListener("change", (e) => {
  if (e.target.value === MANAGE_BOARDS) {
    e.target.value = state.board; // the entry is an action, not a board
    return switchTab("boards");
  }
  selectBoard(e.target.value);
});
function selectBoard(name) {
  state.board = name;
  agentsData = null;
  metricsData = null;
  if (state.tab === "metrics") loadMetrics().then(render).catch(fail);
  cardCache.clear();
  writeURL();
  refresh().catch(fail);
}
let qTimer = null;
$("#f-q").addEventListener("input", (e) => {
  clearTimeout(qTimer);
  qTimer = setTimeout(() => {
    state.q = e.target.value.trim();
    qMatch = null;
    writeURL();
    if (state.tab !== "board") switchTab("board");
    renderFilters();
    renderBoard();
    // descriptions are not in the board payload: ask the server which tasks match
    loadQMatch()
      .then(() => {
        renderFilters();
        renderBoard();
      })
      .catch(() => {});
  }, 250);
});
$("#clear-filters").addEventListener("click", () => {
  Object.assign(state, { lane: "", repo: "", assignee: "", q: "" });
  $("#f-q").value = "";
  syncSearchOpen();
  writeURL();
  renderFilters();
  renderBoard();
});

"use strict";
/* The Dashboard tab: one board (or all of them) at a glance. What waits for somebody, where the work is, whether more
   comes in than goes out, what is due, who works on what, the releases, what was finished, and how fast work flows.
   Most of it is worked out here from what the page has loaded anyway (`data` of /api/board, `needs` of /api/needs-me,
   `roadmap.list`); /api/metrics and the first page of /api/history are fetched when the tab opens. */

const DASH_ROWS = 6; // lines per list; the tab behind the heading has the rest
const dash = { recent: null, table: false }; // the last finished tasks; whether the chart's table is open

function fmtDur(secs) {
  if (secs == null) return "—";
  const s = Math.round(secs);
  if (s < 90) return s + "s";
  const m = s / 60;
  if (m < 90) return (m >= 10 ? Math.round(m) : m.toFixed(1)) + "m";
  const h = m / 60;
  if (h < 48) return (h >= 10 ? Math.round(h) : h.toFixed(1)) + "h";
  return (h / 24).toFixed(1) + "d";
}

// Fresh on every open and every minute, not on every live change: it reads the history of the board.
async function loadDashboard() {
  const board = state.board;
  const [metrics, recent] = await Promise.all([api("/api/metrics?" + new URLSearchParams({ board })), api("/api/history?" + new URLSearchParams({ board, limit: DASH_ROWS }))]);
  if (board !== state.board) return; // another board was chosen meanwhile
  metricsData = metrics;
  dash.recent = recent.tasks;
}
function leaveDashboard() {
  metricsData = null;
  dash.recent = null;
}

// ---------------------------------------------------------------- figures
const isOpenTask = (t) => !CLOSED.has(t.status) && t.status !== BACKLOG; // the backlog is counted apart, as everywhere

function dashFigures(tasks) {
  const open = tasks.filter(isOpenTask);
  const until = addDays(today(), 7);
  const dated = tasks.filter((t) => t.due_date && !CLOSED.has(t.status));
  return {
    open: open.length,
    backlog: tasks.filter((t) => t.status === BACKLOG).length,
    running: open.filter((t) => LEASED.has(t.status)).length,
    review: open.filter((t) => t.status === "review").length,
    blocked: open.filter((t) => t.status === "blocked").length,
    overdue: dated.filter(isOverdue).length,
    soon: dated.filter((t) => t.due_date >= today() && t.due_date <= until).length,
  };
}

// What somebody should look at, the most pressing first: each task once, with every reason it is there for.
const DASH_REASONS = {
  human: ["Waits for you", "human"],
  decision: ["Your decision", "human"],
  overdue: ["Overdue", "bad"],
  blocked: ["Blocked", "bad"],
  stale: ["No sign of life", "warn"],
};
function dashAttention(tasks, waiting) {
  const found = new Map();
  const add = (t, why) => {
    if (!found.has(t.id)) found.set(t.id, { t, why: [] });
    const { why: known } = found.get(t.id);
    if (!known.includes(why)) known.push(why);
  };
  for (const t of waiting.human || []) add(t, "human");
  for (const t of waiting.owner_todo) add(t, "decision");
  for (const t of tasks.filter(isOverdue).sort((a, b) => a.due_date.localeCompare(b.due_date) || byUrgency(a, b))) add(t, "overdue");
  for (const t of waiting.blocked) add(t, "blocked");
  for (const t of [...waiting.reaped, ...waiting.stale_holders.flatMap((h) => h.tasks)]) add(t, "stale");
  return [...found.values()];
}

// Who holds open work, the most first. `free` is what waits in To do with nobody's name on it.
function dashPeople(tasks) {
  const by = new Map();
  let free = 0;
  for (const t of tasks.filter(isOpenTask)) {
    if (!t.assignee) {
      if (t.status === "todo") free += 1;
      continue;
    }
    const p = by.get(t.assignee) || { name: t.assignee, open: 0, running: 0, late: 0 };
    p.open += 1;
    if (LEASED.has(t.status)) p.running += 1;
    if (isOverdue(t)) p.late += 1;
    by.set(t.assignee, p);
  }
  return { free, people: [...by.values()].sort((a, b) => b.running - a.running || b.open - a.open || a.name.localeCompare(b.name)) };
}

// ---------------------------------------------------------------- parts
const dashTile = (key, n, text, sub, tone, tab) =>
  fk("dash-tile:" + key, el("button", { class: "stat dash-tile", type: "button", "data-tone": n ? tone : "", onclick: () => switchTab(tab) }, el("span", { class: "n", text: n === null ? "–" : usageNumber(n) }), el("span", { class: "l", text }), el("span", { class: "usage-sub", text: sub })));

// A card of the page. `more`: [text, tab], the way to the whole list.
function dashCard(key, title, hint, more, body, cls = "") {
  return el(
    "section",
    { class: "dash-card " + cls, "aria-label": title },
    el("div", { class: "dash-head" }, el("h2", { text: title }), hint ? el("span", { class: "hint", text: hint }) : null, more ? fk("dash-more:" + key, el("button", { class: "linkish", type: "button", text: more[0], onclick: () => switchTab(more[1]) })) : null),
    body
  );
}
const dashNone = (text) => el("p", { class: "dash-none", text });
const dashWait = () => el("div", { "aria-hidden": "true" }, skEl("div", "sk-row", [1, 0.8, 0.9]));
const dashList = (rows) => el("ul", { class: "dash-list" }, rows.map((r) => el("li", {}, r)));

function dashTask(key, t, ...right) {
  return fk(
    `dash:${key}:${t.id}`,
    el(
      "button",
      { class: "dash-row", type: "button", title: `Open #${t.id}: ${t.title}${state.board === "*" ? ` (${t.board})` : ""}`, onclick: () => openDrawer(t.id) },
      typeIcon(typeOf(t)),
      el("span", { class: "card-id", text: "#" + t.id }),
      el("span", { class: "dash-title", text: t.title }),
      ...right
    )
  );
}

function dashAttentionCard() {
  const more = ["Open the Inbox", "needs"];
  if (!needs) return dashCard("attention", "Needs attention", "", more, dashWait(), "wide");
  const items = dashAttention(data.tasks, needs);
  const tag = (why) => el("span", { class: "health", "data-tone": DASH_REASONS[why][1], text: DASH_REASONS[why][0] });
  const body = items.length
    ? dashList(items.slice(0, DASH_ROWS).map(({ t, why }) => dashTask("attention", t, state.board === "*" ? el("span", { class: "tag", text: t.board }) : null, ...why.map(tag))))
    : dashNone("Nothing is stuck, overdue or waiting for you.");
  return dashCard("attention", "Needs attention", items.length > DASH_ROWS ? `${DASH_ROWS} of ${items.length}` : "", more, body, "wide");
}

function dashStatusCard() {
  const count = new Map();
  for (const t of data.tasks) if (!CLOSED.has(t.status)) count.set(t.status, (count.get(t.status) || 0) + 1);
  const top = Math.max(1, ...count.values());
  const rows = (meta ? meta.statuses : Object.keys(STATUS_LABEL)).filter((s) => count.has(s));
  const row = (s) => {
    const fill = el("span", { "data-status": s });
    fill.style.width = (100 * count.get(s)) / top + "%"; // CSSOM: the CSP refuses a style attribute
    return el("li", {}, el("span", { text: label(s) }), el("span", { class: "dash-track" }, fill), el("b", { text: count.get(s) }));
  };
  return dashCard("status", "Where the work is", "open tasks by status", null, rows.length ? el("ul", { class: "dash-status" }, rows.map(row)) : dashNone("No open tasks."));
}

// Created and done, side by side for each day: when the first is taller for days, the pile grows.
function dashFlowCard() {
  const title = "Created and done";
  if (!metricsData) return dashCard("flow", title, "", null, dashWait(), "wide");
  const days = metricsData.throughput;
  const sum = (key) => days.reduce((n, r) => n + r[key], 0);
  const top = Math.max(1, ...days.flatMap((r) => [r.created, r.done]));
  const made = sum("created");
  const done = sum("done");
  const total = `${days.length} days: ${usageNumber(made)} created, ${usageNumber(done)} done` + (made === done ? "" : `, ${usageNumber(Math.abs(made - done))} ${made > done ? "more came in than were finished" : "more were finished than came in"}`);
  const readout = el("p", { class: "usage-read", text: total });
  const bar = (key, n) => {
    const b = el("span", { class: "usage-bar " + key + (n ? "" : " none") });
    b.style.height = (100 * n) / top + "%";
    return b;
  };
  const cols = days.map((r) => {
    const col = el("span", { class: "usage-col" }, bar("made", r.created), bar("done", r.done));
    col.addEventListener("pointerenter", () => (readout.textContent = `${usageDay(r.day, { weekday: "short", month: "short", day: "numeric" })}: ${r.created} created, ${r.done} done`));
    return col;
  });
  const plot = el("div", { class: "usage-plot dash-plot", role: "img", "aria-label": `Tasks created and done per day. ${total}.` }, el("span", { class: "usage-top", text: usageNumber(top) }), cols);
  plot.addEventListener("pointerleave", () => (readout.textContent = total));
  const cell = (text) => el("td", { class: "num", text });
  const head = [["Day"], ["Created", "num"], ["Done", "num"]].map(([text, cls]) => el("th", { scope: "col", class: cls || "", text }));
  const table = el("details", { class: "usage-numbers", open: dash.table }, fk("dash-table", el("summary", { text: "Show as a table" })), el("table", { class: "usage-table" }, el("thead", {}, el("tr", {}, head)), el("tbody", {}, [...days].reverse().map((r) => el("tr", {}, el("td", { text: r.day }), cell(r.created), cell(r.done))))));
  table.addEventListener("toggle", () => (dash.table = table.open)); // a live update must not fold it
  const legend = el("ul", { class: "dash-legend" }, el("li", {}, el("span", { class: "dash-key made" }), "Created"), el("li", {}, el("span", { class: "dash-key done" }), "Done"));
  const ends = [days[0], days[Math.floor(days.length / 2)], days[days.length - 1]];
  const axis = el("div", { class: "usage-axis", "aria-hidden": "true" }, ends.map((r) => el("span", { text: usageDay(r.day) })));
  return dashCard("flow", title, `last ${days.length} days`, null, el("div", {}, el("div", { class: "dash-over" }, readout, legend), plot, axis, table), "wide");
}

function dashDueCard() {
  const until = addDays(today(), 7);
  const due = data.tasks.filter((t) => t.due_date && !CLOSED.has(t.status) && t.due_date >= today() && t.due_date <= until).sort((a, b) => a.due_date.localeCompare(b.due_date) || byUrgency(a, b));
  const when = (t) => (t.due_date === today() ? "Today" : t.due_date === addDays(today(), 1) ? "Tomorrow" : shortDay(t.due_date));
  const undated = data.tasks.filter((t) => isOpenTask(t) && !t.due_date).length;
  const body = due.length ? dashList(due.slice(0, DASH_ROWS).map((t) => dashTask("due", t, el("span", { class: "dash-when", text: when(t) })))) : dashNone(undated ? `Nothing is due. ${plural(undated, "open task")} without a deadline.` : "Nothing is due.");
  return dashCard("due", "Due in 7 days", due.length > DASH_ROWS ? `${DASH_ROWS} of ${due.length}` : "", ["Calendar", "calendar"], body);
}

function dashPeopleCard() {
  const { free, people } = dashPeople(data.tasks);
  const row = (p) => {
    const at = presence.get(p.name);
    const bits = [`${p.running} running`, `${p.open} open`, p.late ? `${p.late} overdue` : ""].filter(Boolean).join(" · ");
    return el("div", { class: "dash-row still" }, avatar(p.name, at && at.level), el("span", { class: "dash-title", text: p.name }), el("span", { class: "dash-when", text: bits }));
  };
  const note = free ? el("p", { class: "dash-foot", text: `${plural(free, "task")} in To do ${free === 1 ? "has" : "have"} nobody on ${free === 1 ? "it" : "them"} yet.` }) : null;
  const body = el("div", {}, people.length ? dashList(people.slice(0, DASH_ROWS).map(row)) : dashNone("Nobody holds a task."), note);
  return dashCard("people", "Who works on what", people.length > DASH_ROWS ? `${DASH_ROWS} of ${people.length}` : "", ["Agents", "agents"], body);
}

function dashReleasesCard() {
  const more = ["Roadmap", "roadmap"];
  if (!roadmap.list) return dashCard("releases", "Releases", "", more, roadmap.error ? dashNone(roadmap.error) : dashWait());
  const open = roadmap.list.filter(plannable);
  const row = (r) =>
    fk(
      "dash-release:" + releaseKey(r),
      el(
        "button",
        { class: "dash-release", type: "button", onclick: () => switchTab("roadmap") },
        el("span", { class: "dash-over" }, el("b", { text: r.name }), state.board === "*" ? el("span", { class: "tag", text: r.board }) : null, r.late ? el("span", { class: "health", "data-tone": "bad", text: "Late" }) : null, el("span", { class: "dash-when", text: releaseWhen(r) })),
        r.progress.total ? progressBar(r.progress) : el("span", { class: "dash-when", text: "No cards yet" })
      )
    );
  return dashCard("releases", "Releases", open.length > 4 ? `4 of ${open.length}` : "", more, open.length ? dashList(open.slice(0, 4).map(row)) : dashNone("No release is planned."));
}

function dashRecentCard() {
  const more = ["History", "history"];
  if (!dash.recent) return dashCard("recent", "Finished last", "", more, dashWait());
  const row = (t) => dashTask("recent", t, t.status === "cancelled" ? statusPill(t.status) : null, el("span", { class: "dash-when", text: ago(t.closed_at || t.updated_at) }));
  return dashCard("recent", "Finished last", "", more, dash.recent.length ? dashList(dash.recent.map(row)) : dashNone("Nothing was finished yet."));
}

// How fast work flows and what holds it up.
function dashSpeedCard() {
  const title = "Speed";
  if (!metricsData) return dashCard("speed", title, "", null, dashWait(), "full");
  const { cycle_secs: cyc, review_secs: rev, in_review: waiting, reaps, pauses } = metricsData;
  const figure = (n, text) => el("div", {}, el("b", { text: n }), el("span", { text }));
  const names = (counts) => Object.entries(counts).sort((a, b) => b[1] - a[1]).slice(0, 3).map(([name, n]) => `${name} ${n}`).join(", ");
  const total = (counts) => Object.values(counts).reduce((a, b) => a + b, 0);
  return dashCard(
    "speed",
    title,
    "",
    null,
    el(
      "div",
      { class: "dash-speed" },
      figure(fmtDur(cyc.median), `from claimed to done: the middle of ${plural(cyc.count, "task")} in 30 days`),
      figure(fmtDur(cyc.avg), "from claimed to done on average, 30 days"),
      figure(fmtDur(rev.avg), `in review on average, ${waiting} there now`),
      figure(total(reaps), total(reaps) ? `leases ran out in 30 days: ${names(reaps)}` : "leases ran out in 30 days"),
      figure(total(pauses), total(pauses) ? `pauses at a rate limit so far: ${names(pauses)}` : "pauses at a rate limit")
    ),
    "full"
  );
}

// ---------------------------------------------------------------- page
function renderDashboard() {
  const v = $("#view-dashboard");
  setBusy(v, !data);
  const where = state.board === "*" ? "All boards" : state.board;
  const head = el("div", { class: "page-head" }, el("div", {}, el("h1", { text: "Dashboard" }), el("p", { text: `${where} at a glance.` })));
  if (!data) {
    // stat tiles + card placeholders until the board lands
    v.replaceChildren(el("div", { class: "page dash" }, head, el("div", { class: "stat-row" }, ...Array.from({ length: 6 }, () => skEl("div", "stat sk-stat", [1.4, 0.8]))), el("div", { class: "dash-grid" }, el("div", { class: "dash-card wide" }, dashWait()), el("div", { class: "dash-card" }, dashWait()))));
    return;
  }
  const f = dashFigures(data.tasks);
  const days = metricsData ? metricsData.throughput.map((r) => r.done) : null;
  const total = (xs) => xs.reduce((a, b) => a + b, 0);
  const done = days ? total(days.slice(-7)) : null;
  const tiles = [
    dashTile("open", f.open, "Open", `${usageNumber(f.backlog)} more in the backlog`, "", "board"),
    dashTile("running", f.running, "Running", `${f.review} in review`, "", "board"),
    dashTile("needs", needs ? needs.total : null, "Needs you", "in the Inbox", "human", "needs"),
    dashTile("blocked", f.blocked, "Blocked", f.blocked ? "see why in the Inbox" : "nothing is stuck", "bad", "needs"),
    dashTile("overdue", f.overdue, "Overdue", `${f.soon} due in 7 days`, "bad", "calendar"),
    dashTile("done", done, "Done, 7 days", days ? usageChange(done, total(days.slice(-14, -7)), 7) : "", "", "history"),
  ];
  keepFocus(v, () =>
    v.replaceChildren(
      el("div", { class: "page dash" }, head, el("div", { class: "stat-row dash-tiles" }, tiles), el("div", { class: "dash-grid" }, dashAttentionCard(), dashStatusCard(), dashFlowCard(), dashDueCard(), dashPeopleCard(), dashReleasesCard(), dashRecentCard(), dashSpeedCard()))
    )
  );
}

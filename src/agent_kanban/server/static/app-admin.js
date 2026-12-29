"use strict";
/* The Admin page, for the super admin: how many people use the server, how active they are, and one line per person.
   It never shows what is on a board. Backend: GET /api/admin/usage (core/usage.py). */

const isSuperAdmin = () => !!(auth.me && auth.me.super_admin);
let usageData = null; // the last answer
let usageError = "";
let usageShown = null; // the answer and error on the page: a live update of the boards must not rebuild it
const usageList = { q: "", show: "all", page: 0 }; // the filter over the list of people, and the page shown
const USAGE_PAGE = 20; // people on one page

// filter -> [label, which people]. `recent` is the first day that still counts as active.
const USAGE_SHOW = {
  all: ["All", () => true],
  active: ["Active, 7 days", (u, recent) => !u.status && !!u.last_active && u.last_active >= recent],
  quiet: ["Quiet", (u, recent) => !u.status && !(u.last_active && u.last_active >= recent)],
  invited: ["Invited", (u) => u.status === "invited"],
};

// Days are calendar days in UTC ("2026-03-10"): no time zone may move them.
const usageDay = (day, opts = { month: "short", day: "numeric" }) => new Date(day + "T00:00:00Z").toLocaleDateString("en", { ...opts, timeZone: "UTC" });
const usageDaysAgo = (day, today) => Math.round((Date.parse(today + "T00:00:00Z") - Date.parse(day + "T00:00:00Z")) / 864e5);
const usageNumber = (n) => Number(n).toLocaleString("en");
function usageWhen(day, today) {
  if (!day) return "Never";
  const ago = usageDaysAgo(day, today);
  if (ago <= 0) return "Today";
  if (ago === 1) return "Yesterday";
  return ago < 30 ? `${ago} days ago` : usageDay(day, { month: "short", day: "numeric", year: "numeric" });
}

async function loadUsage() {
  try {
    usageData = await api("/api/admin/usage");
    usageError = "";
  } catch (e) {
    usageError = e.message || e.error || "Could not load the numbers";
  }
  if (state.tab === "admin") renderAdmin();
}

function usagePeople(d) {
  const q = usageList.q.trim().toLowerCase();
  const recent = new Date(Date.parse(d.today + "T00:00:00Z") - 6 * 864e5).toISOString().slice(0, 10);
  return d.users.filter((u) => USAGE_SHOW[usageList.show][1](u, recent) && (!q || `${u.name} ${u.email}`.toLowerCase().includes(q)));
}

// "3 more than the 7 days before": said in words, so it does not hang on a colour
function usageChange(now, before, days) {
  if (now === before) return `same as the ${days} days before`;
  return `${usageNumber(Math.abs(now - before))} ${now > before ? "more" : "fewer"} than the ${days} days before`;
}

const usageTile = (n, label, sub = "") =>
  el("div", { class: "stat" + (n ? "" : " zero") }, el("span", { class: "n", text: usageNumber(n) }), el("span", { class: "l", text: label }), sub ? el("span", { class: "usage-sub", text: sub }) : null);

// Active people per day: one series, so columns in one colour. The line above follows the pointer; the same numbers
// are in a table below.
function usageChart(d) {
  const top = Math.max(1, ...d.daily.map((r) => r.active));
  const said = (r) => `${usageDay(r.day, { weekday: "short", month: "short", day: "numeric" })}: ${usageNumber(r.active)} active`;
  const last = d.daily[d.daily.length - 1];
  const readout = el("p", { class: "usage-read", text: said(last) });
  const cols = d.daily.map((r) => {
    const bar = el("span", { class: "usage-bar" + (r.active ? "" : " none") });
    bar.style.height = (r.active / top) * 100 + "%"; // CSSOM: the CSP refuses a style attribute
    const col = el("span", { class: "usage-col" }, bar);
    col.addEventListener("pointerenter", () => (readout.textContent = said(r)));
    return col;
  });
  const plot = el("div", { class: "usage-plot", role: "img", "aria-label": `Active people per day, the last ${d.daily.length} days. ${said(last)}. The most on one day: ${top}.` }, el("span", { class: "usage-top", text: usageNumber(top) }), cols);
  plot.addEventListener("pointerleave", () => (readout.textContent = said(last)));
  const mid = d.daily[Math.floor(d.daily.length / 2)];
  const table = el(
    "details",
    { class: "usage-numbers" },
    el("summary", { text: "Show as a table" }),
    el("div", { class: "usage-scroll" }, el("table", { class: "usage-table" }, el("thead", {}, el("tr", {}, el("th", { scope: "col", text: "Day (UTC)" }), el("th", { scope: "col", class: "num", text: "Active people" }))), el("tbody", {}, [...d.daily].reverse().map((r) => el("tr", {}, el("td", { text: r.day }), el("td", { class: "num", text: usageNumber(r.active) }))))))
  );
  return el("div", { class: "usage-chart" }, readout, plot, el("div", { class: "usage-axis", "aria-hidden": "true" }, [d.daily[0], mid, last].map((r) => el("span", { text: usageDay(r.day) }))), table);
}

function usageRow(u, today) {
  const label = u.name || u.email || `user #${u.id}`;
  return el(
    "tr",
    {},
    el("td", {}, el("div", { class: "usage-who" }, avatar(label), el("div", {}, el("span", { class: "member-name", text: label }), u.name && u.email ? el("span", { class: "muted", text: u.email }) : null), u.status ? el("span", { class: "tag", text: u.status }) : null)),
    el("td", {}, usageAi(u, label)),
    el("td", { text: usageWhen(u.last_active, today), title: u.last_active ? `${u.last_active} (UTC)` : "" }),
    el("td", { text: new Date(u.joined_at * 1000).toLocaleDateString("en", { month: "short", day: "numeric", year: "numeric" }) }),
    el("td", { class: "num", text: usageNumber(u.boards) }),
    el("td", { class: "num", text: usageNumber(u.open_tasks) }),
    el("td", { text: u.agents ? "In use" : "—" })
  );
}

function usageAi(u, label) {
  const box = el("input", { type: "checkbox", "aria-label": `AI for tasks: ${label}` });
  const said = el("span", { "aria-hidden": "true" });
  const show = () => (said.textContent = box.checked ? "Allowed" : "Off");
  box.checked = u.ai_access;
  show();
  box.addEventListener("change", async () => {
    show();
    box.disabled = true;
    try {
      u.ai_access = (await post("/api/admin/ai-access", { user_id: u.id, enabled: box.checked })).ai_access;
      if (u.id === (auth.me.user && auth.me.user.id)) await loadMeta(); // Smart create shows or hides at once
    } catch (e) {
      box.checked = u.ai_access;
      show();
      usageError = e.message || e.error || "Could not change the AI help";
      renderAdmin();
    }
    box.disabled = false;
  });
  return el("label", { class: "toggle" }, box, el("span", { class: "toggle-track" }), said);
}

function usageUsers(d) {
  const body = el("tbody");
  const count = el("span", { class: "hint", role: "status" });
  const head = [["Person"], ["AI for tasks"], ["Last active"], ["Joined"], ["Boards", "num"], ["Open tasks", "num"], ["Agents, 30 days"]];
  const range = el("span", { role: "status" });
  const turn = (by) => ((usageList.page += by), paint());
  const prev = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Prev", onclick: () => turn(-1) });
  const next = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Next", onclick: () => turn(1) });
  const pager = el("div", { class: "history-pager" }, range, prev, next);
  const paint = () => {
    const rows = usagePeople(d);
    const pages = Math.max(1, Math.ceil(rows.length / USAGE_PAGE));
    usageList.page = Math.min(Math.max(usageList.page, 0), pages - 1); // a refresh may have left fewer pages
    const from = usageList.page * USAGE_PAGE;
    const shown = rows.slice(from, from + USAGE_PAGE);
    body.replaceChildren(...(rows.length ? shown.map((u) => usageRow(u, d.today)) : [el("tr", {}, el("td", { colspan: head.length, class: "usage-none", text: "Nobody matches." }))]));
    count.textContent = d.users.length < d.users_total ? `${rows.length} of the ${d.users.length} most recently active; ${usageNumber(d.users_total)} in all` : `${rows.length} of ${d.users_total}`;
    pager.hidden = pages === 1;
    range.textContent = `${from + 1}\u2013${from + shown.length} of ${usageNumber(rows.length)}`;
    prev.disabled = usageList.page === 0;
    next.disabled = usageList.page === pages - 1;
    for (const b of buttons) b.setAttribute("aria-pressed", String(b.dataset.show === usageList.show));
  };
  const buttons = Object.entries(USAGE_SHOW).map(([key, [text]]) => {
    const b = el("button", { type: "button", text, onclick: () => ((usageList.show = key), (usageList.page = 0), paint()) });
    b.dataset.show = key;
    return b;
  });
  const seg = el("div", { class: "seg", role: "group", "aria-label": "Which people" }, buttons);
  const search = el("input", { class: "input", type: "search", placeholder: "Name or email", "aria-label": "Find a person", value: usageList.q });
  search.value = usageList.q;
  search.addEventListener("input", () => ((usageList.q = search.value), (usageList.page = 0), paint()));
  paint();
  return el(
    "div",
    { class: "group" },
    el("div", { class: "group-head" }, el("h2", { text: "People" }), count),
    el("p", { class: "muted", text: "Switch on AI for tasks for each person who may use the AI writing help." }),
    el("div", { class: "usage-filter" }, seg, fk("usage-q", search)),
    el("div", { class: "list usage-scroll", tabindex: "0", role: "region", "aria-label": "People" }, el("table", { class: "usage-table usage-people" }, el("thead", {}, el("tr", {}, head.map(([text, cls]) => el("th", { scope: "col", class: cls || "", text })))), body)),
    pager
  );
}

function renderAdmin() {
  const v = $("#view-admin");
  if (auth.me && !isSuperAdmin()) {
    state.tab = "board"; // a link to a page that is not theirs
    writeURL();
    return render();
  }
  const d = usageData;
  if (usageShown && usageShown.d === d && usageShown.error === usageError) return;
  usageShown = { d, error: usageError };
  setBusy(v, !d && !usageError);
  const intro = "How much this server is used, and by whom. Board names, task titles and content are never shown here.";
  const head = el("div", { class: "page-head" }, el("div", {}, el("h1", { text: "Admin" }), el("p", { text: intro })), d ? el("button", { class: "btn btn-sm", type: "button", onclick: loadUsage }, icon("rotate", "sm"), "Refresh") : null);
  if (!d) {
    const wait = [el("div", { class: "stat-row" }, ...Array.from({ length: 5 }, () => skEl("div", "stat sk-stat", [1.4, 0.8])))];
    const failed = [el("div", { class: "empty" }, el("p", { text: usageError }), el("button", { class: "btn btn-sm", type: "button", text: "Try again", onclick: loadUsage }))];
    v.replaceChildren(el("div", { class: "page" }, head, usageError ? failed : wait));
    return;
  }
  const p = d.people;
  const w = d.work;
  const waiting = [p.invited ? `${usageNumber(p.invited)} invited` : "", p.disabled ? `${usageNumber(p.disabled)} disabled` : ""].filter(Boolean).join(", ");
  keepFocus(v, () =>
    v.replaceChildren(
      el(
        "div",
        { class: "page" },
        head,
        usageError ? el("div", { class: "d-alert info" }, icon("alert"), el("span", { text: `These numbers are not current: ${usageError}` })) : null,
        el(
          "div",
          { class: "stat-row" },
          usageTile(p.total, "People", waiting ? `and ${waiting}` : "signed in at least once"),
          usageTile(p.new_30d, "New, 30 days", `${usageNumber(p.new_7d)} in the last 7`),
          usageTile(p.active_today, "Active today", "since midnight UTC"),
          usageTile(p.active_7d, "Active, 7 days", usageChange(p.active_7d, p.active_prev_7d, 7)),
          usageTile(p.active_30d, "Active, 30 days", usageChange(p.active_30d, p.active_prev_30d, 30))
        ),
        usageUsers(d),
        el("div", { class: "group" }, el("div", { class: "group-head" }, el("h2", { text: "Active people per day" }), el("span", { class: "hint", text: "a page open, or an agent at work" })), el("div", { class: "list" }, usageChart(d))),
        el("div", { class: "stat-row" }, usageTile(w.agent_users_30d, "People with agents", "in use in the last 30 days"), usageTile(w.boards, "Boards"), usageTile(w.tasks_open, "Open tasks"), usageTile(w.tasks_new_7d, "New tasks, 7 days")),
        el("p", { class: "muted usage-foot", text: `Agent Kanban ${d.server.version}, database schema ${d.server.schema_version}. Days are counted in UTC.` })
      )
    )
  );
}

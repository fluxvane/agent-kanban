"use strict";
/* Page state and the URL, theme, live indicator, data loading and refresh, filters, tabs, render(). */

// ---------------------------------------------------------------- state
function defaultHistoryFilters() {
  return { assignee: "", lane: "", q: "", since: "", until: "", offset: 0, limit: 50 };
}
const state = {
  tab: "board",
  board: "*",
  lane: "",
  repo: "",
  assignee: "",
  q: "",
  type: "", // issue type filter
  epic: "", // epic filter: an epic id, "none" (no epic) or "" (any)
  release: "", // release filter: a release name, "none" (no release) or "" (any)
  due: "", // deadline filter: a key of DUE_FILTERS or "" (any)
  group: "", // "epic": one swimlane per epic
  closed: false,
  task: null,
  panel: null, // name of the board whose details page is open (tab "boards")
  section: "overview", // the open section of that page, see BD_SECTIONS
  doc: null, // slug of the open doc (tab "docs")
  plan: { view: "plan", span: "quarter", day: "" }, // tab "roadmap": see PLAN_VIEWS; quarter or year, and a day in it ("" = now)
  cal: { view: "month", day: "" }, // tab "calendar": today, week or month, and the day it is on ("" = the current one)
  agentFilter: "all",
  showIdle: false,
  history: defaultHistoryFilters(),
};
let meta = null;
let boards = [];
let data = null; // /api/board payload for the selected board
let needs = null; // /api/needs-me payload
let agentsData = null; // /api/board?include_closed=0 for the agents page
let metricsData = null; // /api/metrics payload for the dashboard
let historyData = null; // /api/history payload for the History tab
let presence = new Map(); // agent name -> merged presence
let liveState = "connecting";

function readURL() {
  const p = new URLSearchParams(location.search);
  state.board = p.get("board") || "*";
  state.lane = p.get("lane") || "";
  state.repo = p.get("repo") || "";
  state.assignee = p.get("assignee") || "";
  state.q = p.get("q") || "";
  state.type = TYPES.includes(p.get("type")) ? p.get("type") : "";
  state.epic = p.get("epic") || "";
  state.release = p.get("release") || "";
  state.due = DUE_FILTERS.some(([key]) => key === p.get("due")) ? p.get("due") : "";
  state.group = p.get("group") === "epic" ? "epic" : "";
  state.closed = p.get("closed") === "1";
  state.task = p.get("task") ? +p.get("task") : null;
  state.tab = TABS.some(([key]) => key === p.get("tab")) ? p.get("tab") : "board";
  if (p.get("tab") === "metrics") state.tab = "dashboard"; // links from before the dashboard took it in
  if (p.get("tab") === "admin") state.tab = "admin"; // renderAdmin() sends anybody else to the board
  state.panel = p.get("panel") === "details" && state.board !== "*" ? state.board : null;
  if (state.panel) state.tab = "boards";
  // back from connecting a provider: the picker opens over the repositories
  const section = p.has("connect") ? "repos" : p.get("section");
  state.section = BD_SECTIONS.some(([key]) => key === section) ? section : BD_SECTIONS[0][0];
  state.doc = state.tab === "docs" ? p.get("doc") : null;
  const calView = p.get("cal") || store.get("ak-calendar", "");
  const day = /^\d{4}-\d{2}-\d{2}$/.test(p.get("day") || "") && isoDay(dayDate(p.get("day"))) === p.get("day") ? p.get("day") : "";
  state.cal = {
    view: CAL_VIEWS.some(([key]) => key === calView) ? calView : "month",
    day: state.tab === "calendar" ? day : "",
  };
  const planView = p.get("plan") || store.get("ak-roadmap", "");
  state.plan = {
    view: PLAN_VIEWS.some(([key]) => key === planView) ? planView : "plan",
    span: p.get("span") === "year" ? "year" : "quarter",
    day: state.tab === "roadmap" ? day : "",
  };
  state.history = defaultHistoryFilters();
  if (p.get("hassignee")) state.history.assignee = p.get("hassignee");
  if (p.get("hlane")) state.history.lane = p.get("hlane");
  if (p.get("hq")) state.history.q = p.get("hq");
  if (p.get("hsince")) state.history.since = +p.get("hsince");
  if (p.get("huntil")) state.history.until = +p.get("huntil");
  if (p.get("hoffset")) state.history.offset = +p.get("hoffset");
  return p.has("tab");
}
function writeURL() {
  const p = new URLSearchParams();
  // the tab is always pinned so a reload lands back on it — a bare URL
  // (first visit) is the only case where init may auto-switch to the Inbox.
  p.set("tab", state.tab);
  if (state.board !== "*") p.set("board", state.board);
  if (state.lane) p.set("lane", state.lane);
  if (state.repo) p.set("repo", state.repo);
  if (state.assignee) p.set("assignee", state.assignee);
  if (state.q) p.set("q", state.q);
  if (state.type) p.set("type", state.type);
  if (state.epic) p.set("epic", state.epic);
  if (state.release) p.set("release", state.release);
  if (state.due) p.set("due", state.due);
  if (state.group) p.set("group", state.group);
  if (state.closed) p.set("closed", "1");
  if (state.task) p.set("task", state.task);
  if (state.panel) {
    p.set("tab", "boards");
    p.set("board", state.panel); // the page may show a board other than the one in view (or an archived one)
    p.set("panel", "details");
    if (state.section !== BD_SECTIONS[0][0]) p.set("section", state.section);
  }
  if (state.tab === "docs" && state.doc) p.set("doc", state.doc);
  if (state.tab === "calendar") {
    p.set("cal", state.cal.view);
    if (state.cal.day) p.set("day", state.cal.day);
  }
  if (state.tab === "roadmap") {
    p.set("plan", state.plan.view);
    if (state.plan.span !== "quarter") p.set("span", state.plan.span);
    if (state.plan.day) p.set("day", state.plan.day);
  }
  if (state.tab === "history") {
    const h = state.history;
    if (h.assignee) p.set("hassignee", h.assignee);
    if (h.lane) p.set("hlane", h.lane);
    if (h.q) p.set("hq", h.q);
    if (h.since) p.set("hsince", h.since);
    if (h.until) p.set("huntil", h.until);
    if (h.offset) p.set("hoffset", h.offset);
  }
  const qs = p.toString();
  history.replaceState(null, "", location.pathname + (qs ? "?" + qs : ""));
}

// ---------------------------------------------------------------- theme
const THEMES = ["system", "light", "dark"];
function applyTheme(t) {
  if (t === "system") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", t);
  const b = $("#theme-btn");
  b.replaceChildren(icon(t === "system" ? "monitor" : t === "light" ? "sun" : "moon"));
  b.title = "Theme: " + t + " (click to change)";
  b.setAttribute("aria-label", "Theme: " + t);
}
let theme = store.get("ak-theme", "system");
if (!THEMES.includes(theme)) theme = "system";
applyTheme(theme);
$("#theme-btn").addEventListener("click", () => {
  theme = THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length];
  store.set("ak-theme", theme);
  applyTheme(theme);
});

// ---------------------------------------------------------------- shell (sidebar, phone drawer, phone search)
// Desktop: the sidebar collapses to an icon rail (remembered). Phones: it is an off-canvas drawer opened from
// the menu button; the views themselves sit in the bottom bar.
const PHONE = window.matchMedia("(max-width: 860px)");
function setSideCollapsed(on) {
  $("#app").classList.toggle("side-collapsed", on);
  const b = $("#side-toggle");
  const t = PHONE.matches ? "Close navigation" : on ? "Expand sidebar" : "Collapse sidebar";
  b.title = t;
  b.setAttribute("aria-label", t);
  b.replaceChildren(icon(PHONE.matches ? "x" : "panel"));
}
function closeSide() {
  const wasOpen = $("#app").classList.contains("side-open");
  $("#app").classList.remove("side-open");
  $("#side-scrim").hidden = true;
  $("#menu-btn").setAttribute("aria-expanded", "false");
  $(".main").inert = false;
  if (wasOpen) $("#menu-btn").focus();
}
function openSide() {
  $("#app").classList.add("side-open");
  $("#side-scrim").hidden = false;
  $("#menu-btn").setAttribute("aria-expanded", "true");
  $(".main").inert = true; // the drawer is modal on phones: keep Tab and screen readers inside it
  $("#side-toggle").focus();
}
setSideCollapsed(store.get("ak-side", "") === "collapsed");
PHONE.addEventListener("change", () => {
  closeSide();
  setSideCollapsed($("#app").classList.contains("side-collapsed"));
});
$("#side-toggle").addEventListener("click", () => {
  if (PHONE.matches) return closeSide();
  const on = !$("#app").classList.contains("side-collapsed");
  store.set("ak-side", on ? "collapsed" : "");
  setSideCollapsed(on);
});
$("#menu-btn").addEventListener("click", openSide);
$("#side-scrim").addEventListener("click", closeSide);
// phones show the search field only while it is in use (or holds a term)
function syncSearchOpen() {
  $("#topbar").classList.toggle("searching", document.activeElement === $("#f-q") || !!$("#f-q").value);
}
function focusSearch() {
  $("#topbar").classList.add("searching");
  $("#f-q").focus();
}
$("#search-btn").addEventListener("click", focusSearch);
$("#f-q").addEventListener("blur", syncSearchOpen);

// ---------------------------------------------------------------- live indicator
function setLive(s) {
  liveState = s;
  const m = { live: ["Live", "Live updates are on"], poll: ["Polling", "Live stream unavailable; refreshing every 10s"], off: ["Offline", "Can't reach the board server"], connecting: ["Connecting", "Connecting…"] };
  const [txt, tip] = m[s] || m.connecting;
  const l = $("#live");
  l.dataset.state = s;
  l.title = tip;
  // the dot alone is a colour-only cue: expose the state as a status region
  l.setAttribute("role", "status");
  l.setAttribute("aria-label", txt);
  $(".live-label", l).textContent = txt;
}

// ---------------------------------------------------------------- data
function visibleBoards() {
  const total = (b) => Object.values(b.counts || {}).reduce((a, n) => a + n, 0);
  const v = boards.filter((b) => !(b.name === "default" && total(b) === 0) || b.name === state.board);
  return v.length ? v : boards;
}
function lanesFor(board) {
  const set = new Set();
  for (const b of boards) if (board === "*" || b.name === board) for (const l of b.lanes) set.add(l);
  return [...set];
}

function buildPresence(agents, staleSecs) {
  // The API can list one agent under several boards (and once more under
  // "default" from the legacy table). Merge by name, keep the freshest row.
  const m = new Map();
  for (const a of agents || []) {
    const cur = m.get(a.name);
    const boardsSet = cur ? cur.boards : new Set();
    if (a.board && a.board !== "default") boardsSet.add(a.board);
    if (!cur || (a.last_seen || 0) > (cur.last_seen || 0)) m.set(a.name, { ...a, boards: boardsSet });
    else cur.boards = boardsSet;
  }
  for (const a of m.values()) {
    const age = now() - (a.last_seen || 0);
    a.level = a.stale || age > staleSecs ? "bad" : age > 600 ? "warn" : "ok";
    if (!a.boards.size && a.board) a.boards.add(a.board);
  }
  return m;
}

async function loadMeta() {
  const m = await api("/api/meta");
  meta = m;
  if (m.s3) MD.configure(m.s3);
  return m;
}
async function loadBoards() {
  boards = await api("/api/boards");
  if (state.board !== "*" && !boards.some((b) => b.name === state.board)) state.board = "*";
  const sel = $("#f-board");
  sel.replaceChildren(
    el("option", { value: "*", text: "All boards" }),
    ...visibleBoards().map((b) => el("option", { value: b.name, text: b.name })),
    el("option", { value: MANAGE_BOARDS, text: "Manage boards…" })
  );
  sel.value = state.board;
}
async function loadBoard() {
  const qs = new URLSearchParams({ board: state.board, include_closed: state.closed ? "1" : "0" });
  data = await apiTagged("/api/board?" + qs);
  presence = buildPresence(data.agents, data.stale_secs || 900);
}
async function loadNeeds() {
  needs = await apiTagged("/api/needs-me?board=" + encodeURIComponent(state.board));
}
async function loadAgents() {
  agentsData = await apiTagged("/api/board?" + new URLSearchParams({ board: state.board, include_closed: "0" }));
}
// /api/board carries description_preview only, so a search term is also sent to the
// server (`q` matches title + full description); the ids it returns are merged into
// the client-side match on title/assignee/repo/lane/board.
let qMatch = null;
async function loadQMatch() {
  const q = state.q;
  if (!q || /^#?\d+$/.test(q)) {
    qMatch = null;
    return;
  }
  const qs = new URLSearchParams({ board: state.board, include_closed: state.closed ? "1" : "0", q });
  const res = await apiTagged("/api/board?" + qs);
  if (q === state.q) qMatch = new Set(res.tasks.map((t) => t.id));
}

let refreshing = null;
let refreshQueued = false;
// app.js installs a hook here: it runs after the first successful refresh, so a
// failed first load can be retried and still finish booting the page.
let afterFirstRefresh = null;
async function refresh() {
  if (refreshing) {
    refreshQueued = true;
    return refreshing;
  }
  refreshing = (async () => {
    try {
      if (!meta) await loadMeta();
      await loadBoards();
      // one failing sub-request must not freeze the whole board: settle them all
      // and render whatever came back.
      await Promise.allSettled([loadBoard(), loadNeeds(), state.tab === "agents" ? loadAgents() : null, RELEASE_TABS.has(state.tab) ? loadReleases() : null, state.tab === "roadmap" ? loadPlan() : null, loadQMatch().catch(() => {})]);
      if (liveState === "off" || liveState === "connecting") setLive(sse && sse.readyState === 1 ? "live" : pollTimer ? "poll" : "live");
      render();
      if (state.task && !drawerEditing()) renderDrawer(state.task, true);
      refreshBoardsUI();
      if (state.tab === "docs") loadDocs();
      if (afterFirstRefresh) {
        const fn = afterFirstRefresh;
        afterFirstRefresh = null;
        fn();
      }
    } catch (e) {
      setLive("off");
      throw e;
    } finally {
      refreshing = null;
      lastRefreshAt = Date.now();
      if (refreshQueued) {
        refreshQueued = false;
        refresh().catch(() => {});
      }
    }
  })();
  return refreshing;
}
let refreshTimer = null;
function scheduleRefresh(delay = 250) {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => refresh().catch(() => {}), delay);
}

// 'presence' SSE events (heartbeat notes) only move last_seen/lease; coalesce them
// into one refresh per 30s, counted from the last refresh of any kind.
let lastRefreshAt = 0;
let presenceTimer = null;
function schedulePresenceRefresh() {
  if (presenceTimer) return;
  const wait = Math.max(250, 30000 - (Date.now() - lastRefreshAt));
  presenceTimer = setTimeout(() => {
    presenceTimer = null;
    refresh().catch(() => {});
  }, wait);
}

// ---------------------------------------------------------------- filtering
function matchesQuery(t, q) {
  if (!q) return true;
  const s = q.toLowerCase().replace(/^#/, "");
  if (/^\d+$/.test(s) && String(t.id) === s) return true;
  if (qMatch && qMatch.has(t.id)) return true; // title/description hit, found by the server
  return [t.title, t.assignee, t.repo, t.lane, t.board].some((x) => x && x.toLowerCase().includes(s));
}
function filteredTasks() {
  if (!data) return [];
  return data.tasks.filter(
    (t) =>
      (!state.lane || t.lane === state.lane) &&
      (!state.repo || t.repo === state.repo) &&
      (!state.assignee || t.assignee === state.assignee) &&
      (!state.type || typeOf(t) === state.type) &&
      matchesEpic(t, state.epic) &&
      matchesRelease(t, state.release) &&
      matchesDue(t, state.due) &&
      matchesQuery(t, state.q)
  );
}
const NO_RELEASE = "none"; // reserved: no release can have this name
function matchesRelease(t, release) {
  if (!release) return true;
  return release === NO_RELEASE ? !t.release : t.release === release;
}
// The same days as the Dashboard: "overdue" leaves out closed tasks, "week" is today and the 7 days after it.
const DUE_FILTERS = [
  ["overdue", "Overdue", (t) => isOverdue(t)],
  ["today", "Today", (t) => t.due_date === today()],
  ["week", "Next 7 days", (t) => !!t.due_date && t.due_date >= today() && t.due_date <= addDays(today(), 7)],
  ["none", "No deadline", (t) => !t.due_date],
];
function matchesDue(t, due) {
  const filter = DUE_FILTERS.find(([key]) => key === due);
  return !filter || filter[2](t);
}
function matchesEpic(t, epic) {
  if (!epic) return true;
  const ep = epicOf(t);
  return epic === HIER.NO_EPIC ? !ep : !!ep && String(ep.id) === epic;
}
// Like fillChip, with [value, label] pairs.
function fillChipPairs(id, pairs, current, allText) {
  const sel = $("#" + id);
  const keep = pairs.some(([v]) => v === current) ? current : "";
  sel.replaceChildren(el("option", { value: "", text: allText }), ...pairs.map(([v, t]) => el("option", { value: v, text: t })));
  sel.value = keep;
  sel.closest(".chip-select").classList.toggle("active", !!keep);
  return keep;
}
// Every epic the payload knows: epic rows and the epics named as ancestors (an epic may be closed or filtered out).
function knownEpics() {
  const m = new Map();
  for (const t of data.tasks) {
    const ep = epicOf(t);
    if (ep && !m.has(ep.id)) m.set(ep.id, ep.title);
  }
  return [...m].sort((a, b) => a[0] - b[0]);
}
function fillChip(id, values, current, allText) {
  const sel = $("#" + id);
  const keep = values.includes(current) ? current : "";
  sel.replaceChildren(el("option", { value: "", text: allText }), ...values.map((v) => el("option", { value: v, text: v })));
  sel.value = keep;
  sel.closest(".chip-select").classList.toggle("active", !!keep);
  return keep;
}
function renderFilters() {
  if (!data) return;
  const repos = [...new Set(data.tasks.map((t) => t.repo).filter(Boolean))].sort();
  const people = [...new Set([...data.tasks.map((t) => t.assignee).filter(Boolean), ...presence.keys()])].sort();
  state.lane = fillChip("f-lane", lanesFor(state.board).sort(), state.lane, "All");
  state.repo = fillChip("f-repo", repos, state.repo, "All");
  state.assignee = fillChip("f-assignee", people, state.assignee, "Anyone");
  state.type = fillChipPairs("f-type", TYPES.map((t) => [t, TYPE_META[t].label]), state.type, "All");
  const epics = knownEpics();
  state.epic = fillChipPairs("f-epic", [...epics.map(([id, title]) => [String(id), `#${id} ${title}`]), [HIER.NO_EPIC, "No epic"]], state.epic, "All");
  // the selected release stays an option with no card on the board: dropping it would show every other card
  const chosen = state.release === NO_RELEASE ? "" : state.release;
  const releases = [...new Set([...data.tasks.map((t) => t.release), chosen].filter(Boolean))].sort();
  state.release = fillChipPairs("f-release", [...releases.map((r) => [r, r]), [NO_RELEASE, "No release"]], state.release, "All");
  // a board without releases has nothing to filter by
  $("#f-release").closest(".chip-select").hidden = !releases.length && !state.release;
  state.due = fillChipPairs("f-due", DUE_FILTERS, state.due, "All");
  // nor has a board without deadlines
  $("#f-due").closest(".chip-select").hidden = !data.tasks.some((t) => t.due_date) && !state.due;
  fillChipPairs("f-group", [["epic", "Epic"]], state.group, "None");
  $("#f-closed").checked = state.closed;
  $("#clear-filters").hidden = !(state.lane || state.repo || state.assignee || state.q || state.type || state.epic || state.release || state.due);

  const ts = filteredTasks();
  const planned = ts.filter((t) => t.status === BACKLOG).length;
  const sum = $("#summary");
  if (state.tab === "backlog") {
    sum.replaceChildren(el("span", {}, el("b", { text: planned }), " planned"));
    return;
  }
  // the backlog is open work nobody is asked to do yet: it is counted apart, never as "open"
  const open = ts.filter((t) => !CLOSED.has(t.status) && t.status !== BACKLOG).length;
  const active = ts.filter((t) => LEASED.has(t.status)).length;
  const live = [...presence.values()].filter((a) => a.level === "ok").length;
  sum.replaceChildren(
    el("span", {}, el("b", { text: open }), " open"),
    el("span", {}, el("b", { text: active }), " in flight"),
    el("span", {}, el("b", { text: live }), live === 1 ? " agent live" : " agents live")
  );
  if (planned) {
    const more = el("button", { class: "btn btn-ghost btn-sm", id: "backlog-link", type: "button", title: "Planned for later: open the backlog" }, el("b", { text: planned }), " in backlog");
    more.addEventListener("click", () => switchTab("backlog"));
    sum.append(more);
  }
  if (state.closed && data.closed_truncated) {
    // /api/board bounds closed tasks (recent + capped); the rest lives in History
    const shown = data.tasks.filter((t) => CLOSED.has(t.status)).length;
    const more = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "See History" });
    more.addEventListener("click", () => switchTab("history"));
    sum.append(el("span", { class: "closed-note" }, `Showing latest ${shown} closed — `, more));
  }
}

// ---------------------------------------------------------------- tabs
const TABS = [
  ["needs", "Inbox", "inbox"],
  ["board", "Board", "board"],
  ["backlog", "Backlog", "calendar"],
  ["agents", "Agents", "users"],
  ["dashboard", "Dashboard", "chart"],
  ["history", "History", "rotate"],
  ["boards", "Boards", "layers"],
  ["docs", "Docs", "file"],
  ["roadmap", "Roadmap", "flag"],
  ["calendar", "Calendar", "calendar-days"],
];
// for the super admin only, in the sidebar and in the account menu (app-admin.js)
const ADMIN_TAB = ["admin", "Admin", "shield"];
// the tabs that show the tasks of the board payload through the shared filter bar (CSS hides what a tab has no use for)
const TASK_TABS = new Set(["board", "backlog", "calendar"]);
// the tabs that show releases: they reload them with every refresh
const RELEASE_TABS = new Set(["roadmap", "backlog", "dashboard"]);
let tabsNeeds = null; // the Inbox count at the last paint (null until the first payload)
function renderTabs() {
  const n = needs ? needs.total : 0;
  const changed = tabsNeeds !== null && n !== tabsNeeds;
  if (needs) tabsNeeds = n;
  const planned = data ? data.tasks.filter((t) => t.status === BACKLOG).length : 0;
  // the same tab list feeds the sidebar (desktop) and the bottom bar (phones); CSS shows one of them
  for (const nav of $$("nav.tabs")) {
    const tabs = isSuperAdmin() && !nav.classList.contains("bottom-nav") ? [...TABS, ADMIN_TAB] : TABS;
    nav.replaceChildren(
      ...tabs.map(([key, text, ic]) => {
        const b = el("button", { class: "tab", role: "tab", type: "button", title: text, "aria-selected": String(state.tab === key) }, icon(ic), el("span", { class: "tab-label", text }));
        if (key === "needs" && n > 0) {
          const badge = el("span", { class: "count hot", text: n > 99 ? "99+" : n });
          b.append(badge);
          if (changed) flash(badge, "bump", 500);
        }
        if (key === "agents" && presence.size) b.append(el("span", { class: "count", text: presence.size }));
        if (key === "backlog" && planned) b.append(el("span", { class: "count", text: planned > 99 ? "99+" : planned }));
        b.addEventListener("click", () => switchTab(key));
        return b;
      })
    );
  }
  document.title = (n > 0 ? `(${n}) ` : "") + "Agent Kanban";
}
function switchTab(tab) {
  if (state.tab === tab) {
    if (tab === "boards" && state.panel) closeBoardPanel(); // the Boards tab from a details page goes back to the list
    if (tab === "docs") showDocsList();
    return;
  }
  if (state.panel) closeBoardPanel(false);
  state.tab = tab;
  writeURL();
  if (tab === "agents" && !agentsData) loadAgents().then(render).catch(fail);
  if (tab === "dashboard") loadDashboard().then(render).catch(fail); // fresh on every open; not on SSE changes
  if (tab === "history" && !historyData) loadHistory().then(render).catch(fail);
  if (tab === "boards") openBoardsManager();
  if (tab === "docs") loadDocs();
  if (RELEASE_TABS.has(tab)) loadReleases().then(render).catch(fail);
  if (tab === "roadmap") loadPlan().then(render).catch(fail);
  if (tab === "admin") loadUsage();
  closeSide();
  render();
}
async function loadHistory() {
  const h = state.history;
  const params = { board: state.board, limit: h.limit, offset: h.offset };
  for (const k of ["assignee", "lane", "q", "since", "until"]) if (h[k]) params[k] = h[k];
  historyData = await api("/api/history?" + new URLSearchParams(params));
}
function openHistoryForAgent(name) {
  state.history = { ...defaultHistoryFilters(), assignee: name };
  historyData = null;
  state.tab = "history";
  writeURL();
  loadHistory().then(render).catch(fail);
  render();
}

function render() {
  renderTabs();
  const taskView = TASK_TABS.has(state.tab);
  $("#subbar").hidden = !taskView;
  $("#subbar").dataset.view = state.tab;
  for (const [v] of TABS) $("#view-" + v).hidden = state.tab !== v || (v === "boards" && !!state.panel);
  $("#view-admin").hidden = state.tab !== "admin";
  $("#view-board-details").hidden = state.tab !== "boards" || !state.panel;
  $("#board-info-btn").hidden = state.board === "*";
  if (taskView) renderTaskView();
  else if (state.tab === "needs") renderNeeds();
  else if (state.tab === "agents") renderAgents();
  else if (state.tab === "dashboard") renderDashboard();
  else if (state.tab === "boards") state.panel ? renderPanel() : renderBoardsView();
  else if (state.tab === "docs") renderDocs();
  else if (state.tab === "roadmap") renderRoadmap();
  else if (state.tab === "admin") renderAdmin();
  else renderHistory();
}

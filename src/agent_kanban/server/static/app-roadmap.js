"use strict";
/* The Roadmap tab: its "Releases" view (every release in date order, its progress and blockers, create and edit), and
   what the drawer and the backlog use to put cards into a release. The Plan and Timeline views are in app-plan.js.
   Backend: GET /api/releases, GET /api/release, POST /api/releases. Loaded after app-docs.js. */

const RELEASE_STATUS = { planned: "Planned", active: "Active", released: "Released", cancelled: "Cancelled" };
const roadmap = {
  list: null, // the releases of the board in view, every status, in date order
  details: new Map(), // key -> a release with its cards, for the opened ones
  open: new Set(), // keys of the opened releases
  showCancelled: false,
  error: "",
  seq: 0,
};

const releaseKey = (r) => r.board + "\n" + r.name;
const releaseUrl = (r) => "/api/release?" + new URLSearchParams({ board: r.board, name: r.name });
const releaseList = async (board) => (await apiTagged("/api/releases?" + new URLSearchParams({ board, status: "all" }))).releases;
const releaseTag = (name) => el("span", { class: "tag release-tag", title: "Release" }, icon("flag", "sm"), el("span", { text: name }));
const plannable = (r) => r.status === "planned" || r.status === "active"; // cards can still be planned into it
const openReleases = (board) => (roadmap.list || []).filter((r) => r.board === board && plannable(r));
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const hashes = (ids) => ids.map((id) => "#" + id).join(", ");

function leaveReleases() {
  Object.assign(roadmap, { list: null, error: "" });
  roadmap.details.clear();
  roadmap.open.clear();
}

// Loads the list and the opened releases; also runs after every live refresh. Never throws: a failed refresh keeps the
// old page.
async function loadReleases() {
  const seq = ++roadmap.seq;
  try {
    const list = await releaseList(state.board);
    const opened = list.filter((r) => roadmap.open.has(releaseKey(r)));
    const got = await Promise.all(opened.map((r) => apiTagged(releaseUrl(r))));
    if (seq !== roadmap.seq) return;
    roadmap.list = list;
    opened.forEach((r, i) => roadmap.details.set(releaseKey(r), got[i]));
    roadmap.error = "";
  } catch (e) {
    if (seq !== roadmap.seq || e.authRequired) return;
    roadmap.error = e.message || String(e);
  }
}

// ---------------------------------------------------------------- cards into a release
// An epic does not bring its children: offer to add the open ones.
async function assignRelease(board, release, ids) {
  const out = await post("/api/releases", { board, release, tasks: ids });
  // confirmed with the epics, not the listed ids: a child planned elsewhere while the dialog is open stays there
  const epics = out.release_offer_of || [];
  const offer = out.release_offer || [];
  if (!offer.length) return;
  const text = `${plural(offer.length, "open task")} under the epic ${offer.length === 1 ? "is" : "are"} in no release: ${hashes(offer)}.`;
  if (await confirmDialog("Add the epic's open tasks too?", text, `Add to ${release}`)) await post("/api/releases", { board, release, tasks: epics, with_children: true });
}

// The drawer's "Release" property of a task.
function releaseSelect(t) {
  let current = t.release || "";
  const sel = el("select", { class: "field", "aria-label": "Release" });
  const fill = (releases) => {
    const names = releases.filter((r) => plannable(r) || r.name === current).map((r) => r.name);
    if (current && !names.includes(current)) names.unshift(current);
    sel.replaceChildren(el("option", { value: "", text: "None" }), ...names.map((n) => el("option", { value: n, text: n })));
    sel.value = current;
  };
  fill([]);
  releaseList(t.board).then(fill).catch(() => {});
  sel.addEventListener("change", async () => {
    const next = sel.value;
    if (next === current) return;
    try {
      if (next) await assignRelease(t.board, next, [t.id]);
      else await post("/api/releases", { board: t.board, release: current, remove_tasks: [t.id] });
      toast(next ? `#${t.id} added to ${next}` : `#${t.id} taken out of ${current}`);
      current = next; // the drawer is not repainted while the select has focus
    } catch (e) {
      fail(e);
      sel.value = current;
    }
    scheduleRefresh(0);
  });
  return sel;
}

// ---------------------------------------------------------------- render
function releaseWhen(r) {
  if (!r.target_date) return "No date";
  const date = new Date(r.target_date + "T00:00:00").toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  if (r.status === "released" || r.status === "cancelled") return date;
  const d = r.days_left;
  return `${date} · ${d === 0 ? "today" : d > 0 ? `${plural(d, "day")} left` : `${plural(-d, "day")} past`}`;
}

const releaseGroups = (cards) => [
  ["Blocked", cards.filter((c) => c.status === "blocked")],
  ["Open", cards.filter((c) => c.status !== "blocked" && !CLOSED.has(c.status))],
  ["Done", cards.filter((c) => CLOSED.has(c.status))],
];

function releaseCardRow(c) {
  return el(
    "li",
    {},
    fk(
      "card:" + c.id,
      el(
        "button",
        { class: "child-row", type: "button", title: `Open #${c.id}`, onclick: () => openDrawer(c.id) },
        typeIcon(c.type),
        el("span", { class: "card-id", text: "#" + c.id }),
        el("span", { class: "child-title", text: c.title }),
        c.blocker_kind ? el("span", { class: "tag release-kind", text: c.blocker_kind }) : null,
        c.waits_for ? el("span", { class: "release-waits", text: `waits for ${hashes(c.waits_for)} outside the release` }) : null,
        statusPill(c.status)
      )
    )
  );
}

function releaseBody(r, detail) {
  const key = releaseKey(r);
  const onBoard = () => {
    if (state.board !== r.board) {
      selectBoard(r.board);
      $("#f-board").value = r.board;
    }
    state.release = r.name;
    switchTab("board");
    writeURL();
  };
  const actions = el(
    "div",
    { class: "release-actions" },
    fk("edit:" + key, docBtn("edit", "Edit", () => releaseDialog(r))),
    // the Board cannot select an archived board: it would fall back to all boards and mix namesake releases
    visibleBoards().some((b) => b.name === r.board) ? fk("board:" + key, docBtn("board", "Show on board", onBoard)) : null,
    r.doc ? fk("doc:" + key, docBtn("file", r.doc, () => openDoc(r.board, r.doc))) : null
  );
  if (!detail) return el("div", { class: "release-body" }, actions, skEl("div", "doc-sk", [1.2, 1]));
  const groups = releaseGroups(detail.cards)
    .filter(([, cards]) => cards.length)
    .map(([name, cards]) => el("div", { class: "release-group", "data-group": name.toLowerCase() }, el("h3", { text: `${name} (${cards.length})` }), el("ul", { class: "child-list" }, cards.map(releaseCardRow))));
  return el("div", { class: "release-body" }, actions, groups.length ? groups : el("p", { class: "muted", text: "No cards yet. Put them in from a task or in bulk from the backlog." }));
}

async function toggleRelease(r) {
  const key = releaseKey(r);
  if (roadmap.open.delete(key)) return renderRoadmap();
  roadmap.open.add(key);
  renderRoadmap();
  try {
    roadmap.details.set(key, await apiTagged(releaseUrl(r)));
  } catch (e) {
    roadmap.open.delete(key);
    fail(e);
  }
  renderRoadmap();
}

function releaseItem(r) {
  const key = releaseKey(r);
  const open = roadmap.open.has(key);
  const head = el(
    "button",
    { class: "release-head", type: "button", "aria-expanded": String(open), onclick: () => toggleRelease(r) },
    el(
      "span",
      { class: "release-title" },
      icon("chevl", "sm release-chev"),
      el("b", { text: r.name }),
      state.board === "*" ? el("span", { class: "tag", text: r.board }) : null,
      el("span", { class: "tag", text: RELEASE_STATUS[r.status] }),
      r.late ? el("span", { class: "tag release-late", text: "Late" }) : null
    ),
    el(
      "span",
      { class: "row-meta" },
      el("span", { text: releaseWhen(r) }),
      el("span", { class: r.blocked ? "release-bad" : null, text: `${r.blocked} blocked` }),
      el("span", { class: r.decisions ? "release-bad" : null, text: plural(r.decisions, "open decision") })
    ),
    r.progress.total ? progressBar(r.progress) : el("span", { class: "row-meta", text: "No cards yet" }),
    r.goal ? el("span", { class: "release-goal", text: r.goal }) : null
  );
  const done = r.status === "released" || r.status === "cancelled";
  return el("div", { class: "release" + (r.late ? " late" : "") + (done ? " closed" : "") }, fk("release:" + key, head), open ? releaseBody(r, roadmap.details.get(key)) : null);
}

function renderRoadmap() {
  if (state.plan.view !== "releases") return renderPlan();
  const v = $("#view-roadmap");
  const { list, error } = roadmap;
  setBusy(v, !list && !error);
  const where = state.board === "*" ? "all boards" : state.board;
  const head = roadmapHead(`Every release of ${where} by target date; those without a date come last.`);
  const cancelled = (list || []).filter((r) => r.status === "cancelled").length;
  const toggle = cancelled
    ? fk(
        "cancelled",
        docBtn("", `${roadmap.showCancelled ? "Hide" : "Show"} cancelled (${cancelled})`, () => ((roadmap.showCancelled = !roadmap.showCancelled), renderRoadmap()), "btn btn-ghost btn-sm")
      )
    : null;
  const shown = (list || []).filter((r) => roadmap.showCancelled || r.status !== "cancelled");
  let body;
  if (error && !list) body = docsEmpty("Couldn't load the roadmap", error);
  else if (!list) body = el("div", { class: "release-list" }, Array.from({ length: 3 }, () => skEl("div", "row sk-row", [1.2, 0.8, 1])));
  else if (shown.length) body = el("div", { class: "release-list" }, shown.map(releaseItem));
  else body = docsEmpty("No releases yet", "Create one, then put cards into it from a task or in bulk from the backlog.");
  keepFocus(v, () => v.replaceChildren(el("div", { class: "page" }, head, body, toggle)));
}

// ---------------------------------------------------------------- create + edit
function releaseDialog(r) {
  // an existing release keeps its own board, also when the picker does not list it (archived): an empty board
  // would be resolved to the server's default and edit a namesake there
  const choices = r ? [{ name: r.board }] : visibleBoards();
  if (!choices.length) return fail(new Error("No boards yet"));
  const board = el("select", { class: "input" }, choices.map((b) => el("option", { value: b.name, text: b.name })));
  board.value = r ? r.board : state.board !== "*" ? state.board : choices[0].name;
  board.disabled = !!r || state.board !== "*";
  const name = el("input", { class: "input", maxlength: 80, value: r ? r.name : "", placeholder: "v1.0", autofocus: true });
  const date = el("input", { class: "input", type: "date", value: r ? r.target_date : "" });
  const start = el("input", { class: "input", type: "date", value: r ? r.start_date : "" });
  const status = el("select", { class: "input" }, Object.entries(RELEASE_STATUS).map(([value, text]) => el("option", { value, text })));
  status.value = r ? r.status : "planned";
  const goal = el("textarea", { class: "input", rows: 3, maxlength: 500, value: r ? r.goal : "", placeholder: "What this release is for" });
  // the current doc is an option from the start: saving before the list arrives must not unlink it
  const doc = el("select", { class: "input" });
  const fillDocs = (docs) => {
    const keep = doc.value;
    const slugs = new Map(docs.map((d) => [d.slug, d.title]));
    if (keep && !slugs.has(keep)) slugs.set(keep, keep);
    doc.replaceChildren(el("option", { value: "", text: "None" }), ...[...slugs].map(([value, text]) => el("option", { value, text })));
    doc.value = keep;
  };
  const loadDocChoices = () =>
    apiTagged("/api/docs?" + new URLSearchParams({ board: board.value, status: "active" }))
      .then((got) => fillDocs(got.docs))
      .catch(() => {});
  if (r && r.doc) doc.append(el("option", { value: r.doc, text: r.doc }));
  fillDocs([]);
  loadDocChoices();
  board.addEventListener("change", () => {
    doc.value = "";
    loadDocChoices();
  });
  const form = dialogForm(
    r ? `Edit release ${r.name}` : "New release",
    [fld("Board", board), fld("Name", name), el("div", { class: "fld-pair" }, fld("Start date", start), fld("Target date", date)), el("span", { class: "fld-hint", text: "Both are optional. With both, the timeline shows a bar and compares progress with the time that has gone." }), fld("Status", status), fld("Goal", goal), fld("Doc", doc)],
    [cancelBtn(), el("button", { class: "btn btn-primary", type: "submit", text: r ? "Save" : "Create release" })]
  );
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const title = name.value.trim();
    if (!title) return name.focus();
    const body = { board: r ? r.board : board.value, release: r ? r.name : title, start_date: start.value, target_date: date.value, status: status.value, goal: goal.value, doc: doc.value };
    if (!r) body.create = true;
    else if (title !== r.name) body.name = title;
    try {
      // releasing with open cards needs a yes that names them
      if (r && r.open && r.status !== "released" && status.value === "released") {
        const left = (await api(releaseUrl(r))).cards.filter((c) => !CLOSED.has(c.status));
        const text = `${plural(left.length, "card")} still open: ${left.map((c) => `#${c.id} (${label(c.status)})`).join(", ")}.`;
        if (!(await confirmDialog("Release with open cards?", text, "Release anyway", true))) return openModal(form);
        body.force = true;
      }
      const out = await post("/api/releases", body);
      closeModal(true);
      toast(r ? "Release saved" : `Created release ${out.release}`);
      if (r && out.release !== r.name) {
        if (roadmap.open.delete(releaseKey(r))) roadmap.open.add(releaseKey({ board: r.board, name: out.release }));
        if (state.release === r.name) state.release = out.release;
      }
      Promise.all([loadReleases(), loadPlan()]).then(render).catch(fail);
      scheduleRefresh(0);
    } catch (err) {
      if ($("#modal").hidden) openModal(form); // keep what was typed
      fail(err);
    }
  });
  openModal(form);
}

"use strict";
/* The backlog view: planned work parked for later. A backlog task is open but stays off the board, and claim
   never hands it out; it enters the flow when someone moves it to To do. Shares the board's filter bar. */

// ---------------------------------------------------------------- backlog
// Cards ticked for a release, and the release chosen in the bar above the list: both survive live repaints.
const backlogPick = { ids: new Set(), release: "" };

// The bar that puts the ticked cards into a release. A release belongs to one board, so it shows with a board chosen.
function backlogBulk(tasks, releases) {
  const sel = el("select", { class: "input", id: "backlog-release", "aria-label": "Release for the selected cards" }, releases.map((r) => el("option", { value: r.name, text: r.name })));
  if (releases.some((r) => r.name === backlogPick.release)) sel.value = backlogPick.release;
  backlogPick.release = sel.value;
  sel.addEventListener("change", () => (backlogPick.release = sel.value));
  const count = el("span", { class: "bulk-count", "aria-live": "polite" });
  const go = el("button", { class: "btn btn-primary btn-sm", id: "backlog-assign", type: "button" }, icon("flag", "sm"), "Put into release");
  const all = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Select all" });
  const sync = () => {
    count.textContent = `${backlogPick.ids.size} selected`;
    go.disabled = !backlogPick.ids.size;
  };
  all.addEventListener("click", () => {
    const every = tasks.every((t) => backlogPick.ids.has(t.id));
    for (const t of tasks) every ? backlogPick.ids.delete(t.id) : backlogPick.ids.add(t.id);
    for (const box of $$("#view-backlog .row-pick input")) box.checked = !every;
    sync();
  });
  go.addEventListener("click", () =>
    act(go, async () => {
      await assignRelease(state.board, sel.value, [...backlogPick.ids]);
      toast(`Added to ${sel.value}`);
      backlogPick.ids.clear();
      for (const box of $$("#view-backlog .row-pick input")) box.checked = false;
      sync();
    })
  );
  sync();
  return { node: el("div", { class: "bulk-bar" }, count, fk("bulk-all", all), el("span", { class: "spacer" }), fk("bulk-release", sel), fk("bulk-assign", go)), sync };
}

function backlogRow(t, showBoard, pick) {
  const promote = actionBtn("Move to To do", "", "arrow", (b) => act(b, () => move(t.id, "todo"), `#${t.id} moved to To do`));
  promote.title = "Ready to be worked on: agents can claim it from To do";
  const bits = [typeIcon(typeOf(t)), ...hierarchyChips(t, false), laneTag(t.lane)];
  if (t.repo) bits.push(el("span", { class: "tag repo", text: t.repo }));
  if (showBoard) bits.push(dotSep(), el("span", { text: t.board }));
  bits.push(dotSep(), el("span", { class: "ago", "data-ts": t.created_at, title: absTime(t.created_at), text: ago(t.created_at) }), el("span", { text: "by " + (t.created_by || "?") }));
  if (t.due_date) bits.push(dueTag(t));
  if (t.release) bits.push(releaseTag(t.release));
  const row = inboxRow(t, bits, "", [promote]);
  if (pick) {
    const box = el("input", { type: "checkbox", "aria-label": `Select #${t.id}` });
    box.checked = backlogPick.ids.has(t.id);
    box.addEventListener("change", () => {
      box.checked ? backlogPick.ids.add(t.id) : backlogPick.ids.delete(t.id);
      pick.sync();
    });
    row.prepend(el("label", { class: "row-pick" }, fk("pick:" + t.id, box)));
  }
  return row;
}

let backlogPainted = null; // {src, scope, ids}: the rows of the last paint, to spot the ones a live update adds
function renderBacklog() {
  const v = $("#view-backlog");
  const head = (text, action) => el("div", { class: "page-head" }, el("div", {}, el("h1", {}, "Backlog ", el("span", { class: "status-pill", "data-status": BACKLOG, text: "Planned" })), el("p", { text })), action);
  if (!data) {
    // row placeholders until /api/board lands
    setBusy(v, true);
    v.replaceChildren(el("div", { class: "page" }, head("Planned work, parked for later."), el("div", { class: "list" }, ...Array.from({ length: 4 }, (_, i) => skEl("div", "row sk-row", [1.2, 1 - (i % 3) * 0.2, 0.8])))));
    return;
  }
  setBusy(v, false);
  const where = state.board === "*" ? "all boards" : state.board;
  const total = data.tasks.filter((t) => t.status === BACKLOG).length;
  const tasks = filteredTasks().filter((t) => t.status === BACKLOG); // the payload order: priority, then id
  const add = el("button", { class: "btn", id: "backlog-new", type: "button" }, icon("plus", "sm"), "Add to backlog");
  add.addEventListener("click", () => newTaskModal());
  const list = el("div", { class: "list backlog-list" });
  const shown = new Set(tasks.map((t) => t.id));
  for (const id of backlogPick.ids) if (!shown.has(id)) backlogPick.ids.delete(id); // never act on a hidden row
  const releases = state.board === "*" ? [] : openReleases(state.board);
  const bulk = releases.length && tasks.length ? backlogBulk(tasks, releases) : null;
  if (tasks.length) list.append(...tasks.map((t) => backlogRow(t, state.board === "*", bulk)));
  else if (total) list.append(el("div", { class: "empty" }, el("h2", { text: "No backlog tasks match" }), el("p", { text: "Try clearing the filters." })));
  else list.append(el("div", { class: "empty" }, el("h2", { text: "Nothing planned yet" }), el("p", { text: "Park ideas and future work here. They stay off the board until you move them to To do." })));
  keepFocus(v, () => v.replaceChildren(el("div", { class: "page" }, head(`Planned for later in ${where}. Agents never pick these up: move a task to To do when it is ready to be worked on.`, add), bulk && bulk.node, list)));
  const rows = $$(".row[data-id]", v);
  const scope = [state.board, state.lane, state.repo, state.assignee, state.q, state.type, state.epic, state.release, state.due].join("|");
  if (backlogPainted && backlogPainted.src !== data && backlogPainted.scope === scope) {
    for (const r of rows) if (!backlogPainted.ids.has(r.dataset.id)) flash(r, "row-enter");
  }
  backlogPainted = { src: data, scope, ids: new Set(rows.map((r) => r.dataset.id)) };
}

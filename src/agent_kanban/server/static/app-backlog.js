"use strict";
/* The backlog view: planned work parked for later. A backlog task is open but stays off the board, and claim
   never hands it out; it enters the flow when someone moves it to To do. Shares the board's filter bar. */

// ---------------------------------------------------------------- backlog
function backlogRow(t, showBoard) {
  const promote = actionBtn("Move to To do", "", "arrow", (b) => act(b, () => move(t.id, "todo"), `#${t.id} moved to To do`));
  promote.title = "Ready to be worked on: agents can claim it from To do";
  const bits = [typeIcon(typeOf(t)), ...hierarchyChips(t, false), laneTag(t.lane)];
  if (t.repo) bits.push(el("span", { class: "tag repo", text: t.repo }));
  if (showBoard) bits.push(dotSep(), el("span", { text: t.board }));
  bits.push(dotSep(), el("span", { class: "ago", "data-ts": t.created_at, title: absTime(t.created_at), text: ago(t.created_at) }), el("span", { text: "by " + (t.created_by || "?") }));
  return inboxRow(t, bits, "", [promote]);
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
  if (tasks.length) list.append(...tasks.map((t) => backlogRow(t, state.board === "*")));
  else if (total) list.append(el("div", { class: "empty" }, el("h2", { text: "No backlog tasks match" }), el("p", { text: "Try clearing the filters." })));
  else list.append(el("div", { class: "empty" }, el("h2", { text: "Nothing planned yet" }), el("p", { text: "Park ideas and future work here. They stay off the board until you move them to To do." })));
  v.replaceChildren(el("div", { class: "page" }, head(`Planned for later in ${where}. Agents never pick these up: move a task to To do when it is ready to be worked on.`, add), list));
  const rows = $$(".row[data-id]", v);
  const scope = [state.board, state.lane, state.repo, state.assignee, state.q, state.type, state.epic].join("|");
  if (backlogPainted && backlogPainted.src !== data && backlogPainted.scope === scope) {
    for (const r of rows) if (!backlogPainted.ids.has(r.dataset.id)) flash(r, "row-enter");
  }
  backlogPainted = { src: data, scope, ids: new Set(rows.map((r) => r.dataset.id)) };
}

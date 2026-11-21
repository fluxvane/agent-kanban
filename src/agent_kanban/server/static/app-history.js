"use strict";
/* The history view (closed tasks). */

// ---------------------------------------------------------------- history
function historyRow(t) {
  const head = el(
    "div",
    { class: "history-row-head" },
    el("span", { class: "status-pill", "data-status": t.status, text: label(t.status) }),
    el("span", { class: "history-id", text: "#" + t.id }),
    el("span", { class: "history-title", text: t.title }),
    laneTag(t.lane),
    el("span", { class: "history-assignee", text: t.assignee || "\u2014" }),
    el("span", { class: "history-time", title: absTime(t.updated_at), text: ago(t.updated_at) }),
    t._archived ? el("span", { class: "tag", title: "pruned from the live DB by gc; read from the archive", text: "archived" }) : null
  );
  const row = el("button", { class: "history-row", type: "button", onclick: () => openDrawer(t.id) }, head);
  if (t.report) row.append(el("div", { class: "history-report", text: t.report }));
  return row;
}
function renderHistory() {
  const v = $("#view-history");
  setBusy(v, !historyData);
  const h = state.history;
  const apply = (patch) => {
    Object.assign(state.history, patch, { offset: patch.offset !== undefined ? patch.offset : 0 });
    historyData = null;
    writeURL();
    loadHistory().then(render).catch(fail);
  };
  const assigneeInput = el("input", { class: "input", placeholder: "Agent, e.g. W97", value: h.assignee, "aria-label": "Filter by agent" });
  assigneeInput.addEventListener("change", () => apply({ assignee: assigneeInput.value.trim() }));
  const laneSelect = el("select", { "aria-label": "Filter by lane" }, el("option", { value: "", text: "Any lane" }), ...lanesFor(state.board).sort().map((l) => el("option", { value: l, text: l, selected: l === h.lane })));
  laneSelect.addEventListener("change", () => apply({ lane: laneSelect.value }));
  const qInput = el("input", { class: "input", type: "search", placeholder: "Search title or description", value: h.q, "aria-label": "Search history" });
  qInput.addEventListener("change", () => apply({ q: qInput.value.trim() }));
  const sinceInput = el("input", { class: "input", type: "date", value: h.since ? new Date(h.since * 1000).toISOString().slice(0, 10) : "", "aria-label": "From date" });
  sinceInput.addEventListener("change", () => apply({ since: sinceInput.value ? Date.parse(sinceInput.value) / 1000 : "" }));
  const untilInput = el("input", { class: "input", type: "date", value: h.until ? new Date(h.until * 1000).toISOString().slice(0, 10) : "", "aria-label": "To date" });
  untilInput.addEventListener("change", () => apply({ until: untilInput.value ? Date.parse(untilInput.value) / 1000 + 86400 : "" }));
  const clearBtn = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Clear filters" });
  clearBtn.addEventListener("click", () => apply({ assignee: "", lane: "", q: "", since: "", until: "" }));
  const dated = (text, input) => el("label", { class: "history-date" }, el("span", { text }), input);
  clearBtn.hidden = !(h.assignee || h.lane || h.q || h.since || h.until);
  const filters = el("div", { class: "history-filters" }, qInput, assigneeInput, laneSelect, dated("From", sinceInput), dated("To", untilInput), clearBtn);

  const body = el("div", { class: "list" });
  if (!historyData) {
    // row placeholders until /api/history lands
    body.append(...Array.from({ length: 5 }, (_, i) => skEl("div", "row sk-row", [1.2, 1 - (i % 3) * 0.2, 0.8])));
  } else if (!historyData.tasks.length) {
    body.append(el("div", { class: "empty" }, el("h2", { text: "No closed tasks match" }), el("p", { text: "Try widening the filters or date range." })));
  } else {
    for (const t of historyData.tasks) body.append(historyRow(t));
  }
  let pager = null;
  if (historyData && historyData.total > historyData.limit) {
    const from = historyData.offset + 1;
    const to = Math.min(historyData.offset + historyData.limit, historyData.total);
    const prev = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Prev", disabled: historyData.offset === 0 ? "" : null });
    prev.addEventListener("click", () => apply({ offset: Math.max(0, historyData.offset - historyData.limit) }));
    const next = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Next", disabled: to >= historyData.total ? "" : null });
    next.addEventListener("click", () => apply({ offset: historyData.offset + historyData.limit }));
    pager = el("div", { class: "history-pager" }, el("span", { text: `${from}\u2013${to} of ${historyData.total}` }), prev, next);
  }
  const page = el(
    "div",
    { class: "page" },
    el("div", { class: "page-head" }, el("div", {}, el("h1", { text: "History" }), el("p", { text: "Closed tasks (done/cancelled), including ones already archived off the live board." }))),
    filters,
    body,
    pager
  );
  v.replaceChildren(page);
}

"use strict";
/* The inbox view (needs me): tasks waiting for a person, owner decisions, blocked tasks, stale holders. */

// ---------------------------------------------------------------- inbox (needs me)
async function act(btn, fn, okMsg) {
  btn.disabled = true;
  try {
    await fn();
    if (okMsg) toast(okMsg);
    scheduleRefresh(0);
  } catch (e) {
    fail(e);
    btn.disabled = false;
  }
}
function actionBtn(text, cls, ic, onClick) {
  const b = el("button", { class: "btn btn-sm " + (cls || ""), type: "button" }, ic ? icon(ic, "sm") : null, text);
  b.addEventListener("click", (e) => {
    e.stopPropagation();
    onClick(b);
  });
  return b;
}
const move = (id, status) => post("/api/update", { id, status });

function inboxRow(t, metaBits, quote, actions) {
  const main = el(
    "div",
    { class: "row-main", role: "button", tabindex: "0", title: "Open task" },
    el("div", { class: "row-title" }, prio(t.priority), el("span", { class: "t", text: t.title })),
    el("div", { class: "row-meta" }, el("span", { class: "mono", text: "#" + t.id }), ...metaBits),
    quote ? el("div", { class: "row-quote", text: quote }) : null
  );
  main.addEventListener("click", () => openDrawer(t.id));
  main.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      openDrawer(t.id);
    }
  });
  return el("div", { class: "row", "data-id": t.id }, main, el("div", { class: "row-actions" }, actions));
}
const dotSep = () => el("span", { text: "·" });

// Blocked cards by why they are blocked: what only a person can clear, then the cards with no reason (nobody
// can tell what they need), then what waits on something else.
const BLOCKED_REASONS = [
  ["decision", "Needs a decision"],
  ["credential", "Needs a credential"],
  ["", "No reason recorded"],
  ["infra", "Infrastructure"],
  ["external", "Waiting on a third party"],
  ["upstream", "Waiting on other work"],
];
const blockedGroups = (rows) =>
  BLOCKED_REASONS.map(([kind, title]) => ({ kind, title, rows: rows.filter((t) => (t.blocker_kind || "") === kind) })).filter(
    (g) => g.rows.length
  );

const picked = new Set(); // ids of the blocked cards ticked for a bulk reason; outlives live repaints
let pickedKind = "";

const setReason = (btn) =>
  act(btn, async () => {
    const res = await post("/api/blocker-kind", { ids: [...picked], blocker_kind: pickedKind });
    // refused cards stay ticked
    for (const id of res.updated) picked.delete(id);
    if (res.updated.length) toast(`Reason set on ${res.updated.length} card${res.updated.length === 1 ? "" : "s"}`);
    if (res.failed.length) toast(`${res.failed.length} refused. #${res.failed[0].id}: ${res.failed[0].error}`, "err");
  });

// The blocked section below its heading: the bulk bar, then one list per reason.
function blockedBody(rows, renderRow) {
  const ids = new Set(rows.map((t) => t.id));
  for (const id of picked) if (!ids.has(id)) picked.delete(id);
  const count = el("span", { class: "hint", role: "status" });
  const sel = el(
    "select",
    { class: "input", "aria-label": "Blocker reason" },
    el("option", { value: "", text: "Choose a reason…" }),
    BLOCKER_KINDS.map((k) => el("option", { value: k, text: k }))
  );
  sel.value = pickedKind;
  const apply = actionBtn("Set reason", "btn-primary", null, setReason);
  const syncs = [];
  const sync = () => {
    count.textContent = `${picked.size} selected`;
    apply.disabled = !picked.size || !pickedKind;
    for (const fn of syncs) fn();
  };
  sel.addEventListener("change", () => {
    pickedKind = sel.value;
    sync();
  });
  const subgroups = blockedGroups(rows).map((g) => {
    const all = el("input", { type: "checkbox", class: "pick", "aria-label": `Select all: ${g.title}` });
    const list = g.rows.map((t) => {
      const box = el("input", { type: "checkbox", class: "pick", "aria-label": `Select #${t.id}` });
      box.addEventListener("change", () => {
        if (box.checked) picked.add(t.id);
        else picked.delete(t.id);
        sync();
      });
      syncs.push(() => (box.checked = picked.has(t.id)));
      const row = renderRow(t);
      row.prepend(box);
      return row;
    });
    all.addEventListener("change", () => {
      for (const t of g.rows) {
        if (all.checked) picked.add(t.id);
        else picked.delete(t.id);
      }
      sync();
    });
    syncs.push(() => {
      const n = g.rows.filter((t) => picked.has(t.id)).length;
      all.checked = n === g.rows.length;
      all.indeterminate = n > 0 && n < g.rows.length;
    });
    return el(
      "div",
      { class: "subgroup", "data-kind": g.kind || "none" },
      el("div", { class: "subgroup-head" }, all, el("h3", { text: `${g.title} · ${g.rows.length}` })),
      el("div", { class: "list" }, list)
    );
  });
  sync();
  return [el("div", { class: "bulk-bar" }, sel, apply, count), ...subgroups];
}

let needsPainted = null; // {src, board, ids}: the rows of the last paint, to spot the ones a live update adds
function renderNeeds() {
  const v = $("#view-needs");
  if (!needs) {
    // row placeholders until /api/needs-me lands
    setBusy(v, true);
    v.replaceChildren(
      el(
        "div",
        { class: "page" },
        el("div", { class: "page-head" }, el("h1", { text: "Needs you" })),
        el("div", { class: "list" }, ...Array.from({ length: 4 }, (_, i) => skEl("div", "row sk-row", [1.2, 1 - (i % 3) * 0.2, 0.8])))
      )
    );
    return;
  }
  setBusy(v, false);
  const scope = state.board === "*" ? "all boards" : state.board;
  const staleRows = needs.stale_holders.flatMap((h) => h.tasks.map((t) => ({ t, h })));
  const groups = [
    ["human", "Human", "An agent asked you something, or the task is yours to do. Your answer sends it back to the agents.", needs.human || [], "var(--human)"],
    ["decisions", "Decisions for you", "Tasks in the owner lane waiting on your call.", needs.owner_todo, "var(--danger)"],
    ["blocked", "Blocked", "Agents are stuck and need someone to unblock them.", needs.blocked, "var(--danger)"],
    ["reaped", "Stale leases", "Leases that expired in the last 24h; the task stays with its assignee until someone force-claims it.", needs.reaped, "var(--warn)"],
    ["stale", "Held by stale agents", "These agents stopped heart-beating while holding work.", staleRows, "var(--warn)"],
  ];

  const page = el(
    "div",
    { class: "page" },
    el(
      "div",
      { class: "page-head" },
      el("div", {}, el("h1", { text: "Needs you" }), el("p", { text: needs.total ? `${needs.total} item${needs.total === 1 ? "" : "s"} across ${scope}.` : `Nothing waiting on you in ${scope}.` }))
    )
  );
  if (!needs.total) {
    page.append(
      el(
        "div",
        { class: "list" },
        el("div", { class: "empty" }, el("div", { class: "badge-ok" }, icon("check")), el("h2", { text: "You're all caught up" }), el("p", { text: "New decisions, blockers and stuck work will show up here as they happen." }))
      )
    );
    v.replaceChildren(page);
    needsPainted = { src: needs, board: state.board, ids: new Set() };
    return;
  }
  const stats = el("div", { class: "stat-row" });
  for (const [key, title, , rows, color] of groups) {
    const s = el("button", { class: "stat" + (rows.length ? "" : " zero"), type: "button" }, el("span", { class: "n", text: rows.length }), el("span", { class: "l", text: title }));
    s.style.setProperty("--c", rows.length ? color : "var(--text-3)");
    s.addEventListener("click", () => {
      const g = $("#grp-" + key);
      if (g) g.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    stats.append(s);
  }
  page.append(stats);

  const render = {
    human: (t) =>
      inboxRow(t, [dotSep(), el("span", { text: t.board }), dotSep(), el("span", { text: "from " + (t.assignee || t.created_by || "?") }), dotSep(), el("span", { text: ago(t.updated_at) })], t.question || (t.description || "").trim().slice(0, 220), [
        actionBtn("Answer", "btn-primary", "message", async (b) => {
          const note = await answerDialog(t, t.question);
          if (note) act(b, () => post("/api/update", { id: t.id, status: "todo", note }), `#${t.id} answered, back in To do`);
        }),
        actionBtn("Done", "btn-success", "check", (b) => act(b, () => move(t.id, "done"), `#${t.id} marked done`)),
      ]),
    decisions: (t) =>
      inboxRow(t, [dotSep(), el("span", { text: t.board }), dotSep(), el("span", { text: "from " + (t.created_by || "?") }), dotSep(), el("span", { text: ago(t.created_at) })], (t.description || "").trim().slice(0, 220), [
        actionBtn("Done", "btn-success", "check", (b) => act(b, () => move(t.id, "done"), `#${t.id} marked done`)),
        actionBtn("Cancel", "btn-ghost", null, (b) => act(b, () => move(t.id, "cancelled"), `#${t.id} cancelled`)),
      ]),
    blocked: (t) =>
      inboxRow(t, [dotSep(), el("span", { text: t.board }), t.assignee ? dotSep() : null, t.assignee ? el("span", { text: t.assignee }) : null, dotSep(), el("span", { text: "blocked " + ago(t.updated_at) }), t.blocked_by.length ? dotSep() : null, t.blocked_by.length ? el("span", { text: "waits for " + t.blocked_by.map((id) => "#" + id).join(", ") }) : null], t.last_note || "", [
        actionBtn("Unblock", "", "unlock", (b) => act(b, () => move(t.id, "todo"), `#${t.id} back in To do`)),
      ]),
    reaped: (t) =>
      inboxRow(t, [dotSep(), el("span", { text: t.board }), dotSep(), el("span", { text: "lease expired " + ago(t.reaped_at) }), t.assignee ? dotSep() : null, t.assignee ? el("span", { text: "still held by " + t.assignee }) : null], "", [
        actionBtn("Open", "", null, () => openDrawer(t.id)),
      ]),
    stale: ({ t, h }) =>
      inboxRow(t, [dotSep(), el("span", { text: label(t.status) }), dotSep(), el("span", { text: `${h.agent} last seen ${ago(h.last_seen)}` })], "", [
        actionBtn("Release", "btn-danger", null, async (b) => {
          if (await confirmDialog(`Release #${t.id}?`, `${h.agent} hasn't checked in for ${ago(h.last_seen).replace(" ago", "")}. The task goes back to To do so another agent can claim it.`, "Release task", true))
            act(b, () => move(t.id, "todo"), `#${t.id} released`);
        }),
      ]),
  };
  for (const [key, title, hint, rows] of groups) {
    if (!rows.length) continue;
    page.append(
      el(
        "section",
        { class: "group", id: "grp-" + key },
        el("div", { class: "group-head" }, el("h2", { text: `${title} · ${rows.length}` }), el("span", { class: "hint", text: hint })),
        key === "blocked" ? blockedBody(rows, render.blocked) : el("div", { class: "list" }, rows.map(render[key]))
      )
    );
  }
  v.replaceChildren(page);
  const rows = $$(".row[data-id]", v);
  if (needsPainted && needsPainted.src !== needs && needsPainted.board === state.board) {
    for (const r of rows) if (!needsPainted.ids.has(r.dataset.id)) flash(r, "row-enter");
  }
  needsPainted = { src: needs, board: state.board, ids: new Set(rows.map((r) => r.dataset.id)) };
}

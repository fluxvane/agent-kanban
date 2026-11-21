"use strict";
/* The inbox view (needs me): owner decisions, blocked tasks, stale holders, stuck Jira pushes. */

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
    if (e.key === "Enter") openDrawer(t.id);
  });
  return el("div", { class: "row", "data-id": t.id }, main, el("div", { class: "row-actions" }, actions));
}
const dotSep = () => el("span", { text: "·" });

// Why a linked task's Jira push is stuck (`jira.last_error_code`); unknown codes show as they are.
const JIRA_WHY = {
  no_transition: "Jira has no transition to the mapped status",
  site_mismatch: "the closer is connected to a different Jira site",
  invalid_grant: "the Jira connection expired",
  rate_limited: "Jira rate limit",
  unreachable: "Jira was unreachable",
};
function jiraWhy(j) {
  if (j.state === "waiting_user") return "waiting for the closer to connect Jira";
  return "failed: " + (JIRA_WHY[j.last_error_code] || j.last_error_code || "unknown error");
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
    ["decisions", "Decisions for you", "Tasks in the owner lane waiting on your call.", needs.owner_todo, "var(--danger)"],
    ["blocked", "Blocked", "Agents are stuck and need someone to unblock them.", needs.blocked, "var(--danger)"],
    ["reaped", "Stale leases", "Leases that expired in the last 24h; the task stays with its assignee until someone force-claims it.", needs.reaped, "var(--warn)"],
    ["stale", "Held by stale agents", "These agents stopped heart-beating while holding work.", staleRows, "var(--warn)"],
    ["jira", "Jira", "Linked tasks whose Jira update did not go through. Reconnect Jira or fix the board mapping, then retry.", needs.jira_pending || [], "var(--warn)"],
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
    decisions: (t) =>
      inboxRow(t, [dotSep(), el("span", { text: t.board }), dotSep(), el("span", { text: "from " + (t.created_by || "?") }), dotSep(), el("span", { text: ago(t.created_at) })], (t.description || "").trim().slice(0, 220), [
        actionBtn("Done", "btn-success", "check", (b) => act(b, () => move(t.id, "done"), `#${t.id} marked done`)),
        actionBtn("Cancel", "btn-ghost", null, (b) => act(b, () => move(t.id, "cancelled"), `#${t.id} cancelled`)),
      ]),
    blocked: (t) =>
      inboxRow(t, [dotSep(), el("span", { text: t.board }), t.assignee ? dotSep() : null, t.assignee ? el("span", { text: t.assignee }) : null, dotSep(), el("span", { text: "blocked " + ago(t.updated_at) })], t.last_note || "", [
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
    jira: (t) => {
      const j = t.jira || {};
      return inboxRow(t, [dotSep(), el("span", { text: t.board }), j.issue_key ? dotSep() : null, j.issue_key ? el("span", { class: "mono", text: j.issue_key }) : null, dotSep(), el("span", { text: jiraWhy(j) })], "", [
        actionBtn("Retry", "", "rotate", (b) => act(b, () => post(`/api/tasks/${t.id}/jira/push`, {}), `#${t.id} queued for Jira again`)),
      ]);
    },
  };
  for (const [key, title, hint, rows] of groups) {
    if (!rows.length) continue;
    page.append(
      el(
        "section",
        { class: "group", id: "grp-" + key },
        el("div", { class: "group-head" }, el("h2", { text: `${title} · ${rows.length}` }), el("span", { class: "hint", text: hint })),
        el("div", { class: "list" }, rows.map(render[key]))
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

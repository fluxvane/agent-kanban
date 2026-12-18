"use strict";
/* The agents view. */

// ---------------------------------------------------------------- agents
function renderAgents() {
  const v = $("#view-agents");
  const src = agentsData || data;
  if (!src) {
    // agent-card placeholders until the first payload
    setBusy(v, true);
    v.replaceChildren(
      el(
        "div",
        { class: "page" },
        el("div", { class: "page-head" }, el("h1", { text: "Agents" })),
        el("div", { class: "agent-grid" }, ...Array.from({ length: 6 }, (_, i) => skEl("div", "agent sk-agent", [1.2, 1, 0.6, 1 - (i % 3) * 0.2])))
      )
    );
    return;
  }
  setBusy(v, false);
  const pres = buildPresence(src.agents, src.stale_secs || 900);
  const openBy = {};
  const titles = {};
  for (const t of src.tasks) {
    titles[t.id] = t.title;
    if (t.assignee && t.status !== BACKLOG) openBy[t.assignee] = (openBy[t.assignee] || 0) + 1; // parked work is not held
  }
  let list = [...pres.values()].sort((a, b) => (b.last_seen || 0) - (a.last_seen || 0));
  // Agents quiet for a day that hold nothing only add noise; hide them unless asked.
  const isIdle = (a) => now() - (a.last_seen || 0) > 86400 && !openBy[a.name];
  const idleCount = list.filter(isIdle).length;
  if (!state.showIdle) list = list.filter((a) => !isIdle(a));
  const counts = { all: list.length, active: list.filter((a) => a.level !== "bad").length, stale: list.filter((a) => a.level === "bad").length };
  if (state.agentFilter === "active") list = list.filter((a) => a.level !== "bad");
  if (state.agentFilter === "stale") list = list.filter((a) => a.level === "bad");

  const seg = el("div", { class: "seg", role: "group", "aria-label": "Filter agents" });
  for (const [k, t] of [
    ["all", "All"],
    ["active", "Active"],
    ["stale", "Stale"],
  ]) {
    const b = el("button", { type: "button", "aria-pressed": String(state.agentFilter === k), text: `${t} ${counts[k]}` });
    b.addEventListener("click", () => {
      state.agentFilter = k;
      renderAgents();
    });
    seg.append(b);
  }

  const headRight = el("div", { class: "row-actions" }, seg);
  if (idleCount) {
    const t = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: state.showIdle ? `Hide ${idleCount} idle` : `Show ${idleCount} idle` });
    t.addEventListener("click", () => {
      state.showIdle = !state.showIdle;
      renderAgents();
    });
    headRight.prepend(t);
  }
  const grid = el("div", { class: "agent-grid" });
  for (const a of list) {
    const open = openBy[a.name] || 0;
    const taskCell = a.task_id
      ? el("button", { class: "linkish", type: "button", text: "#" + a.task_id + (titles[a.task_id] ? " " + titles[a.task_id] : ""), onclick: () => openDrawer(a.task_id) })
      : el("span", { class: "muted", text: "—" });
    const seenTxt = a.level === "ok" ? "Active " + ago(a.last_seen) : a.level === "warn" ? "Quiet · " + ago(a.last_seen) : "Stale · " + ago(a.last_seen);
    grid.append(
      el(
        "div",
        { class: "agent" + (a.level === "bad" && open ? " stale" : "") },
        el(
          "div",
          { class: "agent-head" },
          avatar(a.name, a.level, true),
          el("div", {}, el("div", { class: "agent-name", text: a.name }), el("div", { class: "agent-sub", title: absTime(a.last_seen), text: (a.user ? a.user + " · " : "") + seenTxt })),
          a.role && a.role !== "worker" ? el("span", { class: "tag agent-role", text: a.role }) : null
        ),
        el(
          "dl",
          { class: "agent-kv" },
          el("dt", { text: "Working on" }),
          el("dd", {}, taskCell),
          el("dt", { text: "Open tasks" }),
          el("dd", { text: String(open) }),
          el("dt", { text: "Boards" }),
          el("dd", { text: [...a.boards].join(", ") || "—" })
        ),
        a.note ? el("div", { class: "agent-note", text: a.note }) : null,
        el("button", { class: "btn btn-ghost btn-sm agent-history-btn", type: "button", text: "View history", onclick: () => openHistoryForAgent(a.name) })
      )
    );
  }
  const page = el(
    "div",
    { class: "page" },
    el("div", { class: "page-head" }, el("div", {}, el("h1", { text: "Agents" }), el("p", { text: `${counts.active} active, ${counts.stale} stale. Agents go stale after ${Math.round((src.stale_secs || 900) / 60)} minutes without a heartbeat.` })), headRight),
    list.length ? grid : el("div", { class: "list" }, el("div", { class: "empty" }, el("h2", { text: counts.all ? "No agents match" : "No agents yet" }), el("p", { text: counts.all ? "Try another filter." : "Agents appear here after their first claim or heartbeat." })))
  );
  v.replaceChildren(page);
}

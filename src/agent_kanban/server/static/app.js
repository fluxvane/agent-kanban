"use strict";
/* New task and help dialogs, keyboard shortcuts, live updates (SSE, polling fallback), and init. Loaded last of
   the app-*.js files (see app-base.js); auth.js loads before them, tokens.js after. */

// ---------------------------------------------------------------- new task + help
// The list of a select opens as wide as its longest option: a title is cut to what still tells tasks apart.
const shortTitle = (title) => (title.length > 64 ? title.slice(0, 63).trimEnd() + "…" : title);

// `parent`: a task row to create the new task under (the drawer's "Add child"); it fixes the board.
function newTaskModal(parent) {
  const choices = visibleBoards();
  if (!choices.length) return fail(new Error("No boards yet"));
  const last = store.get("ak-last-board", "");
  const initial = parent ? parent.board : state.board !== "*" ? state.board : choices.some((b) => b.name === last) ? last : choices[0].name;

  const title = el("input", { class: "modal-title-in", placeholder: "Task title", "aria-label": "Title", required: true, autofocus: true });
  // Images paste/drop into a staged queue here: they upload after /api/add answers (upload needs the task id).
  const descField = mdField({
    cls: "modal-desc-in",
    label: "Description",
    placeholder: "Describe the work. Agents read this as data, so be specific. Markdown, images (paste or drop).",
    rows: 5,
    staged: canUpload(),
  });
  const TEMPLATES = {
    bug: "## What happens\n\n## Expected\n\n## Steps\n1. \n\n## Evidence\n",
    story: "## Goal\n\n## Acceptance criteria\n- [ ] \n\n## Notes\n",
    investigation: "## Question\n\n## Findings\n\n## Evidence\n",
  };
  const tplSel = el("select", { "aria-label": "Template" }, el("option", { value: "", text: "Template" }), Object.keys(TEMPLATES).map((k) => el("option", { value: k, text: k[0].toUpperCase() + k.slice(1) })));
  tplSel.addEventListener("change", () => {
    const body = TEMPLATES[tplSel.value];
    tplSel.value = "";
    if (!body) return;
    descField.setValue(descField.value().trim() ? descField.value().replace(/\s*$/, "") + "\n\n" + body : body);
    descField.focus();
  });
  const boardSel = el("select", { "aria-label": "Board" }, choices.map((b) => el("option", { value: b.name, text: b.name })));
  boardSel.value = initial;
  const laneSel = el("select", { "aria-label": "Lane" });
  const fillLanes = () => {
    const lanes = lanesFor(boardSel.value);
    laneSel.replaceChildren(...lanes.map((l) => el("option", { value: l, text: l })));
    laneSel.value = lanes.includes("worker") ? "worker" : lanes[0];
  };
  fillLanes();
  boardSel.addEventListener("change", fillLanes);
  const prioSel = el("select", { "aria-label": "Priority" }, [1, 2, 3].map((n) => el("option", { value: n, text: PRIO_LABEL[n] })));
  prioSel.value = "2";
  const repo = el("input", { placeholder: "optional", "aria-label": "Repo" });
  const due = el("input", { type: "date", "aria-label": "Deadline" });
  // Where the task starts: To do (agents may claim it now), Human (for a person) or the backlog (later). Opened from the
  // Backlog tab, the dialog parks by default.
  const statusSel = el("select", { "aria-label": "Add to" }, ["todo", HUMAN, BACKLOG].map((s) => el("option", { value: s, text: label(s) })));
  statusSel.value = state.tab === "backlog" ? BACKLOG : "todo";
  const submit = el("button", { class: "btn btn-primary", type: "submit", text: "Create task" });

  // Parent and type: the parent's type decides which types the new task may take (epic > story/task/bug > subtask).
  const parentSel = el("select", { "aria-label": "Parent" });
  const typeSel = el("select", { "aria-label": "Type" });
  const parents = () => {
    const rows = (data ? data.tasks : []).filter((t) => t.board === boardSel.value && !CLOSED.has(t.status) && childTypes(t).length);
    if (parent && !rows.some((t) => t.id === parent.id)) rows.unshift(parent);
    return rows.sort((a, b) => TYPES.indexOf(typeOf(a)) - TYPES.indexOf(typeOf(b)) || a.id - b.id);
  };
  const fillParents = () => {
    const keep = parentSel.value || (parent ? String(parent.id) : "");
    const rows = parents();
    parentSel.replaceChildren(el("option", { value: "", text: "None" }), ...rows.map((t) => el("option", { value: t.id, title: t.title, text: `${TYPE_META[typeOf(t)].label} #${t.id} ${shortTitle(t.title)}` })));
    parentSel.value = rows.some((t) => String(t.id) === keep) ? keep : "";
    fillTypes();
  };
  const fillTypes = () => {
    const p = parents().find((t) => String(t.id) === parentSel.value) || null;
    const keep = typeSel.value;
    const types = childTypes(p);
    typeSel.replaceChildren(...types.map((t) => el("option", { value: t, text: TYPE_META[t].label })));
    typeSel.value = types.includes(keep) ? keep : types[0];
  };
  boardSel.addEventListener("change", fillParents);
  parentSel.addEventListener("change", fillTypes);
  fillParents();
  if (parent) boardSel.disabled = true;
  const assist = smartCreate({ title, descField, typeSel, board: () => boardSel.value, onBusy: (on) => (submit.disabled = on) });

  const form = el(
    "form",
    { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": "New task" },
    el("div", { class: "modal-head" }, el("h2", { text: parent ? `New child of #${parent.id}` : "New task" }), el("span", { class: "spacer" }), el("button", { class: "icon-btn", type: "button", "aria-label": "Close", onclick: () => closeModal(false) }, icon("x"))),
    el(
      "div",
      { class: "modal-body" },
      title,
      descField.root,
      assist && assist.root,
      el(
        "div",
        { class: "modal-opts" },
        el("label", { class: "opt" }, "Add to", statusSel),
        el("label", { class: "opt" }, "Template", tplSel),
        el("label", { class: "opt" }, "Type", typeSel),
        el("label", { class: "opt" }, "Parent", parentSel),
        el("label", { class: "opt" }, "Board", boardSel),
        el("label", { class: "opt" }, "Lane", laneSel),
        el("label", { class: "opt" }, "Priority", prioSel),
        el("label", { class: "opt" }, "Deadline", due),
        el("label", { class: "opt" }, "Repo", repo)
      )
    ),
    el("div", { class: "modal-foot" }, el("span", { class: "save-hint", text: "⌘↵ to create · Esc to cancel" }), submit)
  );
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (assist && assist.busy()) return; // ⌘↵ while the model writes
    if (!title.value.trim()) return title.focus();
    submit.disabled = true;
    let created = null; // set once /api/add answers: from then on the modal is spent, never resubmittable
    try {
      // staged image marks can't persist: the create stores the text without them, the flush patches it back in
      const body = { title: title.value.trim(), description: descField.clean(), board: boardSel.value, lane: laneSel.value, priority: +prioSel.value, repo: repo.value.trim(), type: typeSel.value, status: statusSel.value };
      if (due.value) body.due_date = due.value;
      if (parentSel.value) body.parent_id = +parentSel.value;
      created = await post("/api/add", body);
      const t = created;
      if (descField.stagedCount()) {
        submit.textContent = "Uploading images…";
        const { text, failed } = await descField.flushStaged((f) => uploadImage(t.id, f));
        await post("/api/update", { id: t.id, description: text });
        if (failed) toast(`${failed} image${failed === 1 ? "" : "s"} failed to upload — add ${failed === 1 ? "it" : "them"} in the task panel`, "err");
      }
      store.set("ak-last-board", boardSel.value);
      closeModal(true);
      toast(`Created ${TYPE_META[typeOf(t)].label.toLowerCase()} #${t.id}` + (t.status === BACKLOG ? " in the backlog" : ""));
      scheduleRefresh(0);
    } catch (err) {
      if (created) {
        // the task exists, only the image upload failed: close and point at it instead of offering a
        // second submit, which would create a duplicate
        closeModal(true);
        toast(`Created #${created.id}, but uploading its images failed (${err.message || err}) — add them in the task panel`, "err");
        scheduleRefresh(0);
      } else {
        fail(err);
        submit.disabled = false;
        submit.textContent = "Create task";
      }
    }
  });
  form.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) form.requestSubmit();
  });
  openModal(form);
}
$("#new-btn").addEventListener("click", () => newTaskModal());

function helpModal() {
  const rows = [
    ["Search tasks", ["/"]],
    ["New task", ["n"]],
    [TABS.slice(0, 9).map(([, text]) => text).join(" · "), TABS.slice(0, 9).map((_, i) => i + 1)],
    ["Calendar", ["c"]],
    ["Manage boards", ["b"]],
    ["Open focused card", ["Enter"]],
    ["Save description / note", ["⌘", "↵"]],
    ["Close panel or dialog", ["Esc"]],
    ["Show this help", ["?"]],
  ];
  openModal(
    el(
      "div",
      { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": "Keyboard shortcuts" },
      el("div", { class: "modal-head" }, el("h2", { text: "Keyboard shortcuts" }), el("span", { class: "spacer" }), el("button", { class: "icon-btn", type: "button", "aria-label": "Close", onclick: () => closeModal(false) }, icon("x"))),
      el("dl", { class: "shortcuts" }, rows.flatMap(([d, keys]) => [el("dt", { text: d }), el("dd", {}, keys.map((k) => el("kbd", { text: k })))]))
    )
  );
}
$("#help-btn").addEventListener("click", helpModal);

document.addEventListener("keydown", (e) => {
  const a = document.activeElement;
  const typing = a && (/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName) || a.isContentEditable);
  if (e.key === "Escape") {
    if (!$("#modal").hidden) return closeModal(false);
    if ($("#app").classList.contains("side-open")) return closeSide();
    if (a === $("#f-q")) {
      a.blur();
      return;
    }
    if (state.task && !typing) return closeDrawer();
    if (state.task && typing) return a.blur();
    if (state.panel && !typing) return closeBoardPanel();
    if (state.panel && typing) return a.blur();
    return;
  }
  if (typing || e.metaKey || e.ctrlKey || e.altKey || !$("#modal").hidden) return;
  if (e.key === "/") {
    e.preventDefault();
    focusSearch();
  } else if (e.key === "n") {
    e.preventDefault();
    newTaskModal();
  } else if (e.key === "b") {
    e.preventDefault();
    switchTab("boards");
  } else if (e.key === "c") {
    e.preventDefault();
    switchTab("calendar");
  } else if (e.key === "?") {
    e.preventDefault();
    helpModal();
  } else if (/^[1-9]$/.test(e.key) && TABS[e.key - 1]) {
    switchTab(TABS[e.key - 1][0]); // the number of its place in the tab bar
  }
});

// ---------------------------------------------------------------- live updates
let sse = null;
let sseErrors = 0;
let pollTimer = null;
function startPolling() {
  if (pollTimer) return;
  setLive("poll");
  pollTimer = setInterval(() => refresh().catch(() => {}), 10000);
}
function startStream() {
  if (!window.EventSource) return startPolling();
  sse = new EventSource("/api/stream");
  sse.addEventListener("changed", () => {
    flash($("#live"), "ping", 800); // something just happened on the board
    scheduleRefresh();
  });
  // Heartbeat-only events: refresh presence/leases at most every 30s.
  sse.addEventListener("presence", () => schedulePresenceRefresh());
  sse.onopen = () => {
    sseErrors = 0;
    setLive("live");
    // a healthy stream repairs whatever the first load failed to fetch
    scheduleRefresh(0);
  };
  sse.onerror = () => {
    sseErrors += 1;
    if (sseErrors >= 3) {
      sse.close();
      startPolling();
    } else setLive("connecting");
  };
}

// ticking labels: countdowns every second, relative times every 30s
setInterval(() => {
  for (const w of $$(".lease[data-exp]")) tickLease(w);
  for (const s of $$(".until[data-until]")) s.textContent = "Resumes in " + dur(+s.dataset.until - now());
}, 1000);
setInterval(() => {
  for (const s of $$(".ago[data-ts]")) s.textContent = ago(+s.dataset.ts);
}, 30000);
// the metrics of the dashboard are expensive on a busy board and change slowly: refetch only every
// 60s while their tab is open (not on every SSE "changed")
setInterval(() => {
  if (state.tab === "dashboard" && !document.hidden) loadDashboard().then(render).catch(() => {});
}, 60000);

// ---------------------------------------------------------------- init
for (const n of $$("[data-icon]")) n.replaceChildren(icon(n.dataset.icon));
const tabFromURL = readURL();
$("#f-q").value = state.q;
syncSearchOpen();
render();

let booted = false;
function finishBoot() {
  if (booted) return;
  booted = true;
  if (!tabFromURL && needs && needs.total > 0) state.tab = "needs";
  // pin the resolved tab so a reload lands back on it (bare URL =
  // first visit, the only case the Inbox auto-switch may fire)
  writeURL();
  render();
  if (state.panel) openBoardPanel(state.panel);
  else if (state.task) openDrawer(state.task);
  if (state.tab === "boards") openBoardsManager();
  if (state.tab === "dashboard") loadDashboard().then(render).catch(fail);
  if (state.tab === "admin" && !usageData) loadUsage();
  // a reload lands back on the pinned tab: History must fetch its own payload or it stays on the skeleton
  if (state.tab === "history" && !historyData) loadHistory().then(render).catch(fail);
}
// the first successful refresh finishes the boot — also after a retried first load
afterFirstRefresh = finishBoot;

loadMeta()
  .then(() => refresh())
  .then(finishBoot)
  .catch((e) => {
    fail(e);
    // a failed first load must not strand the skeletons: retry until it lands
    scheduleRefresh(3000);
  });
startStream();

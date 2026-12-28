"use strict";
/* The task drawer: timeline, inline edits, image paste/drop upload. */

// ---------------------------------------------------------------- drawer
const EVENT = {
  created: ["plus", "", "created the task"],
  claimed: ["play", "accent", "claimed the task"],
  reclaimed: ["play", "accent", "re-claimed the task"],
  note: ["message", "", "left a note"],
  heartbeat: ["pulse", "", "sent a heartbeat"],
  mr: ["pr", "accent", "linked a merge request"],
  link: ["link", "", "added a link"],
  report: ["file", "good", "posted a report"],
  lease_expired: ["alert", "bad", "lease expired — still held, needs a heartbeat or a force-claim"],
  stolen: ["play", "warn", "force-claimed from another agent"],
  resumed_from_pause: ["pause", "warn", "pause ended — task returned to To do"],
  blocker_kind: ["alert", "warn", "set the blocker reason"],
  redacted: ["shield", "warn", "had secrets redacted"],
  release: ["flag", "accent", "changed the release"],
  due_date: ["calendar-days", "accent", "changed the deadline"],
  session_end: ["x", "", "ended their session"],
  deps: ["link", "", "changed the dependencies"],
  title: ["file", "", "renamed the task, which was"],
  description: ["file", "", "edited the description"],
  parent: ["link", "", "changed the parent"],
};
const linkIcon = (kind) =>
  kind === "pr" || kind === "mr" ? "pr" : kind === "file" ? "file" : "link";
const STATUS_TONE = { done: "good", blocked: "bad", paused: "warn", review: "accent", in_progress: "accent", cancelled: "" };

// Live updates of the open task: events newer than the last paint slide in, a status change bumps the pill.
let drawerSeen = { task: null, ts: 0, status: "" };
let drawerFreshTs = Infinity; // events after this timestamp are new in the paint being built

function eventNode(e, task) {
  let [ic, tone, text] = EVENT[e.kind] || ["arrow", "", e.kind];
  if (e.kind.startsWith("status:")) {
    const s = e.kind.slice(7);
    ic = s === "done" ? "check" : s === "paused" ? "pause" : "arrow";
    tone = STATUS_TONE[s] || "";
    text = "moved it to " + label(s);
  }
  const msg = e.kind === "created" && e.message === task.title ? "" : e.message;
  return el(
    "div",
    { class: "ev" + (e.ts > drawerFreshTs ? " ev-new" : ""), "data-tone": tone },
    el("span", { class: "ev-icon" }, icon(ic)),
    el(
      "div",
      {},
      el("div", { class: "ev-line" }, el("b", { text: e.agent || "system" }), " " + text, el("span", { class: "ev-time", title: absTime(e.ts), text: ago(e.ts) })),
      msg && e.kind === "description" ? el("details", {}, el("summary", { text: "Previous text" }), md(msg, "ev-msg")) : msg ? md(msg, "ev-msg") : null
    )
  );
}
function timeline(events, task) {
  const wrap = el("div", { class: "timeline" });
  let i = 0;
  while (i < events.length) {
    const e = events[i];
    if (e.kind === "heartbeat") {
      let j = i;
      while (j < events.length && events[j].kind === "heartbeat" && events[j].agent === e.agent) j++;
      if (j - i > 1) {
        const n = j - i - 1;
        const hidden = el("div", { hidden: true }, events.slice(i + 1, j).map((x) => eventNode(x, task)));
        const btn = el("button", { class: "linkish ev-more", type: "button", text: `Show ${n} more heartbeat${n === 1 ? "" : "s"}` });
        btn.addEventListener("click", () => {
          hidden.hidden = !hidden.hidden;
          btn.textContent = hidden.hidden ? `Show ${n} more heartbeat${n === 1 ? "" : "s"}` : "Hide heartbeats";
        });
        wrap.append(eventNode(e, task), el("div", { class: "ev" }, el("span"), el("div", {}, btn)), hidden);
        i = j;
        continue;
      }
    }
    wrap.append(eventNode(e, task));
    i++;
  }
  return wrap;
}

// Image upload helpers (UPLOAD_TYPES, canUpload, imageFiles, shrinkImage, uploadImage, autosize) live in mdfield.js.
function drawerEditing() {
  const a = document.activeElement;
  return !!(a && $("#drawer").contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName));
}
// "Epic #12 Login › Story #14 SSO": each step opens that task.
function breadcrumb(t) {
  const anc = t.ancestors || [];
  if (!anc.length) return t.parent_id ? el("span", { text: "#" + t.parent_id }) : null;
  const out = el("nav", { class: "crumbs", "aria-label": "Parents" });
  anc.forEach((a, i) => {
    if (i) out.append(el("span", { class: "crumb-sep", text: "›", "aria-hidden": "true" }));
    out.append(el("button", { class: "crumb", type: "button", title: `Open #${a.id}`, onclick: () => openDrawer(a.id) }, typeIcon(a.type || "task"), el("span", { text: `#${a.id} ${a.title}` })));
  });
  return out;
}
function childrenSection(t) {
  const kids = t.children || [];
  const canAdd = childTypes(t).length && !CLOSED.has(t.status);
  if (!kids.length && !canAdd) return null;
  const noun = typeOf(t) === "epic" ? "Issues in this epic" : "Subtasks";
  const add = canAdd ? el("button", { class: "btn btn-sm", type: "button", onclick: () => newTaskModal(t) }, icon("plus", "sm"), el("span", { text: typeOf(t) === "epic" ? "Add issue" : "Add subtask" })) : null;
  const list = el(
    "ul",
    { class: "child-list" },
    kids.map((c) =>
      el(
        "li",
        {},
        el("button", { class: "child-row", type: "button", title: `Open #${c.id}`, onclick: () => openDrawer(c.id) }, typeIcon(c.type || "task"), el("span", { class: "card-id", text: "#" + c.id }), el("span", { class: "child-title", text: c.title }), statusPill(c.status))
      )
    )
  );
  return el(
    "div",
    { class: "section" },
    el("div", { class: "section-head" }, el("h3", { text: noun }), t.progress ? progressBar(t.progress) : null, el("span", { class: "spacer" }), add),
    kids.length ? list : el("p", { class: "save-hint", text: "None yet." })
  );
}

// The plans and notes linked to this task, its parent or its epic: what an agent is shown when it claims the task.
function docsSection(t) {
  if (!(t.docs || []).length) return null;
  const row = (d) =>
    el("li", {}, el("button", { class: "child-row", type: "button", title: `Open ${d.slug}`, onclick: () => openDoc(d.board, d.slug) }, icon("file", "sm"), el("span", { class: "child-title", text: d.title }), docKindTag(d.kind)));
  return el("div", { class: "section" }, el("div", { class: "section-head" }, el("h3", { text: "Docs" })), el("ul", { class: "child-list" }, t.docs.map(row)));
}

async function save(id, fields, okMsg) {
  try {
    await post("/api/update", { id, ...fields });
    if (okMsg) toast(okMsg);
    scheduleRefresh(0);
    return true;
  } catch (e) {
    fail(e);
    return false;
  }
}

let drawerReturnFocus = null;
async function renderDrawer(id, quiet) {
  const d = $("#drawer");
  let t;
  try {
    t = await api("/api/task/" + id + "?events_limit=500");
  } catch (e) {
    if (quiet) return;
    d.replaceChildren(drawerBar(null, id), el("div", { class: "d-body" }, el("div", { class: "empty" }, el("h2", { text: `Task #${id} not found` }), el("p", { text: e.message }))));
    return;
  }
  if (state.task !== id || (quiet && drawerEditing())) return;
  const scroll = $(".d-body", d) ? $(".d-body", d).scrollTop : 0;
  const fresh = quiet && drawerSeen.task === id && motionOK() ? drawerSeen : null;
  drawerFreshTs = fresh ? fresh.ts : Infinity;
  if (t._archived) {
    // Pruned from the live DB by gc: every editable control here posts to
    // /api/update, which does SELECT ... WHERE id=? and fails with "task not
    // found" for a row that no longer exists. Render a read-only summary
    // instead of the normal editable body.
    const body = el(
      "div",
      { class: "d-body" },
      el("div", { class: "d-status" }, statusPill(t.status), el("span", { class: "tag", title: "pruned from the live DB by gc; read from the archive", text: "archived — read only" })),
      el("h2", { class: "d-title-ro", text: t.title }),
      el(
        "dl",
        { class: "props" },
        el("dt", { text: "Assignee" }),
        el("dd", { text: t.assignee || "\u2014" }),
        el("dt", { text: "Lane" }),
        el("dd", {}, laneTag(t.lane)),
        el("dt", { text: "Board" }),
        el("dd", { text: t.board }),
        t.repo ? el("dt", { text: "Repo" }) : null,
        t.repo ? el("dd", {}, el("span", { class: "tag repo", text: t.repo })) : null,
        el("dt", { text: "Updated" }),
        el("dd", { title: absTime(t.updated_at), text: ago(t.updated_at) })
      ),
      t.description ? el("div", { class: "section" }, el("div", { class: "section-head" }, el("h3", { text: "Description" })), md(t.description, "d-desc-view")) : null,
      (t.links || []).length
        ? el(
            "div",
            { class: "section" },
            el("div", { class: "section-head" }, el("h3", { text: "Links" })),
            el(
              "div",
              { class: "link-list" },
              (t.links || []).map((l) => el("div", { class: "link-item" }, el("span", { class: "k", title: l.kind }, icon(linkIcon(l.kind), "sm")), l.url ? el("a", { href: l.url, target: "_blank", rel: "noopener noreferrer", text: l.label, title: l.url }) : el("span", { class: "t", text: l.label })))
            )
          )
        : null,
      t.report ? el("div", { class: "section" }, el("div", { class: "section-head" }, el("h3", { text: "Report" })), md(t.report, "report")) : null,
      gallerySection(id),
      el("div", { class: "section" }, el("div", { class: "section-head" }, el("h3", { text: "Activity" }), el("span", { class: "save-hint", text: `${(t.events || []).length} events` })), timeline(t.events || [], t))
    );
    d.replaceChildren(drawerBar(t, id), body);
    body.scrollTop = scroll;
    return;
  }
  const lanes = (boards.find((b) => b.name === t.board) || { lanes: [] }).lanes.slice();
  if (!lanes.includes(t.lane)) lanes.push(t.lane);
  const p = t.assignee ? presence.get(t.assignee) : null;

  // title
  const title = el("textarea", { class: "d-title", rows: 1, "aria-label": "Title", value: t.title });
  autosize(title);
  title.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      title.blur();
    } else if (e.key === "Escape") {
      title.value = t.title;
      title.blur();
    }
  });
  title.addEventListener("blur", () => {
    const v = title.value.trim();
    if (v && v !== t.title) save(id, { title: v }, "Title updated");
    else title.value = t.title;
  });

  // move-to buttons
  const moves = el("div", { class: "d-status" }, statusPill(t.status), el("span", { class: "lbl", text: "Move to" }));
  for (const s of validTargets(t.status)) {
    const b = el("button", { class: "move-btn", type: "button", "data-status": s, text: label(s) });
    b.addEventListener("click", async () => {
      let kind = null;
      if (s === "blocked") {
        kind = await blockerKindDialog();
        if (!kind) return;
      }
      save(id, kind ? { status: s, blocker_kind: kind } : { status: s }, `Moved #${id} to ${label(s)}`);
    });
    moves.append(b);
  }

  // contextual alerts
  const alerts = [];
  if (isStaleHolder(t)) {
    const rel = el("button", { class: "btn btn-sm btn-danger", type: "button", text: "Release to To do" });
    rel.addEventListener("click", () => save(id, { status: "todo" }, `#${id} released`));
    alerts.push(el("div", { class: "d-alert bad" }, icon("userx"), el("div", {}, el("div", { text: `${t.assignee} hasn't sent a heartbeat since ${ago(p.last_seen)}.` }), el("div", { text: "If it crashed, release the task so another agent can pick it up." })), rel));
  }
  if (t.status === BACKLOG) {
    const go = el("button", { class: "btn btn-sm", type: "button", text: "Move to To do" });
    go.addEventListener("click", () => save(id, { status: "todo" }, `Moved #${id} to To do`));
    alerts.push(el("div", { class: "d-alert planned" }, icon("calendar"), el("div", {}, el("div", { text: "In the backlog: planned for later." }), el("div", { text: "Agents will not pick it up until it moves to To do." })), go));
  }
  if (t.status === HUMAN) {
    const asked = (t.events || []).find((e) => e.kind === "status:human" && e.message); // newest first
    const go = el("button", { class: "btn btn-sm btn-primary", type: "button", text: "Answer" });
    go.addEventListener("click", async () => {
      const note = await answerDialog(t, asked && asked.message);
      if (note) save(id, { status: "todo", note }, `#${id} answered, back in To do`);
    });
    alerts.push(el("div", { class: "d-alert human" }, icon("message"), el("div", { class: "grow" }, el("div", { text: asked ? `${asked.agent} asks:` : "Waiting for a person." }), asked ? el("div", { class: "human-q", text: asked.message }) : null), go));
  }
  if (t.status === "paused" && t.paused_until)
    alerts.push(el("div", { class: "d-alert warn" }, icon("pause"), el("div", {}, el("span", { class: "until", "data-until": t.paused_until, text: "Resumes in " + dur(t.paused_until - now()) }), ` (${absTime(t.paused_until)})` + (t.resume_hint ? ` · will be handed back to ${t.resume_hint}` : ""))));
  if (t.reaped_at && t.status === "todo" && now() - t.reaped_at < 86400)
    alerts.push(el("div", { class: "d-alert info" }, icon("rotate"), el("div", { text: `Returned to the queue ${ago(t.reaped_at)}. Check the last note below before handing it out again.` })));
  if (t.blocked_by && t.blocked_by.length)
    alerts.push(el("div", { class: "d-alert warn" }, icon("alert"), el("div", { text: `Blocked by ${t.blocked_by.map((d) => "#" + d).join(", ")} — claim is held until dependencies are done.` })));
  if (t.stale)
    alerts.push(el("div", { class: "d-alert bad" }, icon("alert"), el("div", { text: `Lease expired ${ago(t.reaped_at)}, still held by ${t.assignee || "?"}. A different agent needs claim(force=true)/--force to take it over.` })));

  // properties
  const assignee = el("input", { class: "field", value: t.assignee || "", placeholder: "Unassigned", list: "agent-names", "aria-label": "Assignee", size: 16 });
  const commitAssignee = () => {
    const v = assignee.value.trim();
    if (v !== (t.assignee || "")) save(id, { assignee: v }, v ? `Assigned to ${v}` : "Unassigned");
  };
  assignee.addEventListener("change", commitAssignee);
  assignee.addEventListener("keydown", (e) => {
    if (e.key === "Enter") assignee.blur();
  });
  const names = el("datalist", { id: "agent-names" }, [...presence.keys()].sort().map((n) => el("option", { value: n })));

  const prioSel = el("select", { class: "field", "aria-label": "Priority" }, [1, 2, 3].map((n) => el("option", { value: n, text: `${PRIO_LABEL[n]} (p${n})` })));
  prioSel.value = String(t.priority);
  prioSel.addEventListener("change", () => save(id, { priority: +prioSel.value }, "Priority updated"));
  const laneSel = el("select", { class: "field", "aria-label": "Lane" }, lanes.map((l) => el("option", { value: l, text: l })));
  laneSel.value = t.lane;
  laneSel.addEventListener("change", () => save(id, { lane: laneSel.value }, "Lane updated"));

  const types = allowedTypes(t);
  if (!types.includes(typeOf(t))) types.unshift(typeOf(t));
  const typeSel = el("select", { class: "field", "aria-label": "Type" }, types.map((x) => el("option", { value: x, text: TYPE_META[x].label })));
  typeSel.value = typeOf(t);
  typeSel.addEventListener("change", () => save(id, { type: typeSel.value }, `#${id} is now a ${TYPE_META[typeSel.value].label.toLowerCase()}`));

  // dependencies: each one can be removed, more can be added by id
  const depIds = t.depends_on || [];
  const depIn = el("input", { class: "input dep-in", placeholder: "Task id", "aria-label": "Add dependency", inputmode: "numeric" });
  const addDeps = async () => {
    const ids = depIn.value.split(/[\s,#]+/).filter(Boolean).map(Number);
    if (!ids.length) return;
    depIn.blur(); // a focused input holds back the redraw that shows the new dependency
    if (await save(id, { add_depends_on: ids }, "Dependency added")) depIn.value = "";
  };
  depIn.addEventListener("keydown", (e) => {
    if (e.key === "Enter") addDeps();
  });
  const depList = depIds.map((d) =>
    el(
      "span",
      { class: "dep" },
      el("button", { class: "linkish", type: "button", text: "#" + d, title: `Open #${d}`, onclick: () => openDrawer(d) }),
      el("button", { class: "icon-btn", type: "button", "aria-label": `Remove dependency #${d}`, title: `Remove dependency #${d}`, onclick: () => save(id, { remove_depends_on: [d] }, "Dependency removed") }, icon("x", "sm"))
    )
  );
  const releaseSel = releaseSelect(t);

  const props = el(
    "dl",
    { class: "props" },
    el("dt", { text: "Type" }),
    el("dd", {}, typeIcon(typeOf(t)), typeSel),
    t.parent_id ? el("dt", { text: "Parent" }) : null,
    t.parent_id ? el("dd", {}, breadcrumb(t)) : null,
    el("dt", { text: "Assignee" }),
    el("dd", {}, t.assignee ? avatar(t.assignee, p ? p.level : null) : null, assignee, names),
    el("dt", { text: "Priority" }),
    el("dd", {}, prio(t.priority), prioSel),
    el("dt", { text: "Deadline" }),
    el("dd", {}, dueField(t), isOverdue(t) ? el("span", { class: "tag due-tag late", text: "Overdue" }) : null),
    el("dt", { text: "Lane" }),
    el("dd", {}, laneSel),
    el("dt", { text: "Board" }),
    el("dd", { text: t.board }),
    el("dt", { text: "Release" }),
    el("dd", {}, releaseSel),
    t.repo ? el("dt", { text: "Repo" }) : null,
    t.repo ? el("dd", {}, el("span", { class: "tag repo", text: t.repo })) : null,
    t.blocker_kind ? el("dt", { text: "Blocker" }) : null,
    t.blocker_kind ? el("dd", {}, el("span", { class: "tag", text: t.blocker_kind })) : null,
    t.worktree ? el("dt", { text: "Worktree" }) : null,
    t.worktree ? el("dd", { text: t.worktree }) : null,
    el("dt", { text: "Depends on" }),
    el("dd", { class: "deps" }, depList, depIn, el("button", { class: "btn btn-sm", type: "button", text: "Add", onclick: addDeps })),
    (t.blocking || []).length ? el("dt", { text: "Blocking" }) : null,
    (t.blocking || []).length ? el("dd", { text: t.blocking.map((d) => "#" + d).join(", ") }) : null,
    el("dt", { text: "Created" }),
    el("dd", { title: absTime(t.created_at), text: `${ago(t.created_at)} by ${t.created_by || "?"}` }),
    el("dt", { text: "Updated" }),
    el("dd", { title: absTime(t.updated_at), text: ago(t.updated_at) }),
    LEASED.has(t.status) && t.lease_expires_at ? el("dt", { text: "Lease" }) : null,
    LEASED.has(t.status) && t.lease_expires_at ? el("dd", {}, el("div", { class: "grow" }, leaseEl(t))) : null
  );

  // description
  const descField = mdField({
    cls: "d-desc",
    label: "Description",
    placeholder: canUpload() ? "Add a description… (paste or drop images)" : "Add a description…",
    value: t.description || "",
    maxHeight: Math.round(window.innerHeight * 0.5),
    uploader: canUpload() ? (f) => uploadImage(id, f) : null,
    // an upload that finishes after the editor lost focus saves then (the focusout skipped it to keep the placeholder out)
    onUploadsDone: () => !descField.root.contains(document.activeElement) && commitDesc(),
  });
  const desc = descField.textarea;
  desc.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) desc.blur();
  });
  const descView = t.description ? md(t.description, "d-desc-view") : null;
  const descEdit = el("button", { class: "btn btn-ghost btn-sm", type: "button", text: "Edit", hidden: !descView });
  const editDesc = () => {
    descView.hidden = descEdit.hidden = true;
    descField.root.hidden = false;
    descField.focus();
  };
  if (descView) {
    descField.root.hidden = true;
    descEdit.addEventListener("click", editDesc);
    descView.addEventListener("dblclick", editDesc);
  }
  const commitDesc = () => {
    if (desc.value !== (t.description || "")) save(id, { description: desc.value }, "Description saved");
    else if (descView) {
      descField.root.hidden = true;
      descView.hidden = descEdit.hidden = false;
    }
  };
  // save when focus leaves the editor for good; clicks inside (toolbar, tabs) keep editing
  descField.root.addEventListener("focusout", (e) => {
    if (e.relatedTarget && descField.root.contains(e.relatedTarget)) return;
    if (!descField.busy()) commitDesc();
  });

  // links
  const linkList = el(
    "div",
    { class: "link-list" },
    (t.links || []).map((l) =>
      el(
        "div",
        { class: "link-item" },
        el("span", { class: "k", title: l.kind }, icon(linkIcon(l.kind), "sm")),
        l.url ? el("a", { href: l.url, target: "_blank", rel: "noopener noreferrer", text: l.label, title: l.url }) : el("span", { class: "t", text: l.label }),
        l.state ? el("span", { class: "tag mr-state mr-state-" + l.state, text: l.state }) : null,
        l.pipeline_status ? el("span", { class: "tag mr-pipeline mr-pipeline-" + l.pipeline_status, text: l.pipeline_status }) : null
      )
    )
  );
  const linkIn = el("input", {
    class: "input",
    placeholder: "Paste an MR/PR URL, a file path, or repo!123",
    "aria-label": "Add link",
  });
  const addLink = async () => {
    const v = linkIn.value.trim();
    if (v && (await save(id, { link: v }, "Link added"))) linkIn.value = "";
  };
  linkIn.addEventListener("keydown", (e) => {
    if (e.key === "Enter") addLink();
  });
  const linkBtn = el("button", { class: "btn", type: "button", text: "Add" });
  linkBtn.addEventListener("click", addLink);

  // activity
  const noteField = mdField({
    placeholder: canUpload() ? "Leave a note for the agents… (markdown, images)" : "Leave a note for the agents…",
    label: "Note",
    rows: 2,
    uploader: canUpload() ? (f) => uploadImage(id, f) : null,
  });
  const note = noteField.textarea;
  const noteBtn = el("button", { class: "btn btn-primary btn-sm", type: "button", text: "Comment" });
  const addNote = async () => {
    const v = note.value.trim();
    if (!v || noteField.busy()) return;
    noteBtn.disabled = true;
    try {
      await post("/api/note", { id, note: v });
      noteField.setValue("");
      toast("Note added");
      scheduleRefresh(0);
    } catch (e) {
      fail(e);
    }
    noteBtn.disabled = false;
  };
  noteBtn.addEventListener("click", addNote);
  note.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) addNote();
  });

  const body = el(
    "div",
    { class: "d-body" },
    title,
    moves,
    alerts,
    props,
    el("div", { class: "section" }, el("div", { class: "section-head" }, el("h3", { text: "Description" }), el("span", { class: "save-hint" }, descEdit, " Saves when you click away · ⌘↵")), descView, descField.root),
    gallerySection(id),
    docsSection(t),
    childrenSection(t),
    el("div", { class: "section" }, el("div", { class: "section-head" }, el("h3", { text: "Links" })), linkList, el("div", { class: "link-add" }, linkIn, linkBtn)),
    t.report ? el("div", { class: "section" }, el("div", { class: "section-head" }, el("h3", { text: "Report" })), md(t.report, "report")) : null,
    el(
      "div",
      { class: "section" },
      el("div", { class: "section-head" }, el("h3", { text: "Activity" }), el("span", { class: "save-hint", text: `${(t.events || []).length} events` })),
      el("div", { class: "composer" }, noteField.root, el("div", { class: "composer-foot" }, el("span", { class: "save-hint", text: "Posted as OWNER · ⌘↵" }), noteBtn)),
      timeline(t.events || [], t)
    )
  );
  d.replaceChildren(drawerBar(t, id), body);
  body.scrollTop = scroll;
  if (fresh && fresh.status !== t.status) flash($(".d-status .status-pill", d), "bump", 500);
  drawerSeen = { task: id, ts: Math.max(0, ...(t.events || []).map((e) => e.ts || 0)), status: t.status };
}

function drawerBar(t, id) {
  const close = el("button", { class: "icon-btn", type: "button", "aria-label": "Close (Esc)", title: "Close (Esc)" }, icon("x"));
  close.addEventListener("click", closeDrawer);
  const copy = el("button", { class: "icon-btn", type: "button", "aria-label": "Copy link", title: "Copy link" }, icon("copy"));
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(location.href);
      toast("Link copied");
    } catch {
      fail(new Error("Couldn't copy — copy the address bar instead"));
    }
  });
  return el(
    "div",
    { class: "d-bar" },
    el("div", { class: "d-crumb" }, el("span", { class: "mono", text: "#" + id }), t ? el("span", { text: "·" }) : null, t ? el("span", { text: t.board }) : null),
    el("span", { class: "spacer" }),
    t ? copy : null,
    close
  );
}

function openDrawer(id) {
  if (state.task !== id) drawerReturnFocus = document.activeElement;
  state.task = id;
  writeURL();
  const d = $("#drawer");
  $("#scrim").hidden = false;
  d.hidden = false;
  d.replaceChildren(drawerBar(null, id), el("div", { class: "d-body" }, el("div", { class: "skeleton" }), el("br"), el("div", { class: "skeleton" })));
  $$(".skeleton", d).forEach((s, i) => (s.style.height = i ? "160px" : "28px"));
  renderDrawer(id).then(() => {
    const c = $(".d-bar .icon-btn:last-child", d);
    if (c && !d.contains(document.activeElement)) c.focus();
  });
}
function closeDrawer() {
  if (!state.task) return;
  const a = document.activeElement;
  if (a && $("#drawer").contains(a)) a.blur(); // commit pending edits
  state.task = null;
  writeURL();
  $("#drawer").hidden = true;
  $("#scrim").hidden = true;
  if (drawerReturnFocus && document.contains(drawerReturnFocus)) drawerReturnFocus.focus();
}
$("#scrim").addEventListener("click", closeDrawer);

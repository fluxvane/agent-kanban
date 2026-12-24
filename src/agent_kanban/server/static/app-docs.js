"use strict";
/* The Docs tab: the shared plans, decisions and notes of a board (list, reader, editor, history).
   Backend: GET /api/docs, GET /api/docs/<slug>[?rev=], GET /api/docs/<slug>/revisions, POST and
   DELETE /api/docs/<slug>.
   Loaded after app-boards.js; deep link: ?tab=docs&board=<name>&doc=<slug>.
   Text being written is never lost to a live update: the editor's DOM belongs to the draft and is only re-attached,
   and a doc that changed meanwhile is shown next to it instead of being replaced. */

const DOC_KINDS = { plan: "Plan", decision: "Decision", note: "Note" };
const DOC_STATUSES = { active: "Active", superseded: "Superseded", archived: "Archived" };
const DOCS_PAGE = 50; // rows the list shows at first, and adds with "Show more"
const DOCS_MAX = 500; // the most one answer holds (PAGE_MAX in routes/docs.py)

const docsUI = {
  list: null, // {docs, total} of the last list load
  doc: null, // the open doc, latest revision
  old: null, // an older revision being read
  revs: null, // the history, while it is open
  error: "", // why the first load of this page failed
  gone: false, // the open doc is not there (any more): nothing to ask for until the user goes elsewhere
  limit: DOCS_PAGE,
  filters: { q: "", kind: "", status: "active" },
  draft: null, // see newDraft()
  editing: false, // the draft is on screen (it survives leaving the page)
  seq: 0,
  painted: "", // signature of the last paint: an unchanged live refresh repaints nothing
};

const docPath = (slug, params, rest = "") => `/api/docs/${encodeURIComponent(slug)}${rest}?` + new URLSearchParams(params);
const docKindTag = (kind) => el("span", { class: "tag doc-kind", "data-kind": kind, text: DOC_KINDS[kind] || kind });
const docBtn = (ic, text, onclick, cls = "btn btn-sm") => el("button", { class: cls, type: "button", onclick }, ic ? icon(ic, "sm") : null, text);
const whenEl = (ts) => el("span", { class: "ago", "data-ts": ts, title: absTime(ts), text: ago(ts) });
const docSlug = (title) =>
  title.toLowerCase().replace(/đ/g, "d").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").replace(/[^a-z0-9]+/g, "-").replace(/^-+/, "").slice(0, 80).replace(/-+$/, "");

// A read answered that the doc is missing, or on a board this user no longer sees.
const docIsGone = (e) => /\bnot found\b/.test(e.message || "");

// ---------------------------------------------------------------- data
// Loads what the page shows; also runs after every live refresh. Never throws: a failed refresh keeps the old page.
async function loadDocs() {
  const seq = ++docsUI.seq;
  const board = state.board;
  const { draft, editing } = docsUI;
  const target = editing ? draft : { board, slug: state.doc };
  if (target.board === "*" || (editing ? !target.slug || draft.lost() : docsUI.gone)) return renderDocs();
  try {
    if (target.slug) {
      const got = await apiTagged(docPath(target.slug, { board: target.board }));
      if (seq !== docsUI.seq) return;
      if (editing) return draft.seen(got);
      if (docsUI.revs && docsUI.doc && docsUI.doc.rev !== got.rev) await loadRevisions(got.slug);
      if (seq !== docsUI.seq) return;
      docsUI.doc = got;
    } else {
      const params = { board, limit: docsUI.limit };
      for (const [key, v] of Object.entries(docsUI.filters)) if (v) params[key] = v;
      const got = await apiTagged("/api/docs?" + new URLSearchParams(params));
      if (seq !== docsUI.seq) return;
      docsUI.list = got;
    }
    docsUI.error = "";
  } catch (e) {
    if (seq !== docsUI.seq || e.authRequired) return;
    const gone = !!target.slug && docIsGone(e);
    if (editing) return gone ? draft.lose() : undefined;
    docsUI.error = e.message || String(e);
    docsUI.gone = gone;
  }
  renderDocs();
}
async function loadRevisions(slug) {
  docsUI.revs = (await apiTagged(docPath(slug, { board: state.board }, "/revisions"))).revisions;
}

// ---------------------------------------------------------------- navigation
function leaveDoc() {
  Object.assign(docsUI, { list: null, doc: null, old: null, revs: null, error: "", gone: false, limit: DOCS_PAGE, editing: false });
  state.doc = null;
}
function goDocs(slug) {
  leaveDoc();
  state.doc = slug;
  writeURL();
  $("#view-docs").scrollTop = 0;
  renderDocs();
  loadDocs();
}
const showDocsList = () => goDocs(null);
// Open a doc from anywhere (the task drawer).
function openDoc(board, slug) {
  closeDrawer();
  if (state.board !== board) {
    selectBoard(board);
    $("#f-board").value = board;
  }
  if (state.tab !== "docs") switchTab("docs");
  goDocs(slug);
}

// ---------------------------------------------------------------- render
function renderDocs() {
  const v = $("#view-docs");
  const { draft, editing } = docsUI;
  if (editing) {
    docsUI.painted = "";
    if (v.firstChild !== draft.root) v.replaceChildren(draft.root);
    return;
  }
  const sig = JSON.stringify([state.board, state.doc, docsUI.list, docsUI.doc, docsUI.old, docsUI.revs, docsUI.error, docsUI.gone, draft && draft.name(), state.board === "*" && visibleBoards().map((b) => b.name)]);
  if (sig === docsUI.painted) return;
  docsUI.painted = sig;
  setBusy(v, state.board !== "*" && !docsUI.error && !(state.doc ? docsUI.doc : docsUI.list));
  if (state.doc && state.board !== "*") return keepFocus(v, () => v.replaceChildren(docPage()));
  docsList.paint();
  if (v.firstChild !== docsList.root) v.replaceChildren(docsList.root); // the shell stays: typing in the search survives
}
const docsEmpty = (title, text) => el("div", { class: "empty" }, el("h2", { text: title }), el("p", { text }));

function docRow(d) {
  const main = el(
    "button",
    { class: "doc-row", type: "button", onclick: () => goDocs(d.slug) },
    el("span", { class: "row-title" }, docKindTag(d.kind), el("span", { class: "t", text: d.title }), d.status === "active" ? null : el("span", { class: "tag", text: DOC_STATUSES[d.status] })),
    el("span", { class: "row-meta" }, el("span", { class: "mono", text: d.slug }), el("span", {}, `${d.updated_by} · `, whenEl(d.updated_at)), d.tasks.length ? el("span", { text: `${d.tasks.length} linked task${d.tasks.length === 1 ? "" : "s"}` }) : null),
    (d.matches || []).map((m) => el("span", { class: "doc-match" }, el("span", { class: "mono", text: m.line }), m.text))
  );
  return fk("doc:" + d.slug, main);
}

// The list page. Its shell is built once; paint() only replaces what the data decides.
const docsList = (() => {
  const { filters } = docsUI;
  const reload = () => {
    docsUI.list = null;
    docsUI.limit = DOCS_PAGE;
    renderDocs();
    loadDocs();
  };
  const pick = (key, aria, options) => {
    const s = el("select", { "aria-label": aria }, options.map(([v, text]) => el("option", { value: v, text })));
    s.value = filters[key];
    s.addEventListener("change", () => {
      filters[key] = s.value;
      reload();
    });
    return s;
  };
  const q = el("input", { class: "input", type: "search", placeholder: "Search titles and text", "aria-label": "Search docs" });
  let timer = null;
  q.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      filters.q = q.value.trim();
      docsUI.limit = DOCS_PAGE;
      loadDocs(); // the old rows stay until the new ones are here
    }, 250);
  });
  const bar = el("div", { class: "history-filters" }, q, pick("kind", "Kind", [["", "Any kind"], ...Object.entries(DOC_KINDS)]), pick("status", "Status", [...Object.entries(DOC_STATUSES), ["all", "Any status"]]));
  const add = docBtn("plus", "New doc", () => startDraft(null), "btn");
  const resume = el("div");
  const rows = el("div", { class: "list" });
  const root = el(
    "div",
    { class: "page" },
    el("div", { class: "page-head" }, el("div", {}, el("h1", { text: "Docs" }), el("p", { text: "Plans, decisions and notes. Everyone on the board shares them, and agents see the ones linked to their task." })), add),
    resume,
    bar,
    rows
  );
  const more = (shown, total) => {
    const full = shown >= DOCS_MAX;
    const next = () => {
      docsUI.limit = Math.min(docsUI.limit + DOCS_PAGE, DOCS_MAX);
      loadDocs();
    };
    return el("div", { class: "doc-more" }, el("span", { class: "muted", role: "status", text: `Showing ${shown} of ${total}${full ? ": search to find the others" : ""}` }), full ? null : fk("more", docBtn("", "Show more", next)));
  };
  const paint = () => {
    const all = state.board === "*";
    bar.hidden = add.hidden = all;
    const { draft, list, error } = docsUI;
    resume.replaceChildren(
      ...(draft
        ? [
            el(
              "div",
              { class: "d-alert info" },
              icon("edit"),
              el("div", { class: "grow", text: `Unsaved text: ${draft.name()}` }),
              docBtn("", "Continue", resumeDraft),
              docBtn("", "Discard", async () => (await confirmDiscard()) && renderDocs(), "btn btn-ghost btn-sm")
            ),
          ]
        : [])
    );
    if (all) {
      const boardRow = (b) => el("button", { class: "doc-row", type: "button", onclick: () => selectBoard(b.name) }, el("span", { class: "row-title" }, icon("layers", "sm"), el("span", { class: "t", text: b.name })));
      return rows.replaceChildren(el("p", { class: "doc-pick muted", text: "Docs belong to one board. Choose it:" }), ...visibleBoards().map(boardRow));
    }
    const filtered = filters.q || filters.kind || filters.status !== "active";
    keepFocus(rows, () => {
      if (error) rows.replaceChildren(docsEmpty("Couldn't load the docs", error));
      else if (!list) rows.replaceChildren(...Array.from({ length: 4 }, (_, i) => skEl("div", "row sk-row", [1.2, 1 - (i % 3) * 0.2])));
      else if (list.docs.length) rows.replaceChildren(...list.docs.map(docRow), ...(list.total > list.docs.length ? [more(list.docs.length, list.total)] : []));
      else if (filtered) rows.replaceChildren(docsEmpty("No docs match", "Try other words or filters."));
      else rows.replaceChildren(docsEmpty("No docs yet", "Write a plan here and link it to an epic: every agent that claims a task of that epic sees it."));
    });
  };
  return { root, paint };
})();

// ---------------------------------------------------------------- reader
function docPage() {
  const { doc, old, revs, error, gone } = docsUI;
  const back = fk("back", docBtn("chevron-left", "Docs", showDocsList, "btn btn-ghost btn-sm"));
  if (!doc) {
    const wait = error ? docsEmpty("Can't open this doc", error) : skEl("div", "doc-sk", [1.2, 1, 0.8, 1]);
    return el("div", { class: "page doc-page" }, el("div", { class: "doc-bar" }, back), wait);
  }
  if (gone) {
    const text = `“${doc.title}” was deleted, or you no longer have access to this board.`;
    return el("div", { class: "page doc-page" }, el("div", { class: "doc-bar" }, back), docsEmpty("This doc is gone", text));
  }
  const shown = old || doc;
  // most docs start with their title as a heading: the page shows it already
  const text = shown.body.replace(/^# (.*)\n+/, (line, h) => (h.trim() === shown.title ? "" : line));
  const toggleHistory = async () => {
    try {
      if (revs) Object.assign(docsUI, { revs: null, old: null });
      else await loadRevisions(doc.slug);
      renderDocs();
    } catch (e) {
      fail(e);
    }
  };
  const history = fk("history", docBtn("rotate", "History", toggleHistory));
  history.setAttribute("aria-expanded", String(!!revs));
  const alerts = [];
  if (doc.status === "superseded") alerts.push(el("div", { class: "d-alert warn" }, icon("alert"), el("div", {}, "Replaced by ", el("button", { class: "linkish", type: "button", text: doc.superseded_by, onclick: () => goDocs(doc.superseded_by) }), ". Agents are sent there instead.")));
  if (doc.status === "archived") alerts.push(el("div", { class: "d-alert warn" }, icon("archive"), el("div", { text: "Archived: it may no longer be true, and agents are not shown it." })));
  if (old) {
    alerts.push(
      el(
        "div",
        { class: "d-alert info" },
        icon("clock"),
        el("div", { class: "grow", text: `Revision ${old.rev} of ${doc.rev}` }),
        docBtn("", "Restore this version", () => restoreRevision(doc, old)),
        docBtn("", "Back to the latest", () => ((docsUI.old = null), renderDocs()), "btn btn-ghost btn-sm")
      )
    );
  }
  return el(
    "div",
    { class: "page doc-page" },
    el(
      "div",
      { class: "doc-bar" },
      back,
      el("span", { class: "spacer" }),
      history,
      canAdminBoard(doc.board, doc) ? fk("delete", docBtn("trash", "Delete", () => deleteDoc(doc), "btn btn-sm doc-del")) : null,
      fk("props", docBtn("sliders", "Properties", () => docPropsDialog(doc))),
      fk("edit", docBtn("edit", "Edit", () => startDraft(doc), "btn btn-primary btn-sm"))
    ),
    el("h1", { class: "doc-title", text: shown.title }),
    el("div", { class: "row-meta doc-meta" }, docKindTag(doc.kind), el("span", { class: "mono", text: doc.slug }), el("span", {}, `rev ${shown.rev} · ${shown.updated_by} · `, whenEl(shown.updated_at))),
    alerts,
    revs ? revisionList(doc, old, revs) : null,
    doc.work ? docWork(doc) : null,
    text.trim() ? md(text, "doc-body") : el("p", { class: "muted", text: "This doc has no text yet." })
  );
}
function docWork(doc) {
  const row = (t) =>
    el("li", {}, el("button", { class: "child-row", type: "button", title: `Open #${t.id}`, onclick: () => openDrawer(t.id) }, typeIcon(t.type), el("span", { class: "card-id", text: "#" + t.id }), el("span", { class: "child-title", text: t.title }), statusPill(t.status)));
  return el(
    "details",
    { class: "doc-work", open: doc.work.length <= 8 },
    el("summary", {}, el("span", { text: "Tasks" }), progressBar(doc.progress)),
    el("ul", { class: "child-list" }, doc.work.map(row))
  );
}
function revisionList(doc, old, revs) {
  const shown = old ? old.rev : doc.rev;
  const open = async (r) => {
    try {
      docsUI.old = r.rev === doc.rev ? null : await apiTagged(docPath(doc.slug, { board: doc.board, rev: r.rev }));
      renderDocs();
    } catch (e) {
      fail(e);
    }
  };
  return el(
    "div",
    { class: "list doc-revs", role: "group", "aria-label": "History" },
    revs.map((r) =>
      fk(
        "rev:" + r.rev,
        el(
          "button",
          { class: "doc-row", type: "button", "aria-pressed": String(r.rev === shown), onclick: () => open(r) },
          el("span", { class: "row-meta" }, el("b", { text: `rev ${r.rev}` }), el("span", {}, (r.user && r.user !== r.agent ? `${r.agent} (${r.user})` : r.agent) + " · ", whenEl(r.created_at)), r.summary ? el("span", { text: r.summary }) : null)
        )
      )
    )
  );
}
const redactedNote = (out) => {
  if (out.redacted_lines) toast(`A secret was removed before saving (line ${out.redacted_lines.join(", ")})`, "err");
};
async function writeDoc(slug, body) {
  const out = await post(`/api/docs/${encodeURIComponent(slug)}`, body);
  redactedNote(out);
  return out;
}
async function restoreRevision(doc, old) {
  try {
    await writeDoc(doc.slug, { board: doc.board, title: old.title, body: old.body, base_rev: doc.rev, summary: `Restored revision ${old.rev}` });
    toast(`Restored revision ${old.rev}`);
    docsUI.old = null;
  } catch (e) {
    fail(e);
  }
  loadDocs();
}

async function deleteDoc(doc) {
  const text = `“${doc.title}” is removed for everyone on ${doc.board}: its text and its whole history. This cannot be undone. To only hide it from agents, set its status to Archived in Properties.`;
  if (!(await confirmDialog("Delete this doc for good?", text, "Delete doc", true))) return;
  try {
    await sendJSON("DELETE", `/api/docs/${encodeURIComponent(doc.slug)}`, { board: doc.board });
  } catch (e) {
    fail(e); // it says why, for example that another doc names this one as its replacement
    return loadDocs();
  }
  toast(`Deleted “${doc.title}”`);
  const { draft } = docsUI;
  if (draft && draft.slug === doc.slug && draft.board === doc.board && !draft.dirty()) docsUI.draft = null;
  if (state.doc === doc.slug && state.board === doc.board && !docsUI.editing) showDocsList(); // unless the user went elsewhere
}

// ---------------------------------------------------------------- properties (kind, status, linked tasks)
const parseTaskIds = (text) => {
  const parts = text.split(/[\s,]+/).filter(Boolean);
  if (!parts.every((p) => /^#?[1-9]\d*$/.test(p))) throw new Error("Linked tasks: numbers like 12, 15");
  return [...new Set(parts.map((p) => +p.replace("#", "")))];
};
const kindSelect = (kind) => {
  const s = el("select", { class: "input", "aria-label": "Kind" }, Object.entries(DOC_KINDS).map(([v, text]) => el("option", { value: v, text })));
  s.value = kind;
  return s;
};
const TASKS_HINT = "Link an epic once and agents see the doc on every task under it.";
// What can replace `doc`: the active docs, and what replaces it now even when that is not active any more.
function replacementDocs(doc, active) {
  const others = active.filter((d) => d.slug !== doc.slug);
  const current = doc.superseded_by;
  return current && !others.some((d) => d.slug === current) ? [{ slug: current }, ...others] : others;
}
async function docPropsDialog(doc) {
  let others;
  let capped;
  try {
    const got = await apiTagged("/api/docs?" + new URLSearchParams({ board: doc.board, limit: DOCS_MAX }));
    others = replacementDocs(doc, got.docs);
    capped = got.total > got.docs.length;
  } catch (e) {
    return fail(e);
  }
  const kind = kindSelect(doc.kind);
  const status = el("select", { class: "input" }, Object.entries(DOC_STATUSES).map(([v, text]) => el("option", { value: v, text, disabled: v === "superseded" && !others.length })));
  status.value = doc.status;
  const by = el("select", { class: "input" }, others.map((d) => el("option", { value: d.slug, text: d.title ? `${d.title} (${d.slug})` : d.slug })));
  if (doc.superseded_by) by.value = doc.superseded_by;
  const byRow = fld("Replaced by", by, capped ? el("span", { class: "save-hint", text: `The ${DOCS_MAX} docs changed last` }) : null);
  const sync = () => (byRow.hidden = status.value !== "superseded");
  status.addEventListener("change", sync);
  sync();
  const tasks = el("input", { class: "input", placeholder: "12, 15", value: doc.tasks.join(", ") });
  const form = dialogForm(
    "Doc properties",
    [fld("Kind", kind), fld("Status", status), byRow, fld("Linked tasks", tasks, el("span", { class: "save-hint", text: TASKS_HINT }))],
    [cancelBtn(), el("button", { class: "btn btn-primary", type: "submit", text: "Save" })]
  );
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = {};
    try {
      const ids = parseTaskIds(tasks.value);
      const add = ids.filter((id) => !doc.tasks.includes(id));
      const drop = doc.tasks.filter((id) => !ids.includes(id));
      if (kind.value !== doc.kind) body.kind = kind.value;
      if (status.value === "superseded") {
        if (by.value !== doc.superseded_by) body.superseded_by = by.value;
      } else if (status.value !== doc.status) body.status = status.value;
      if (add.length) body.tasks = add;
      if (drop.length) body.remove_tasks = drop;
      if (Object.keys(body).length) {
        await writeDoc(doc.slug, { board: doc.board, ...body });
        toast("Properties saved");
      }
      closeModal(true);
      loadDocs();
    } catch (err) {
      fail(err);
      loadDocs(); // the doc may have changed, or be gone
    }
  });
  openModal(form);
}

// ---------------------------------------------------------------- editor
async function confirmDiscard() {
  const { draft } = docsUI;
  if (draft && draft.dirty() && !(await confirmDialog("Discard unsaved text?", `Your changes to ${draft.name()} will be lost.`, "Discard", true))) return false;
  docsUI.draft = null;
  docsUI.editing = false;
  return true;
}
async function startDraft(doc) {
  const { draft } = docsUI;
  if (draft && doc && draft.slug === doc.slug && draft.board === doc.board) return resumeDraft();
  if (!(await confirmDiscard())) return;
  docsUI.draft = newDraft(state.board, doc);
  docsUI.editing = true;
  renderDocs();
  docsUI.draft.focus();
}
function resumeDraft() {
  const { draft } = docsUI;
  if (draft.board !== state.board) {
    selectBoard(draft.board);
    $("#f-board").value = draft.board;
  }
  state.doc = draft.slug;
  docsUI.editing = true;
  writeURL();
  renderDocs();
  draft.focus();
  loadDocs(); // it may have changed meanwhile
}

/* The text being written: {board, slug (null for a new doc), root (the editor), seen(doc) ...}. `base` is the version
   the text started from; saving is refused by the server when the doc moved on. seen() then takes the new version if
   nothing was typed, and otherwise shows it beside the text until the user says which one to keep. lose() is for a doc
   that was deleted meanwhile: the text stays, and saving creates the doc again. */
function newDraft(board, doc) {
  // `at`: a doc deleted and created again starts over at rev 1, so the revision alone does not name a version
  const version = (d) => ({ rev: d.rev, at: d.created_at, title: d.title, body: d.body.replace(/\n$/, "") });
  let base = doc ? version(doc) : { rev: 0, at: null, title: "", body: "" };
  let newer = null;
  let lost = false;
  let saving = false;
  const title = el("input", { class: "modal-title-in doc-title-in", placeholder: "Title", "aria-label": "Title", value: base.title, maxlength: 200 });
  const field = mdField({ label: "Text", placeholder: "Write in Markdown. Agents read this as data, so be specific.", value: base.body, rows: 18, cls: "doc-in" });
  const summary = el("input", { class: "input", placeholder: "What changed (optional)", "aria-label": "What changed", maxlength: 200 });
  const saveBtn = el("button", { class: "btn btn-primary", type: "button", text: doc ? "Save" : "Create doc" });

  // only a new doc chooses these here; later they are in Properties
  const slug = el("input", { class: "input mono", "aria-label": "Name", placeholder: "drive-sync", maxlength: 80 });
  const kind = kindSelect("plan");
  const tasks = el("input", { class: "input", placeholder: "12, 15" });
  let ownSlug = false;
  slug.addEventListener("input", () => (ownSlug = !!slug.value));
  title.addEventListener("input", () => !ownSlug && (slug.value = docSlug(title.value)));
  const fields = doc ? null : el("div", { class: "doc-new" }, fld("Kind", kind), fld("Name (used by agents)", slug), fld("Linked tasks", tasks));

  const newerBox = el("div", { class: "doc-newer", hidden: true });
  const draft = {
    board,
    slug: doc ? doc.slug : null,
    name: () => (doc ? doc.title : title.value.trim() || "a new doc") + (board === state.board ? "" : ` (${board})`),
    dirty: () => lost || title.value !== base.title || field.value() !== base.body,
    lost: () => lost,
    focus: () => (doc ? field : title).focus(),
    // the doc as it is on the server now
    seen: (latest) => {
      const old = (v) => v && latest.created_at === v.at && latest.rev <= v.rev;
      if (saving || old(base) || old(newer)) return;
      if (!draft.dirty()) {
        take(latest);
        return toast(`Updated to revision ${latest.rev} by ${latest.updated_by}`);
      }
      newer = version(latest);
      const theirs = el("textarea", { class: "input doc-theirs", readonly: true, rows: 18, "aria-label": "Newer version" });
      theirs.value = latest.body;
      const takeTheirs = async () => {
        if (draft.dirty() && !(await confirmDialog("Use the newer version?", "The text you wrote here will be lost.", "Use the newer version", true))) return;
        take(latest);
      };
      notice(
        `${latest.updated_by} saved revision ${latest.rev} while you were writing.`,
        "Your text is untouched. Copy over what you need, then keep yours.",
        el("div", { class: "row-actions" }, docBtn("", "Keep mine", () => settle(latest)), docBtn("", "Use the newer version", takeTheirs, "btn btn-ghost btn-sm")),
        el("b", { text: latest.title }),
        theirs
      );
      root.classList.add("has-newer");
      saveBtn.disabled = true;
    },
    lose: () => {
      if (saving || lost) return;
      settle({ ...base, created_at: null, rev: 0 });
      lost = true;
      saveBtn.textContent = "Save as a new doc";
      notice("This doc was deleted, or you no longer have access to its board.", "Your text is untouched. Saving creates the doc again, without its history and linked tasks.");
    },
  };
  const notice = (what, hint, ...rest) => {
    newerBox.replaceChildren(el("div", { class: "d-alert warn", role: "status" }, icon("alert"), el("div", {}, el("div", { text: what }), el("div", { text: hint }))), ...rest);
    newerBox.hidden = false;
  };
  // go on from version `d` of the doc, whatever the editor holds
  const settle = (d) => {
    base = version(d);
    newer = null;
    lost = false;
    newerBox.hidden = true;
    root.classList.remove("has-newer");
    saveBtn.disabled = false;
    saveBtn.textContent = doc ? "Save" : "Create doc";
  };
  const take = (d) => {
    settle(d);
    title.value = base.title;
    const ta = field.textarea;
    const { selectionStart, selectionEnd } = ta;
    field.setValue(base.body);
    if (document.activeElement === ta) ta.setSelectionRange(selectionStart, selectionEnd); // the caret stays about there
    if (ta.hidden) field.setMode("preview"); // draw the preview again
  };

  const save = async () => {
    if (saveBtn.disabled) return;
    if (!title.value.trim()) return title.focus();
    const target = doc ? doc.slug : slug.value.trim();
    const body = { board, title: title.value.trim(), body: field.value(), summary: summary.value.trim() };
    saveBtn.disabled = saving = true;
    try {
      if (lost) body.kind = doc.kind;
      else if (doc) body.base_rev = base.rev;
      else {
        if (!/^[a-z0-9][a-z0-9-]*$/.test(target)) throw new Error("Name: a-z, 0-9 and dashes, starting with a letter or digit");
        Object.assign(body, { kind: kind.value, tasks: parseTaskIds(tasks.value) });
      }
      await writeDoc(target, body);
    } catch (e) {
      // why was it refused? Somebody else may have saved, created or deleted the doc
      let gone = false;
      const latest = await apiTagged(docPath(target, { board })).catch((err) => void (gone = docIsGone(err)));
      saveBtn.disabled = saving = false;
      if (doc && gone && !lost) return draft.lose();
      if (doc && latest && (latest.rev !== base.rev || latest.created_at !== base.at)) return draft.seen(latest);
      return fail(!doc && latest ? new Error(`A doc named ${target} already exists on this board`) : e);
    }
    toast(doc ? "Saved" : "Doc created");
    docsUI.draft = null;
    if (docsUI.editing) goDocs(target); // unless the user has left the editor meanwhile
  };
  saveBtn.addEventListener("click", save);
  const cancel = docBtn("", "Cancel", async () => (await confirmDiscard()) && goDocs(lost ? null : state.doc), "btn btn-ghost");

  const root = el(
    "div",
    { class: "page doc-page doc-edit" },
    title,
    fields,
    el("div", { class: "doc-panes" }, field.root, newerBox),
    el("div", { class: "doc-foot" }, summary, el("span", { class: "save-hint", text: "⌘↵" }), cancel, saveBtn)
  );
  root.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) save();
  });
  draft.root = root;
  return draft;
}
window.addEventListener("beforeunload", (e) => {
  if (docsUI.draft && docsUI.draft.dirty()) e.preventDefault();
});

"use strict";
/* Board management: the Boards manager view (list, New board dialog) and the Board details page
   (description, lanes and WIP limits, stats, members, recent activity, rename / archive / delete).
   Backend: GET/POST /api/boards, GET/PUT/DELETE /api/boards/<name>, POST /api/boards/<name>/rename|archive.
   Loaded after app-drawer.js; deep link: ?tab=boards&board=<name>&panel=details. */

const MANAGE_BOARDS = "__manage__"; // value of the "Manage boards…" entry in the board switcher
const BOARD_NAME_RE = /^[a-z0-9][a-z0-9._-]{0,63}$/;
const LANE_NAME_RE = /^[a-z][a-z0-9_-]{0,31}$/;
const ROLE_LABEL = { admin: "admin", editor: "editor", write: "editor", viewer: "viewer", read: "viewer" };

const boardPath = (name, rest = "") => `/api/boards/${encodeURIComponent(name)}${rest}`;
const countAll = (c) => Object.values(c || {}).reduce((a, n) => a + n, 0);
const countWhere = (c, set) => Object.entries(c || {}).reduce((a, [s, n]) => a + (set(s) ? n : 0), 0);
const roleFor = (name, d) => (d && d.my_role) || boardRole(name);
const canAdminBoard = (name, d) => roleFor(name, d) === "admin";
const canCreateBoards = () => !(auth.me && auth.me.can_create_boards === false);

// ---------------------------------------------------------------- shared bits
function fld(text, control, hint) {
  return el("label", { class: "fld" }, el("span", { class: "fld-label", text }), control, hint || null);
}
// Run `fn` (which rebuilds `root`) and put focus back on the element that carried the same data-fk.
function keepFocus(root, fn) {
  const a = document.activeElement;
  const key = a && root.contains(a) ? a.getAttribute("data-fk") : null;
  fn();
  if (!key) return;
  const n = root.querySelector(`[data-fk="${CSS.escape(key)}"]`);
  if (n && !n.disabled) n.focus();
}
const fk = (key, node) => {
  node.setAttribute("data-fk", key);
  return node;
};
function dialogForm(title, bodyNodes, foot, role) {
  return el(
    "form",
    { class: "modal bm", role: role || "dialog", "aria-modal": "true", "aria-label": title, novalidate: true },
    el("div", { class: "modal-head" }, el("h2", { text: title }), el("span", { class: "spacer" }), el("button", { class: "icon-btn", type: "button", "aria-label": "Close", onclick: () => closeModal(false) }, icon("x"))),
    el("div", { class: "modal-body" }, bodyNodes),
    el("div", { class: "modal-foot" }, foot)
  );
}
const cancelBtn = () => el("button", { class: "btn btn-ghost", type: "button", text: "Cancel", onclick: () => closeModal(false) });

// ---------------------------------------------------------------- Boards manager (tab)
const mgr = { showArchived: store.get("ak-show-archived", "0") === "1", list: null, details: new Map(), detailsAt: 0, sig: "" };

async function loadManager() {
  const list = await api(mgr.showArchived ? "/api/boards?archived=1" : "/api/boards");
  mgr.list = list;
  if (state.tab === "boards") renderBoardsView();
  if (Date.now() - mgr.detailsAt < 10000) return;
  mgr.detailsAt = Date.now();
  // the list carries counts, lanes and description; live agents, last activity and the caller's role are per-board
  await Promise.allSettled(list.map((b) => api(boardPath(b.name)).then((d) => mgr.details.set(b.name, d))));
  if (state.tab === "boards") renderBoardsView();
}
function openBoardsManager() {
  mgr.detailsAt = 0;
  loadManager().catch(fail);
  renderBoardsView();
}
// called after every refresh(): keep the manager and an open details page current
function refreshBoardsUI() {
  if (state.tab === "boards") loadManager().catch(() => {});
  refreshBoardPanel();
}
function afterBoardChange() {
  mgr.detailsAt = 0;
  scheduleRefresh(0);
}

function boardStat(n, text) {
  return el("div", { class: "bcard-stat" }, el("b", { text: n }), el("span", { text }));
}
function metaItem(ic, text, extra) {
  return el("span", { class: "bcard-meta-item" }, icon(ic, "sm"), extra || el("span", { text }));
}
function boardCard(b) {
  const d = mgr.details.get(b.name);
  const src = { ...d, ...b }; // the list is always fresh; the details add agents, members, activity and role
  const c = src.counts || {};
  const role = roleFor(b.name, d);
  const id = "bcard-" + b.name;
  const archived = !!src.archived;
  const open = fk(b.name + ":open", el("button", { class: "btn btn-primary btn-sm", type: "button", "aria-label": `Open board ${b.name}` }, icon("board", "sm"), "Open"));
  open.addEventListener("click", () => openBoardFromManager(b.name));
  const det = fk(b.name + ":details", el("button", { class: "btn btn-sm", type: "button", "aria-label": `Details of board ${b.name}` }, icon("sliders", "sm"), "Details"));
  det.addEventListener("click", () => openBoardPanel(b.name));
  const meta = [metaItem("layers", `${(src.lanes || []).length} lanes`)];
  if (d) {
    meta.push(metaItem("users", `${d.agents_live || 0} live`));
    meta.push(metaItem("shield", `${d.members_count || 0} members`));
    meta.push(
      metaItem(
        "clock",
        "",
        d.last_activity ? el("span", { class: "ago", "data-ts": d.last_activity, title: absTime(d.last_activity), text: "Active " + ago(d.last_activity) }) : el("span", { text: "No activity yet" })
      )
    );
  }
  return el(
    "article",
    { class: "bcard" + (archived ? " archived" : ""), "aria-labelledby": id },
    el(
      "div",
      { class: "bcard-head" },
      el("h2", { class: "bcard-name", id }, fk(b.name + ":name", el("button", { class: "linkish bcard-link", type: "button", text: b.name, onclick: () => openBoardFromManager(b.name) }))),
      archived ? el("span", { class: "tag bd-archived", text: "archived" }) : null,
      role ? el("span", { class: "tag", title: "Your role on this board", text: ROLE_LABEL[role] || role }) : null
    ),
    src.description ? el("p", { class: "bcard-desc", text: src.description }) : el("p", { class: "bcard-desc muted", text: "No description" }),
    el("div", { class: "bcard-stats" }, boardStat(countWhere(c, (s) => !CLOSED.has(s) && s !== BACKLOG), "open"), boardStat(countWhere(c, (s) => LEASED.has(s)), "in flight"), boardStat(c.done || 0, "done")),
    el("div", { class: "bcard-meta" }, meta),
    el("div", { class: "bcard-actions" }, open, det)
  );
}
function openBoardFromManager(name) {
  if (name !== state.board) selectBoard(name);
  state.tab = "board";
  writeURL();
  render();
  if (name === state.board) refresh().catch(fail);
}

function renderBoardsView() {
  const v = $("#view-boards");
  const head = (...right) =>
    el(
      "div",
      { class: "page-head boards-head" },
      el("div", {}, el("h1", { text: "Boards" }), el("p", { text: "Create boards, tune lanes and WIP limits, and manage who works on them." })),
      el("div", { class: "row-actions boards-actions" }, ...right)
    );
  if (!mgr.list) {
    setBusy(v, true);
    v.replaceChildren(el("div", { class: "page" }, head(), el("div", { class: "bcard-grid" }, ...Array.from({ length: 3 }, () => skEl("div", "bcard sk-agent", [1.2, 1, 0.6])))));
    mgr.sig = "";
    return;
  }
  setBusy(v, false);
  const sig = JSON.stringify([mgr.showArchived, mgr.list, [...mgr.details], canCreateBoards()]);
  if (sig === mgr.sig) return;
  mgr.sig = sig;

  const toggle = el("input", { type: "checkbox", "aria-label": "Show archived boards" });
  toggle.checked = mgr.showArchived;
  toggle.addEventListener("change", () => {
    mgr.showArchived = toggle.checked;
    store.set("ak-show-archived", toggle.checked ? "1" : "0");
    loadManager().catch(fail);
  });
  const archivedToggle = el("label", { class: "toggle" }, toggle, el("span", { class: "toggle-track" }), el("span", { text: "Show archived" }));
  const create = canCreateBoards() ? fk("new-board", el("button", { class: "btn btn-primary", type: "button", onclick: newBoardModal }, icon("plus"), "New board")) : null;

  const list = [...mgr.list].sort((a, b) => !!a.archived - !!b.archived || a.name.localeCompare(b.name));
  const body = list.length
    ? el("div", { class: "bcard-grid" }, list.map(boardCard))
    : el("div", { class: "empty" }, el("h2", { text: "No boards yet" }), el("p", { text: "A board groups the tasks of one project or team." }), canCreateBoards() ? el("button", { class: "btn btn-primary", type: "button", onclick: newBoardModal }, icon("plus"), "Create the first board") : null);
  keepFocus(v, () => v.replaceChildren(el("div", { class: "page" }, head(archivedToggle, create), body)));
}

// ---------------------------------------------------------------- New board
function newBoardModal() {
  const name = el("input", { class: "input", maxlength: 64, autocomplete: "off", spellcheck: "false", autocapitalize: "none", required: true, "aria-describedby": "nb-hint", placeholder: "e.g. website-redesign", autofocus: true });
  const desc = el("textarea", { class: "input", rows: 3, placeholder: "What is this board for? (optional)" });
  const hint = el("span", { class: "fld-hint", id: "nb-hint", text: "Lowercase letters, digits, dot, dash or underscore. Up to 64 characters." });
  const err = el("p", { class: "fld-error", role: "alert", hidden: true });
  const submit = el("button", { class: "btn btn-primary", type: "submit", text: "Create board", disabled: true });
  const check = () => {
    const v = name.value;
    const ok = BOARD_NAME_RE.test(v);
    submit.disabled = !ok;
    name.setAttribute("aria-invalid", String(!!v && !ok));
    hint.classList.toggle("bad", !!v && !ok);
    hint.textContent = !v || ok ? "Lowercase letters, digits, dot, dash or underscore. Up to 64 characters." : /[A-Z]/.test(v) ? "Use lowercase letters only." : /^[^a-z0-9]/.test(v) ? "Start with a letter or a digit." : "Only a-z, 0-9, dot, dash and underscore are allowed (no spaces).";
    err.hidden = true;
  };
  name.addEventListener("input", check);
  const form = dialogForm("New board", [fld("Name", name, hint), fld("Description", desc), err], [el("span", { class: "save-hint", text: "You become its admin." }), el("div", { class: "row-actions" }, cancelBtn(), submit)]);
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!BOARD_NAME_RE.test(name.value)) return name.focus();
    submit.disabled = true;
    try {
      const b = await post("/api/boards", { name: name.value, description: desc.value.trim() });
      closeModal(true);
      toast(`Created board ${b.name}`);
      mgr.detailsAt = 0;
      await refresh().catch(() => {});
      openBoardPanel(b.name);
    } catch (ex) {
      err.textContent = ex.message;
      err.hidden = false;
      submit.disabled = false;
    }
  });
  form.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) form.requestSubmit();
  });
  openModal(form);
}

// ---------------------------------------------------------------- Board details page
const bp = { name: null, data: null, draft: null, members: null, repos: null, activity: null, activitySig: "", activityAt: 0, returnFocus: null };
const bpage = $("#view-board-details");

function panelBar(name) {
  const copy = el("button", { class: "icon-btn", type: "button", "aria-label": "Copy link", title: "Copy link" }, icon("copy"));
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(location.href);
      toast("Link copied");
    } catch {
      fail(new Error("Couldn't copy — copy the address bar instead"));
    }
  });
  const back = fk("close", el("button", { class: "btn btn-ghost btn-sm", type: "button", title: "Back to boards (Esc)", onclick: () => closeBoardPanel() }, icon("chevron-left", "sm"), "Boards"));
  return el("div", { class: "bd-topbar" }, back, el("div", { class: "d-crumb" }, el("span", { text: "Board" }), el("span", { text: "·" }), el("span", { class: "mono bd-crumb-name", text: name })), el("span", { class: "spacer" }), copy);
}

function openBoardPanel(name) {
  if (state.task) closeDrawer();
  if (!state.panel) bp.returnFocus = document.activeElement;
  Object.assign(bp, { name, data: null, draft: null, members: null, repos: null, activity: null, activitySig: "", activityAt: 0 });
  state.panel = name;
  state.tab = "boards";
  writeURL();
  render();
  bpage.replaceChildren(el("div", { class: "page" }, panelBar(name), el("div", { class: "bd-body", "aria-busy": "true" }, skEl("div", "sk-card", [1, 0.6]), el("br"), skEl("div", "sk-card", [1, 1, 0.6]))));
  $("[data-fk=close]", bpage).focus();
  loadPanel(name);
}
async function loadPanel(name) {
  try {
    const data = await api(boardPath(name));
    if (bp.name !== name) return;
    bp.data = data;
    ensureMembers();
    renderPanel();
    loadActivity(name);
    loadRepos(name);
  } catch (e) {
    if (bp.name !== name) return;
    fail(e);
    closeBoardPanel();
  }
}
// Back to the Boards list. `show` false: the caller is already switching tabs and renders itself.
function closeBoardPanel(show = true) {
  if (!state.panel) return;
  const a = document.activeElement;
  if (a && bpage.contains(a)) a.blur(); // commit a pending WIP edit before the page goes
  state.panel = null;
  bp.name = null;
  bp.data = null;
  bpage.replaceChildren();
  if (!show) return;
  state.tab = "boards";
  writeURL();
  openBoardsManager();
  render();
  if (bp.returnFocus && document.contains(bp.returnFocus)) bp.returnFocus.focus();
}
$("#board-info-btn").addEventListener("click", () => state.board !== "*" && openBoardPanel(state.board));

function ensureMembers() {
  const d = bp.data;
  if (!d || !canAdminBoard(d.name, d)) return;
  if (bp.members && bp.members.board === d.name) return;
  const panel = membersPanel(d.name);
  bp.members = { board: d.name, node: panel.node };
  panel.load().catch((e) => panel.node.prepend(el("p", { class: "fld-error", text: "Couldn't load members: " + e.message })));
}

async function loadActivity(name) {
  try {
    const res = await apiTagged("/api/board?" + new URLSearchParams({ board: name, include_closed: "1", closed_limit: "10" }));
    if (bp.name !== name) return;
    const rows = [...res.tasks].sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0)).slice(0, 8);
    const sig = JSON.stringify(rows.map((t) => [t.id, t.status, t.updated_at, t.title]));
    bp.activityAt = Date.now();
    if (sig === bp.activitySig && bp.activity) return;
    bp.activity = rows;
    bp.activitySig = sig;
    if (!panelTyping()) renderPanel();
  } catch {
    if (bp.name === name && !bp.activity) {
      bp.activity = [];
      renderPanel();
    }
  }
}
const panelTyping = () => {
  const a = document.activeElement;
  return !!(a && bpage.contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName));
};
async function refreshBoardPanel() {
  const name = state.panel;
  if (!name || bpage.hidden || !bp.data || bp.name !== name) return;
  try {
    const data = await api(boardPath(name));
    if (bp.name !== name) return;
    const changed = JSON.stringify(data) !== JSON.stringify(bp.data);
    bp.data = data;
    if (changed && !panelTyping()) renderPanel();
    if (Date.now() - bp.activityAt > 10000) {
      loadActivity(name);
      loadRepos(name);
    }
  } catch {
    /* transient: the next refresh retries; a deleted board closes the page when it is next opened */
  }
}

async function updateBoard(body, okMsg) {
  const name = bp.name;
  try {
    const d = await sendJSON("PUT", boardPath(name), body);
    if (bp.name === name) {
      bp.data = d;
      renderPanel();
    }
    if (okMsg) toast(okMsg);
    afterBoardChange();
    return true;
  } catch (e) {
    fail(e);
    if (bp.name === name) renderPanel(); // put the controls back to the stored values
    return false;
  }
}

function section(title, right, cls) {
  return el("section", { class: "section bd-sec" + (cls ? " " + cls : "") }, el("div", { class: "section-head" }, el("h3", { text: title }), right || null));
}

function renderPanel() {
  const d = bp.data;
  if (!d || bp.name !== d.name) return;
  const admin = canAdminBoard(d.name, d);
  const role = roleFor(d.name, d);
  const scroller = bpage.parentElement; // .views is what scrolls
  const scroll = scroller.scrollTop;
  const body = el("div", { class: "bd-body" });

  const open = fk("open-board", el("button", { class: "btn btn-sm", type: "button", onclick: () => (closeBoardPanel(false), openBoardFromManager(d.name)) }, icon("board", "sm"), "Open board"));
  body.append(
    el(
      "div",
      { class: "bd-head" },
      el("h2", { class: "bd-title", text: d.name }),
      el("div", { class: "bd-badges" }, d.archived ? el("span", { class: "tag bd-archived", text: "archived" }) : null, role ? el("span", { class: "tag", title: "Your role on this board", text: ROLE_LABEL[role] || role }) : null),
      el("p", { class: "bd-meta muted", text: `Created ${absTime(d.created_at)}${d.owner ? " by " + d.owner.email : ""}` }),
      el("div", { class: "bd-head-actions" }, open)
    )
  );
  if (d.archived) {
    const un = admin ? fk("unarchive", el("button", { class: "btn btn-sm", type: "button", onclick: () => archiveBoard(d, false) }, "Unarchive")) : null;
    body.append(el("div", { class: "d-alert info bd-note" }, icon("archive"), el("div", {}, el("b", { text: "This board is archived. " }), "It is hidden from the board switcher and the default list."), un));
  }
  if (!admin) body.append(el("div", { class: "d-alert info bd-note" }, icon("shield"), el("span", { text: `You have ${ROLE_LABEL[role] || "read"} access. Only board admins can change these settings.` })));

  body.append(bdDescription(d, admin), bdOverview(d), bdLanes(d, admin), bdRepos(d, admin));
  if (admin && bp.members) {
    const m = section("Members", null, "bd-members");
    m.append(bp.members.node);
    body.append(m);
  }
  body.append(bdActivity(d));
  if (admin) body.append(bdDanger(d));

  keepFocus(bpage, () => bpage.replaceChildren(el("div", { class: "page bd-page" }, panelBar(d.name), body)));
  scroller.scrollTop = scroll;
}

function bdDescription(d, admin) {
  const sec = section("Description");
  if (!admin) {
    sec.append(d.description ? el("div", { class: "d-desc-view bd-desc-view", text: d.description }) : el("p", { class: "muted", text: "No description." }));
    return sec;
  }
  const ta = el("textarea", { class: "d-desc", rows: 4, "aria-label": "Board description", placeholder: "What is this board for? Teammates and agents see this." });
  ta.value = bp.draft !== null ? bp.draft : d.description || "";
  const save = fk("desc-save", el("button", { class: "btn btn-primary btn-sm", type: "button", text: "Save description" }));
  const dirty = () => ta.value !== (d.description || "");
  save.disabled = !dirty();
  const doSave = async () => {
    if (!dirty()) return;
    save.disabled = true;
    if (await updateBoard({ description: ta.value.trim() }, "Description saved")) bp.draft = null;
    else save.disabled = !dirty();
  };
  ta.addEventListener("input", () => {
    bp.draft = ta.value;
    save.disabled = !dirty();
  });
  ta.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      doSave();
    }
  });
  save.addEventListener("click", doSave);
  sec.append(ta, el("div", { class: "bd-row-end" }, el("span", { class: "save-hint", text: "⌘↵ to save" }), save));
  return sec;
}

function bdOverview(d) {
  const sec = section("Overview");
  const c = d.counts || {};
  const order = meta ? meta.statuses : Object.keys(STATUS_LABEL);
  const present = order.filter((s) => c[s]);
  if (present.length) {
    const bar = el("div", { class: "bd-bar", role: "img", "aria-label": present.map((s) => `${c[s]} ${label(s)}`).join(", ") });
    for (const s of present) {
      const seg = el("span", { "data-status": s, title: `${label(s)}: ${c[s]}` });
      seg.style.flexGrow = c[s];
      bar.append(seg);
    }
    sec.append(bar);
  }
  sec.append(
    el(
      "div",
      { class: "bd-stats" },
      order.map((s) => el("div", { class: "stat bd-stat" + (c[s] ? "" : " zero"), "data-status": s }, el("span", { class: "n", text: c[s] || 0 }), el("span", { class: "l", text: label(s) })))
    )
  );
  sec.append(
    el(
      "dl",
      { class: "bd-facts" },
      el("dt", { text: "Agents live" }),
      el("dd", { text: d.agents_live || 0 }),
      el("dt", { text: "Members" }),
      el("dd", { text: d.members_count || 0 }),
      el("dt", { text: "Last activity" }),
      el("dd", {}, d.last_activity ? el("span", { class: "ago", "data-ts": d.last_activity, title: absTime(d.last_activity), text: ago(d.last_activity) }) : el("span", { class: "muted", text: "None yet" }))
    )
  );
  return sec;
}

function bdLanes(d, admin) {
  const sec = section("Lanes and WIP limits");
  const wip = d.wip_limits || {};
  const used = d.lane_counts || {};
  const rows = d.lanes.map((lane) => {
    const n = used[lane] || 0;
    const input = fk("wip:" + lane, el("input", { class: "input lane-wip-in", type: "number", min: 1, step: 1, inputmode: "numeric", placeholder: "none", "aria-label": `WIP limit for lane ${lane}` }));
    input.value = wip[lane] === undefined || wip[lane] === null ? "" : String(wip[lane]);
    input.readOnly = !admin;
    if (admin) {
      input.addEventListener("change", async () => {
        const raw = input.value.trim();
        const cur = wip[lane] === undefined ? null : wip[lane];
        const next = raw === "" ? null : Number(raw);
        if (next !== null && (!Number.isInteger(next) || next < 0)) {
          fail(new Error("A WIP limit is a whole number, or empty for no limit"));
          input.value = cur === null ? "" : String(cur);
          return;
        }
        if (next === cur) return;
        await updateBoard({ wip_limits: { [lane]: next } }, next === null ? `Removed the WIP limit of ${lane}` : `WIP limit of ${lane} is now ${next}`);
      });
    }
    const only = d.lanes.length === 1;
    const rm = admin
      ? fk(
          "rm:" + lane,
          el("button", { class: "icon-btn lane-rm", type: "button", "aria-label": `Remove lane ${lane}`, title: n ? `${n} task${n === 1 ? "" : "s"} still use this lane` : only ? "A board needs at least one lane" : "Remove lane" }, icon("trash"))
        )
      : null;
    if (rm) {
      rm.disabled = n > 0 || only;
      rm.addEventListener("click", async () => {
        if (!(await confirmDialog(`Remove lane “${lane}”?`, "The lane disappears from this board and its WIP limit is dropped. No tasks are affected: only an unused lane can be removed.", "Remove lane", true))) return;
        await updateBoard({ remove_lanes: [lane] }, `Removed lane ${lane}`);
      });
    }
    return el(
      "li",
      { class: "lane-row" },
      el("div", { class: "lane-name" }, laneTag(lane), el("span", { class: "muted lane-count", text: `${n} task${n === 1 ? "" : "s"}` })),
      el("label", { class: "lane-wip" }, el("span", { text: "WIP limit" }), input),
      rm
    );
  });
  sec.append(el("ul", { class: "lane-list" }, rows));
  if (admin) {
    const add = el("input", { class: "input", maxlength: 32, autocomplete: "off", spellcheck: "false", autocapitalize: "none", placeholder: "new-lane", "aria-label": "New lane name", "aria-describedby": "lane-hint" });
    const hint = el("span", { class: "fld-hint", id: "lane-hint", text: "Lowercase, starts with a letter; letters, digits, dash, underscore." });
    const btn = fk("lane-add", el("button", { class: "btn btn-sm", type: "submit", disabled: true }, icon("plus", "sm"), "Add lane"));
    const check = () => {
      const v = add.value.trim();
      const ok = LANE_NAME_RE.test(v) && !d.lanes.includes(v);
      btn.disabled = !ok;
      hint.classList.toggle("bad", !!v && !ok);
      hint.textContent = !v || ok ? "Lowercase, starts with a letter; letters, digits, dash, underscore." : d.lanes.includes(v) ? "That lane already exists." : "Lowercase, start with a letter; letters, digits, dash and underscore only (max 32).";
    };
    add.addEventListener("input", check);
    const form = el("form", { class: "lane-add", novalidate: true }, el("div", { class: "lane-add-row" }, add, btn), hint);
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const v = add.value.trim();
      if (btn.disabled) return;
      btn.disabled = true;
      if (await updateBoard({ add_lanes: [v] }, `Added lane ${v}`)) $(".lane-add input", bpage).focus();
      else check();
    });
    sec.append(form);
  }
  return sec;
}

function bdActivity(d) {
  const sec = section("Recent activity");
  if (!bp.activity) {
    sec.append(skEl("div", "sk-row", [1, 0.6]));
    return sec;
  }
  if (!bp.activity.length) {
    sec.append(el("p", { class: "muted", text: "No tasks yet." }));
    return sec;
  }
  sec.append(
    el(
      "div",
      { class: "list bd-activity" },
      bp.activity.map((t) => {
        const b = el(
          "button",
          { class: "bd-act", type: "button", "aria-label": `Open task #${t.id}: ${t.title}` },
          statusPill(t.status),
          el("span", { class: "mono muted", text: "#" + t.id }),
          el("span", { class: "bd-act-title", text: t.title }),
          el("span", { class: "ago muted", "data-ts": t.updated_at, title: absTime(t.updated_at), text: ago(t.updated_at) })
        );
        b.addEventListener("click", () => openDrawer(t.id));
        return b;
      })
    )
  );
  return sec;
}

function bdDanger(d) {
  const total = countAll(d.counts);
  const row = (title, text, action, note) => el("div", { class: "bd-danger-row" }, el("div", { class: "bd-danger-text" }, el("h4", { text: title }), el("p", { class: "muted", text }), note || null), action);
  const rename = fk("rename", el("button", { class: "btn", type: "button", onclick: () => renameBoardModal(d) }, icon("edit", "sm"), "Rename…"));
  const arch = d.archived
    ? fk("archive", el("button", { class: "btn", type: "button", onclick: () => archiveBoard(d, false) }, icon("archive", "sm"), "Unarchive"))
    : fk("archive", el("button", { class: "btn", type: "button", onclick: () => archiveBoard(d, true) }, icon("archive", "sm"), "Archive…"));
  const isDefault = d.name === "default";
  const del = fk("delete", el("button", { class: "btn btn-danger", type: "button", onclick: () => deleteBoardModal(d) }, icon("trash", "sm"), "Delete…"));
  const why = isDefault ? "The default board can't be deleted." : total ? `Only an empty board can be deleted. This one still has ${total} task${total === 1 ? "" : "s"}; archive it instead.` : "";
  del.disabled = !!why;
  return el(
    "section",
    { class: "section bd-sec bd-danger", "aria-label": "Danger zone" },
    el("div", { class: "section-head" }, el("h3", { text: "Danger zone" })),
    row("Rename board", "Tasks keep their ids. Agent configs and links that name the old board must be updated.", rename),
    row(d.archived ? "Unarchive board" : "Archive board", d.archived ? "Show this board in the switcher and the board list again." : "Hide the board from the switcher and the list. Nothing is deleted and you can undo it.", arch),
    row("Delete board", "Permanently removes the board. Only possible when it has no tasks and no history.", del, why ? el("p", { class: "bd-why", text: why }) : null)
  );
}

// ---------------------------------------------------------------- rename / archive / delete
// A board changed name (or went away): move every reference we hold.
function boardRenamed(oldName, newName) {
  if (state.board === oldName) state.board = newName;
  state.panel = newName;
  bp.name = newName;
  bp.members = null;
  mgr.details.delete(oldName);
  cardCache.clear();
  agentsData = null;
  metricsData = null;
}
function renameBoardModal(d) {
  const input = el("input", { class: "input", maxlength: 64, autocomplete: "off", spellcheck: "false", autocapitalize: "none", required: true, "aria-describedby": "rn-hint" });
  input.value = d.name;
  const hint = el("span", { class: "fld-hint", id: "rn-hint", text: "Lowercase letters, digits, dot, dash or underscore. Up to 64 characters." });
  const err = el("p", { class: "fld-error", role: "alert", hidden: true });
  const submit = el("button", { class: "btn btn-primary", type: "submit", text: "Rename board", disabled: true });
  input.addEventListener("input", () => {
    const v = input.value;
    submit.disabled = !BOARD_NAME_RE.test(v) || v === d.name;
    hint.classList.toggle("bad", !!v && !BOARD_NAME_RE.test(v));
    err.hidden = true;
  });
  const form = dialogForm(
    `Rename “${d.name}”`,
    [fld("New name", input, hint), el("p", { class: "muted" }, "Tasks, members and history move with the board. Agents that pass the old name will start a new, empty board, so update their config afterwards."), err],
    [el("span"), el("div", { class: "row-actions" }, cancelBtn(), submit)]
  );
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (submit.disabled) return;
    submit.disabled = true;
    try {
      const nd = await post(boardPath(d.name, "/rename"), { new_name: input.value });
      closeModal(true);
      boardRenamed(d.name, nd.name);
      bp.data = nd;
      ensureMembers();
      writeURL();
      renderPanel();
      toast(`Renamed to ${nd.name}`);
      afterBoardChange();
    } catch (ex) {
      err.textContent = ex.message;
      err.hidden = false;
      submit.disabled = false;
    }
  });
  openModal(form);
  input.select();
}

async function archiveBoard(d, archived) {
  if (archived) {
    const ok = await confirmDialog(`Archive “${d.name}”?`, "It disappears from the board switcher and the default board list. Tasks are kept, and you can unarchive it any time from Boards → Show archived.", "Archive board", false);
    if (!ok) return;
  }
  try {
    const nd = await post(boardPath(d.name, "/archive"), { archived });
    if (bp.name === d.name) {
      bp.data = nd;
      renderPanel();
    }
    if (archived && state.board === d.name) {
      state.board = "*";
      cardCache.clear();
      writeURL();
    }
    toast(archived ? `Archived ${d.name}` : `Unarchived ${d.name}`);
    afterBoardChange();
  } catch (e) {
    fail(e);
  }
}

function deleteBoardModal(d) {
  const input = el("input", { class: "input", autocomplete: "off", spellcheck: "false", autocapitalize: "none", "aria-label": `Type ${d.name} to confirm` });
  const err = el("p", { class: "fld-error", role: "alert", hidden: true });
  const submit = el("button", { class: "btn btn-danger", type: "submit", text: "Delete board", disabled: true });
  input.addEventListener("input", () => {
    submit.disabled = input.value !== d.name;
    err.hidden = true;
  });
  const form = dialogForm(
    `Delete “${d.name}”?`,
    [el("p", { class: "muted" }, "This permanently deletes the board and its settings and cannot be undone. Type ", el("b", { class: "mono", text: d.name }), " to confirm."), input, err],
    [el("span"), el("div", { class: "row-actions" }, cancelBtn(), submit)],
    "alertdialog"
  );
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (input.value !== d.name) return;
    submit.disabled = true;
    try {
      await sendJSON("DELETE", boardPath(d.name));
      closeModal(true);
      closeBoardPanel();
      if (state.board === d.name) {
        state.board = "*";
        cardCache.clear();
      }
      mgr.details.delete(d.name);
      writeURL();
      toast(`Deleted board ${d.name}`);
      afterBoardChange();
    } catch (ex) {
      err.textContent = ex.message; // the server explains why (tasks or history remain, default board)
      err.hidden = false;
      submit.disabled = false;
    }
  });
  openModal(form);
}

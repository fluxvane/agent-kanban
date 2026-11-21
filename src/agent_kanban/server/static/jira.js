"use strict";
/* Jira sync UI: the personal Jira connection in the user menu and the board <-> Jira project modal
   (board admins) with issue import. Loaded last, after tokens.js; reuses the app helpers ($, el, icon, api,
   httpError, post, sendJSON, openModal, closeModal, confirmDialog, toast, fail, state, openDrawer,
   scheduleRefresh). Text reaches the DOM only through textContent (via el()). Every Jira route answers 404 when
   the server has Jira off: then this file adds nothing to the page. */
(() => {
  if (typeof el !== "function" || typeof openModal !== "function") return;

  // kanban statuses a board may map to a Jira status: [status, label, required]
  const MAPPABLE = [
    ["done", "Done", true],
    ["cancelled", "Cancelled", false],
    ["review", "Review", false],
  ];
  const ISSUE_KEY = /^[A-Z][A-Z0-9_]{1,9}-[0-9]{1,9}$/;
  const ATLASSIAN_AUTHORIZE = "https://auth.atlassian.com/authorize?"; // integrations/jira.py AUTHORIZE_URL
  const flag = new URLSearchParams(location.search).get("jira"); // `connected` after /auth/jira/callback
  const jira = { on: false, me: null, account: null };

  const host = (url) => {
    try {
      return new URL(url).host;
    } catch {
      return url || "";
    }
  };
  const isAdmin = (board) => !!(jira.me && board !== "*" && (jira.me.boards || {})[board] === "admin");
  // the account's state; a row without `status` but `connected` counts as ok
  const accountState = (a) => (a ? a.status || (a.connected ? "ok" : null) : null);

  // GET /api/jira/account. 404 = Jira is off on this server. 403 = not a browser user (token, or auth off):
  // Jira is on but there is no personal account to show. The account is {connected, status, site_url[, sites]}.
  async function loadAccount() {
    const r = await fetch("/api/jira/account", { credentials: "same-origin" });
    if (r.status === 404) {
      jira.on = false;
      return null;
    }
    jira.on = true;
    if (r.status === 403) return null;
    if (!r.ok) throw await httpError(r);
    return r.json();
  }
  async function refreshAccount() {
    jira.account = await loadAccount();
    renderMenu();
    return jira.account;
  }

  // GET where 404 means "nothing there" (an unlinked board) rather than an error.
  async function getOrNull(path) {
    const r = await fetch(path, { credentials: "same-origin" });
    if (r.status === 404) return null;
    if (!r.ok) throw await httpError(r);
    return r.json();
  }

  function closeUserMenu() {
    const pop = $("#user-pop");
    if (pop) pop.hidden = true;
    const btn = $("#user-btn");
    if (btn) btn.setAttribute("aria-expanded", "false");
  }

  // ------------------------------------------------------------ personal connection (user menu)
  async function connect() {
    closeUserMenu();
    try {
      const { redirect } = await post("/api/jira/connect", {});
      // only ever navigate to Atlassian's consent page: never javascript:, never another host
      if (typeof redirect !== "string" || !redirect.startsWith(ATLASSIAN_AUTHORIZE)) throw new Error("The server returned no Atlassian sign-in address");
      location.assign(redirect); // top-level navigation to Atlassian's consent page; it comes back to /auth/jira/callback
    } catch (e) {
      fail(e);
    }
  }

  async function disconnect() {
    closeUserMenu();
    const ok = await confirmDialog(
      "Disconnect Jira",
      "Kanban stops updating Jira as you. Pushes that need your account wait in Needs-me until you connect again.",
      "Disconnect",
      true
    );
    if (!ok) return;
    try {
      await sendJSON("DELETE", "/api/jira/account");
      toast("Jira disconnected");
      await refreshAccount();
    } catch (e) {
      fail(e);
    }
  }

  // Your Atlassian login reaches several Jira sites: pick the one this server talks to.
  function pickSite() {
    closeUserMenu();
    const sites = (jira.account && jira.account.sites) || [];
    if (!sites.length) return fail(new Error("No Jira sites to choose from. Reconnect Jira."));
    const sel = el(
      "select",
      { class: "field", "aria-label": "Jira site" },
      sites.map((s) => el("option", { value: s.cloud_id, text: s.name ? `${s.name} (${host(s.url)})` : host(s.url) || s.cloud_id }))
    );
    const save = el("button", { class: "btn btn-primary", type: "button", text: "Use this site" });
    const cancel = el("button", { class: "btn btn-ghost", type: "button", text: "Cancel", onclick: () => closeModal(false) });
    save.addEventListener("click", async () => {
      save.disabled = true;
      try {
        await sendJSON("PUT", "/api/jira/account", { cloud_id: sel.value });
        toast("Jira site saved");
        closeModal(true);
        await refreshAccount();
      } catch (e) {
        fail(e);
        save.disabled = false;
      }
    });
    openModal(
      el(
        "div",
        { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": "Choose a Jira site" },
        el("div", { class: "modal-head" }, el("h2", { text: "Choose a Jira site" })),
        el("div", { class: "modal-body" }, el("p", { class: "muted", text: "Your Atlassian account can reach more than one Jira site. Pick the one your boards link to." }), sel),
        el("div", { class: "modal-foot" }, el("span"), el("div", { class: "row-actions" }, cancel, save))
      )
    );
  }

  const menuItem = (text, onClick) => el("button", { class: "user-item", type: "button", text, onclick: onClick });

  function renderMenu() {
    const hook = $("#menu-jira-hook");
    if (!hook) return;
    const a = jira.account;
    const st = accountState(a);
    if (!a) return hook.replaceChildren();
    const items = [];
    if (!st) items.push(menuItem("Connect Jira", connect));
    else if (st === "needs_reconnect") items.push(el("div", { class: "user-note jira-warn", text: "Jira needs to be reconnected" }), menuItem("Reconnect Jira", connect));
    else if (st === "pick_site") items.push(menuItem("Choose Jira site", pickSite));
    else items.push(el("div", { class: "user-note muted", text: "Jira: " + (host(a.site_url) || "connected") }));
    if (st) items.push(menuItem("Disconnect Jira", disconnect));
    hook.replaceChildren(...items);
  }

  // ------------------------------------------------------------ board <-> project modal (board admins)
  function updateBoardButton() {
    const b = $("#jira-btn");
    if (b) b.hidden = !(jira.on && jira.me && jira.me.kind === "user" && isAdmin(state.board));
  }

  // The "connect first" notice for an admin whose own Jira account cannot list projects yet.
  function accountNotice(st) {
    const [text, label, fn] =
      st === "needs_reconnect"
        ? ["Your Jira connection expired. Reconnect it to change the mapping.", "Reconnect Jira", connect]
        : st === "pick_site"
          ? ["Choose which Jira site your account uses before mapping this board.", "Choose site", pickSite]
          : ["Connect your own Jira account to pick a project and its statuses. Jira is updated as the person who closes a task.", "Connect Jira", connect];
    return el("div", { class: "d-alert info" }, icon("jira"), el("div", { text }), el("button", { class: "btn btn-sm", type: "button", text: label, onclick: fn }));
  }

  // One line per mapped status, for an admin who cannot edit right now.
  function mappingSummary(m) {
    const parts = MAPPABLE.filter(([s]) => m.status_map && m.status_map[s]).map(([s, lbl]) => `${lbl} → ${m.status_map[s].name || m.status_map[s].id}`);
    return el("p", { class: "muted", text: `Linked to ${m.project_key}: ${parts.join(", ") || "no statuses mapped"}.` });
  }

  function importForm(base, m) {
    const key = el("input", { type: "text", placeholder: `${m.project_key}-123`, "aria-label": "Jira issue key", autocomplete: "off", spellcheck: "false", maxlength: "21" });
    const mode = el(
      "select",
      { "aria-label": "Import as" },
      el("option", { value: "single", text: "one task" }),
      el("option", { value: "parent", text: "parent (agents add sub-tasks)" })
    );
    const go = el("button", { class: "btn btn-primary btn-sm", type: "submit", text: "Import" });
    const form = el(
      "form",
      { class: "jira-import" },
      el("label", { class: "opt" }, "Issue", key),
      el("label", { class: "opt" }, "As", mode),
      go
    );
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const k = key.value.trim().toUpperCase();
      if (!ISSUE_KEY.test(k)) {
        fail(new Error(`Enter an issue key like ${m.project_key}-123`));
        key.focus();
        return;
      }
      go.disabled = true;
      try {
        const r = await post(`${base}/import`, { key: k, mode: mode.value });
        toast(r && r.id ? `${k} is task #${r.id}` : `Imported ${k}`);
        closeModal(true);
        scheduleRefresh(0);
        if (r && r.id) openDrawer(r.id);
      } catch (err) {
        fail(err);
        go.disabled = false;
      }
    });
    return el(
      "div",
      { class: "jira-sec" },
      el("h3", { text: "Import an issue" }),
      el("p", { class: "muted", text: "Creates one anchor task linked to the issue. Importing the same issue again opens the existing task." }),
      form
    );
  }

  async function boardModal() {
    const board = state.board;
    if (!isAdmin(board)) return;
    const base = `/api/boards/${encodeURIComponent(board)}/jira`;
    let m;
    // The board link and the account state are independent: a failed account request must not
    // keep the modal from opening (the link is still shown, read-only).
    const [boardRes, accRes] = await Promise.allSettled([getOrNull(base), refreshAccount()]);
    if (boardRes.status === "rejected") return fail(boardRes.reason);
    if (accRes.status === "rejected") fail(accRes.reason);
    m = boardRes.value && boardRes.value.project_key ? boardRes.value : null; // null / {} / 404 = board not linked
    const st = accountState(jira.account);
    const canEdit = st === "ok";

    const body = el("div", { class: "modal-body" });
    const close = el("button", { class: "btn btn-ghost", type: "button", text: "Close", onclick: () => closeModal(false) });
    const save = el("button", { class: "btn btn-primary", type: "button", text: m ? "Save" : "Link board", hidden: !canEdit });
    const remove = el("button", { class: "btn btn-danger", type: "button", text: "Unlink", hidden: !m });
    const node = el(
      "div",
      { class: "modal jira", role: "dialog", "aria-modal": "true", "aria-label": "Jira link" },
      el(
        "div",
        { class: "modal-head" },
        el("h2", { text: `Jira for ${board}` }),
        el("span", { class: "spacer" }),
        el("button", { class: "icon-btn", type: "button", "aria-label": "Close", onclick: () => closeModal(false) }, icon("x"))
      ),
      body,
      el("div", { class: "modal-foot" }, el("div", { class: "row-actions" }, remove), el("div", { class: "row-actions" }, close, save))
    );

    remove.addEventListener("click", async () => {
      const ok = await confirmDialog(`Unlink ${board} from Jira?`, "Kanban stops updating Jira for this board. Tasks keep their Jira links.", "Unlink", true);
      if (!ok) return boardModal();
      try {
        await sendJSON("DELETE", base);
        toast(`${board} unlinked from Jira`);
      } catch (e) {
        fail(e);
      }
      boardModal();
    });

    if (!canEdit) {
      body.append(accountNotice(st));
      if (m) body.append(mappingSummary(m)); // import also needs the importer's own Jira token
      openModal(node);
      return;
    }

    // project + status mapping (needs the admin's own Jira token to list projects and statuses)
    const project = el("select", { "aria-label": "Jira project", required: true }, el("option", { value: "", text: "Loading…" }));
    const selects = {};
    const rows = MAPPABLE.map(([s, lbl, required]) => {
      selects[s] = el("select", { "aria-label": `Jira status for ${lbl}`, disabled: true });
      return el("label", { class: "opt" }, el("span", { class: "jira-from", text: `${lbl}${required ? " (required)" : ""} →` }), selects[s]);
    });
    const comment = el("input", { type: "checkbox", checked: !m || m.comment_on_done !== false });
    let names = new Map(); // Jira status id -> name, for the stored {id, name}
    let loadSeq = 0;

    async function loadStatuses(projectKey) {
      const seq = ++loadSeq;
      for (const [s] of MAPPABLE) {
        selects[s].replaceChildren(el("option", { value: "", text: projectKey ? "Loading…" : "Choose a project first" }));
        selects[s].disabled = true;
      }
      if (!projectKey) return;
      let list;
      try {
        const r = await api(`${base}/statuses?` + new URLSearchParams({ project_key: projectKey }));
        list = (r && r.statuses) || [];
      } catch (e) {
        if (seq === loadSeq) fail(e);
        return;
      }
      if (seq !== loadSeq) return; // the project changed again meanwhile
      names = new Map(list.map((x) => [String(x.id), x.name]));
      const keep = m && m.project_key === projectKey ? m.status_map || {} : {};
      for (const [s, , required] of MAPPABLE) {
        const sel = selects[s];
        sel.replaceChildren(
          el("option", { value: "", text: required ? "Choose a Jira status" : "Not mapped" }),
          ...list.map((x) => el("option", { value: String(x.id), text: x.name }))
        );
        const cur = keep[s] && String(keep[s].id);
        sel.value = cur && names.has(cur) ? cur : "";
        sel.disabled = false;
      }
    }

    project.addEventListener("change", () => loadStatuses(project.value));
    save.addEventListener("click", async () => {
      if (!project.value) return fail(new Error("Choose a Jira project"));
      const status_map = {};
      for (const [s] of MAPPABLE) if (selects[s].value) status_map[s] = { id: selects[s].value, name: names.get(selects[s].value) || "" };
      if (!status_map.done) return fail(new Error("Map Done to a Jira status"));
      save.disabled = true;
      try {
        await sendJSON("PUT", base, { project_key: project.value, status_map, comment_on_done: comment.checked });
        toast(`${board} linked to ${project.value}`);
        boardModal(); // reopen with the saved mapping (and the import form)
      } catch (e) {
        fail(e);
        save.disabled = false;
      }
    });

    body.append(
      el(
        "div",
        { class: "jira-sec" },
        el("h3", { text: "Project and statuses" }),
        el("p", { class: "muted", text: "When a linked task reaches a mapped status, its Jira issue moves once, as the person who changed the task. Sub-tasks never touch Jira." }),
        el("div", { class: "jira-map" }, el("label", { class: "opt" }, el("span", { class: "jira-from", text: "Project" }), project), rows),
        el("label", { class: "toggle" }, comment, el("span", { class: "toggle-track" }), el("span", { text: "Comment on the issue when the task is done" }))
      ),
      m ? importForm(base, m) : null
    );
    openModal(node);

    let projects;
    try {
      const r = await api("/api/jira/projects");
      projects = Array.isArray(r) ? r : (r && r.projects) || [];
    } catch (e) {
      project.replaceChildren(el("option", { value: "", text: "Could not load projects" }));
      return fail(e);
    }
    project.replaceChildren(el("option", { value: "", text: "Choose a project" }), ...projects.map((p) => el("option", { value: p.key, text: p.name ? `${p.key} · ${p.name}` : p.key })));
    if (m && !projects.some((p) => p.key === m.project_key)) project.append(el("option", { value: m.project_key, text: `${m.project_key} (not visible to you)` }));
    project.value = m ? m.project_key : "";
    loadStatuses(project.value);
  }

  // ------------------------------------------------------------ init
  async function init() {
    try {
      jira.me = await api("/api/me");
      jira.account = await loadAccount();
    } catch {
      return;
    }
    if (!jira.on) return;
    renderMenu();
    const btn = $("#jira-btn");
    if (btn) {
      btn.append(icon("jira"));
      btn.addEventListener("click", boardModal);
    }
    updateBoardButton();
    const sel = $("#f-board");
    if (sel) {
      sel.addEventListener("change", updateBoardButton);
      new MutationObserver(updateBoardButton).observe(sel, { childList: true }); // options arrive after the first fetch
    }
    if (flag === "connected") {
      if (accountState(jira.account) === "pick_site") pickSite();
      else toast("Jira connected");
    }
  }

  init();
})();

"use strict";
/* The "Repositories" section of the board page: linked repositories, their webhook, connect and pick projects.
   Backend: server/routes/repos.py. Loaded after app-boards.js, which calls bdRepos() and loadRepos(). */

const REPO_WORDS = {
  gitlab: { items: "merge request", none: "No project found. You need the Maintainer or Owner role.", some: "Projects where you are a Maintainer or Owner." },
  github: { items: "pull request", none: "No repository found. The GitHub App must be installed on it, and you need write access.", some: "Repositories the GitHub App can see and you can write to." },
};

// The provider sends the browser back with ?connect=<provider>: the picker opens once the board page has loaded.
let connectReturn = new URLSearchParams(location.search).get("connect");

async function loadRepos(name) {
  try {
    const data = await api(boardPath(name, "/repos"));
    if (bp.name !== name) return;
    const changed = JSON.stringify(data) !== JSON.stringify(bp.repos);
    bp.repos = data;
    if (changed && !panelTyping()) renderPanel();
    if (connectReturn && bp.data && canAdminBoard(name, bp.data)) {
      const p = data.providers.find((x) => x.name === connectReturn);
      connectReturn = null;
      if (p) openRepoPicker(name, p);
    }
  } catch (e) {
    if (bp.name === name) fail(e);
  }
}

async function startConnect(name, provider, btn) {
  btn.disabled = true;
  try {
    const r = await post(boardPath(name, "/connect"), { provider });
    location.assign(r.url);
  } catch (e) {
    btn.disabled = false;
    fail(e);
  }
}

function hookState(r) {
  if (!r.webhook) return ["off", "No webhook"];
  if (!r.last_event_at) return ["wait", "Webhook on, no event yet"];
  return ["ok", `Last event ${ago(r.last_event_at)}`];
}

function bdRepos(d, admin) {
  const data = bp.repos;
  const connect =
    admin && data
      ? data.providers.map((p) => {
          const b = fk("connect:" + p.name, el("button", { class: "btn btn-sm", type: "button" }, icon("plus", "sm"), `Add from ${p.label}`));
          b.addEventListener("click", () => startConnect(d.name, p.name, b));
          return b;
        })
      : [];
  const sec = section("Repositories", "Merge request and pipeline states show on tasks as they happen.", connect.length ? el("div", { class: "row-actions" }, connect) : null);
  if (!data) {
    sec.append(skEl("div", "sk-row", [1]));
    return sec;
  }
  if (!data.repos.length) {
    sec.append(el("div", { class: "empty bd-empty" }, icon("pr"), el("p", { text: data.providers.length ? "No repository is linked yet." : "No repository is linked. Connecting GitHub or GitLab is not set up on this server." })));
    return sec;
  }
  sec.append(el("ul", { class: "repo-list bd-flush" }, data.repos.map((r) => repoRow(d, r, admin))));
  return sec;
}

function repoRow(d, r, admin) {
  const [kind, text] = hookState(r);
  const toggle = el("input", { type: "checkbox" });
  toggle.checked = r.auto_close;
  toggle.disabled = !admin;
  toggle.addEventListener("change", async () => {
    try {
      await sendJSON("PUT", boardPath(d.name, `/repos/${r.id}`), { auto_close: toggle.checked });
      toast(toggle.checked ? `A merged ${REPO_WORDS[r.provider].items} closes its task` : `A merged ${REPO_WORDS[r.provider].items} leaves its task open`);
    } catch (e) {
      fail(e);
    }
    loadRepos(d.name);
  });
  const rm = admin ? fk("repo-rm:" + r.id, el("button", { class: "icon-btn lane-rm", type: "button", "aria-label": `Remove ${r.path}`, title: "Remove repository" }, icon("trash"))) : null;
  if (rm) rm.addEventListener("click", () => removeRepo(d.name, r));
  return el(
    "li",
    { class: "lane-row repo-row" },
    el(
      "div",
      { class: "lane-name" },
      el("a", { class: "repo-path", href: r.url, target: "_blank", rel: "noopener noreferrer", text: r.path }),
      el("span", { class: "muted lane-count repo-hook", "data-hook": kind, text })
    ),
    el("label", { class: "toggle", title: `Close a task in review when its ${REPO_WORDS[r.provider].items} is merged` }, fk("repo-close:" + r.id, toggle), el("span", { class: "toggle-track" }), el("span", { text: "Close on merge" })),
    rm
  );
}

async function removeRepo(name, r) {
  const ok = await confirmDialog(`Remove “${r.path}”?`, `Tasks keep their links, but ${REPO_WORDS[r.provider].items} and pipeline states stop updating.`, "Remove repository", true);
  if (!ok) return;
  try {
    const out = await sendJSON("DELETE", boardPath(name, `/repos/${r.id}`));
    toast(`Removed ${r.path}`);
    if (out.hook_left) openModal(hookLeftDialog(r));
  } catch (e) {
    fail(e);
  }
  loadRepos(name);
}

function hookLeftDialog(r) {
  return el(
    "div",
    { class: "modal bm", role: "dialog", "aria-modal": "true", "aria-label": "Delete the webhook" },
    el("div", { class: "modal-head" }, el("h2", { text: "Delete the webhook on GitLab" })),
    el("div", { class: "modal-body" }, el("p", {}, "This server no longer accepts events from the webhook, but it still exists on GitLab. Delete the one named “Agent Kanban” in the ", el("a", { href: r.hooks_url, target: "_blank", rel: "noopener noreferrer", text: "project's webhook settings" }), ".")),
    el("div", { class: "modal-foot" }, el("span"), el("button", { class: "btn btn-primary", type: "button", text: "Done", onclick: () => closeModal(true) }))
  );
}

// ---------------------------------------------------------------- project picker (after connecting)
function openRepoPicker(name, provider) {
  const words = REPO_WORDS[provider.name];
  const search = el("input", { class: "input", type: "search", placeholder: "Search projects", "aria-label": "Search projects", autocomplete: "off", spellcheck: "false" });
  const list = el("ul", { class: "lane-list repo-pick" });
  const note = el("p", { class: "muted", role: "status", text: "Loading projects…" });
  let run = 0;
  let timer = null;

  const row = (p) => {
    const btn = el("button", { class: "btn btn-sm", type: "button", "aria-label": `${p.linked ? "Renew the webhook of" : "Add"} ${p.path}`, text: p.linked ? "Renew webhook" : "Add" });
    if (p.linked && provider.name === "github") { // the App's webhook needs no renewal
      btn.disabled = true;
      btn.textContent = "Added";
      btn.setAttribute("aria-label", `${p.path} is added`);
    }
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      btn.textContent = "Adding…";
      try {
        const out = await post(boardPath(name, "/repos"), { provider: provider.name, project_id: p.id });
        btn.textContent = "Added";
        toast(out.imported === null ? `Added ${p.path}, but its recent ${words.items}s could not be read` : `Added ${p.path}`);
        loadRepos(name);
      } catch (e) {
        btn.disabled = false;
        btn.textContent = p.linked ? "Renew webhook" : "Add";
        fail(e);
      }
    });
    return el("li", { class: "lane-row" }, el("span", { class: "repo-path", text: p.path }), btn);
  };
  const load = async () => {
    const mine = ++run;
    try {
      const { projects, install_url } = await api(boardPath(name, "/connect/projects?" + new URLSearchParams({ provider: provider.name, q: search.value.trim() })));
      if (mine !== run) return;
      list.replaceChildren(...projects.map(row));
      list.hidden = !projects.length;
      note.replaceChildren(projects.length ? words.some : words.none);
      if (install_url) note.append(" ", el("a", { href: install_url, target: "_blank", rel: "noopener noreferrer", text: "Choose repositories on GitHub" }));
    } catch (e) {
      if (mine !== run) return;
      list.hidden = true;
      note.textContent = e.message;
    }
  };
  search.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(load, 250);
  });
  list.hidden = true;
  // Back from choosing repositories in the other tab: show them.
  if (provider.name === "github") window.addEventListener("focus", load);
  const node = el(
    "div",
    { class: "modal bm", role: "dialog", "aria-modal": "true", "aria-label": "Add repositories" },
    el("div", { class: "modal-head" }, el("h2", { text: `Add repositories from ${provider.label}` })),
    el("div", { class: "modal-body" }, search, note, list),
    el("div", { class: "modal-foot" }, el("span"), el("button", { class: "btn btn-primary", type: "button", text: "Done", onclick: () => closeModal(true) }))
  );
  openModal(node, () => {
    run++;
    clearTimeout(timer);
    window.removeEventListener("focus", load);
    sendJSON("DELETE", boardPath(name, "/connect")).catch(() => {}); // revokes the token; it expires on its own too
    loadRepos(name);
  });
  load();
}

"use strict";
/* API tokens page. Loaded after the app-*.js files and app.js and reuses their helpers ($, el, openModal,
   closeModal, toast, confirmDialog, fail). All text reaches the DOM through textContent (via el()).
   Shown only for a signed-in browser user: a token cannot mint or revoke tokens. */
(() => {
  if (typeof el !== "function" || typeof openModal !== "function") return;

  const ORIGIN = location.origin;
  let revealed = null;

  async function api(method, path, body) {
    const res = await fetch(path, {
      method,
      credentials: "same-origin",
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "HTTP " + res.status);
    return data;
  }

  const day = (ts) => (ts ? new Date(ts * 1000).toISOString().slice(0, 10) : "—");
  const ago = (ts) => {
    if (!ts) return "never";
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 90) return "just now";
    if (s < 5400) return Math.round(s / 60) + " min ago";
    if (s < 129600) return Math.round(s / 3600) + " h ago";
    return Math.round(s / 86400) + " d ago";
  };

  function copyButton(getText, label) {
    const b = el("button", { class: "btn btn-sm", type: "button", text: label || "Copy" });
    b.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(getText());
        const prev = b.textContent;
        b.textContent = "Copied";
        setTimeout(() => (b.textContent = prev), 1500);
      } catch (e) {
        toast("Copy failed: select the text and copy it by hand", "err");
      }
    });
    return b;
  }

  function reveal(created) {
    const login = `printf %s '${created.token}' | agent-kanban login --url ${ORIGIN} --token-stdin`;
    const tokenInput = el("input", {
      class: "tk-secret mono",
      readonly: true,
      value: created.token,
      "aria-label": "API token",
    });
    return el(
      "div",
      { class: "tk-reveal" },
      el("p", { class: "tk-warn", text: "Copy this token now. It is shown only once." }),
      el("div", { class: "tk-secret-row" }, tokenInput, copyButton(() => created.token, "Copy token")),
      el(
        "p",
        { class: "tk-next" },
        "Then sign the agent in, or follow the ",
        el("a", { href: "/guide", target: "_blank", rel: "noopener", text: "setup guide" }),
        "."
      ),
      el("pre", { class: "tk-code mono", text: login }),
      copyButton(() => login, "Copy login command")
    );
  }

  function tokenRow(t) {
    const state = t.revoked ? "revoked" : t.expires_at && t.expires_at * 1000 < Date.now() ? "expired" : "active";
    const revoke = el("button", { class: "btn btn-sm btn-danger", type: "button", text: "Revoke" });
    revoke.addEventListener("click", async () => {
      const ok = await confirmDialog("Revoke token", `“${t.name}” stops working immediately.`, "Revoke", true);
      if (!ok) return;
      try {
        await api("DELETE", "/api/tokens/" + t.id);
        toast("Token revoked");
        openTokens();
      } catch (e) {
        fail(e);
      }
    });
    return el(
      "li",
      { class: "tk-row tk-" + state },
      el("div", { class: "tk-row-main" }, el("strong", { text: t.name }), el("span", { class: "tk-state", text: state })),
      el(
        "div",
        { class: "tk-row-meta" },
        el("span", { text: "Last used " + ago(t.last_used_at) }),
        el("span", { text: "Expires " + day(t.expires_at) })
      ),
      state === "active" ? revoke : null
    );
  }

  // An OAuth grant: an app the user allowed through the browser (Claude Code, `agent-kanban login`).
  function grantRow(g) {
    const revoke = el("button", { class: "btn btn-sm btn-danger", type: "button", text: "Revoke" });
    revoke.addEventListener("click", async () => {
      const ok = await confirmDialog("Disconnect app", `“${g.client_name}” loses access and must sign in again.`, "Revoke", true);
      if (!ok) return;
      try {
        await api("DELETE", "/api/oauth/grants/" + g.id);
        toast("App disconnected");
        openTokens();
      } catch (e) {
        fail(e);
      }
    });
    return el(
      "tr",
      { class: "tk-grant-row" },
      el("td", { text: g.client_name }),
      el("td", { text: day(g.created_at) }),
      el("td", { text: ago(g.last_used_at) }),
      el("td", {}, revoke)
    );
  }

  function grantsSection(grants) {
    if (!grants.length) return null;
    return el(
      "div",
      { class: "tk-grants" },
      el("h3", { text: "Connected apps" }),
      el("p", { class: "muted", text: "Apps you allowed by signing in through the browser. They renew their access on their own until you revoke them." }),
      el(
        "div",
        { class: "tk-table-wrap" },
        el(
          "table",
          { class: "tk-table" },
          el("thead", {}, el("tr", {}, ...["App", "Connected", "Last used", ""].map((h) => el("th", { text: h })))),
          el("tbody", {}, ...grants.map((g) => grantRow(g)))
        )
      )
    );
  }

  async function openTokens() {
    let list = [];
    let grants = [];
    try {
      [list, grants] = await Promise.all([
        api("GET", "/api/tokens").then((r) => r.tokens),
        api("GET", "/api/oauth/grants").then((r) => r.grants).catch(() => []),
      ]);
    } catch (e) {
      return fail(e);
    }
    const name = el("input", {
      class: "tk-input",
      placeholder: "laptop",
      maxlength: "100",
      autocomplete: "off",
      "aria-label": "Token name",
    });
    const days = el(
      "select",
      { class: "tk-input", "aria-label": "Expires" },
      ...[30, 90, 180, 365].map((d) => el("option", { value: String(d), text: d + " days", selected: d === 90 }))
    );
    const error = el("p", { class: "tk-error", hidden: true });
    const create = el("button", { class: "btn btn-primary", type: "button", text: "Create token", disabled: true });
    name.addEventListener("input", () => {
      create.disabled = !name.value.trim();
      error.hidden = true;
    });
    create.addEventListener("click", async () => {
      const trimmed = name.value.trim();
      if (!trimmed) {
        error.hidden = false;
        error.textContent = "Name is required.";
        name.focus();
        return;
      }
      create.disabled = true;
      try {
        revealed = await api("POST", "/api/tokens", { name: trimmed, expires_in_days: Number(days.value) });
        openTokens();
      } catch (e) {
        create.disabled = false;
        error.hidden = false;
        error.textContent = e.message || String(e);
      }
    });
    const close = el("button", { class: "btn btn-ghost", type: "button", text: "Close" });
    close.addEventListener("click", () => {
      revealed = null;
      closeModal(false);
    });
    const rows = list.length
      ? el("ul", { class: "tk-list" }, ...list.map(tokenRow))
      : el("p", { class: "muted", text: "No tokens yet." });
    const node = el(
      "div",
      { class: "modal tk-modal", role: "dialog", "aria-modal": "true", "aria-label": "API tokens" },
      el("div", { class: "modal-head" }, el("h2", { text: "API tokens" })),
      el(
        "div",
        { class: "modal-body" },
        el("p", {
          class: "tk-lead",
          text: "A token lets an agent act as you. Same access as this login. It cannot create or revoke tokens.",
        }),
        revealed ? reveal(revealed) : null,
        el(
          "form",
          { class: "tk-form", onsubmit: (ev) => ev.preventDefault() },
          el("label", { class: "tk-field" }, el("span", { text: "Name" }), name),
          el("label", { class: "tk-field tk-field-days" }, el("span", { text: "Expires" }), days),
          error,
          create
        ),
        el("h3", { class: "tk-list-title", text: "Your tokens" }),
        rows,
        grantsSection(grants)
      ),
      el("div", { class: "modal-foot" }, el("span"), el("div", { class: "row-actions" }, close))
    );
    openModal(node);
    if (!revealed) name.focus();
  }

  async function init() {
    let me;
    try {
      me = await api("GET", "/api/me");
    } catch (e) {
      return;
    }
    if (me.kind !== "user") return;
    const hook = document.getElementById("menu-tokens-hook");
    const existing = document.getElementById("tokens-btn");
    let btn;
    if (existing) {
      btn = existing;
      if (!btn.textContent.trim()) btn.textContent = "API tokens";
      btn.addEventListener("click", () => openTokens());
    } else if (hook) {
      // the hook is a container: put a real button in it so the entry is
      // reachable by keyboard (a div with a click handler is not).
      btn = el("button", { class: "user-item", type: "button", text: "API tokens" });
      btn.addEventListener("click", () => openTokens());
      hook.replaceChildren(btn);
      hook.hidden = false;
    } else {
      btn = el("button", { class: "btn btn-ghost btn-sm", id: "tokens-btn", type: "button", text: "API tokens" });
      btn.addEventListener("click", () => openTokens());
      const anchor = document.getElementById("theme-btn");
      if (anchor) anchor.before(btn);
      else document.querySelector(".topbar").append(btn);
    }
  }

  init();
})();

"use strict";
/* Agent Kanban — sign-in screen, user menu and board members panel.
   Loaded BEFORE the app-*.js files (so their first request can call onAuthRequired()) and uses their
   helpers (el, api, post, openModal, ...) only inside functions that run after every file is loaded. */

const auth = { me: null, shown: false };

// The operator's own site (KANBAN_HOME_URL), public like /auth/providers: shown in the sidebar and on the
// sign-in screen. The server only answers an absolute http(s) URL, so it is safe as an href.
const authSite = fetch("/auth/site")
  .then((r) => (r.ok ? r.json() : {}))
  .catch(() => ({}));
authSite.then((s) => {
  const a = document.getElementById("home-link");
  if (!a || !s.home_url) return;
  a.href = s.home_url;
  a.title = `Back to ${s.home_label}`;
  document.getElementById("home-label").textContent = s.home_label;
  a.hidden = false;
});

// Called by app-base.js (httpError) when any request answers 401: cover the page with the sign-in screen (once).
function onAuthRequired() {
  if (auth.shown) return;
  auth.shown = true;
  const card = el("div", { class: "auth-card", role: "dialog", "aria-modal": "true", "aria-label": "Sign in" });
  const gate = el("div", { class: "auth-gate", id: "auth-gate" }, card);
  card.append(el("span", { class: "logo auth-logo", "aria-hidden": "true" }), el("h1", { text: "Agent Kanban" }), el("p", { class: "auth-lead", text: "The task board for your AI agents. Sign in to continue." }));
  const guide = el("p", { class: "auth-note" }, el("a", { href: "/guide", text: "How to connect your agents (MCP setup)" }));
  document.body.append(gate);
  const next = encodeURIComponent(location.pathname + location.search);
  fetch("/auth/providers")
    .then((r) => r.json())
    .then((list) => {
      if (!Array.isArray(list) || !list.length) {
        card.append(el("p", { class: "auth-note", text: "No sign-in provider is configured on this server." }));
        return;
      }
      for (const p of list) {
        card.append(
          el("a", { class: "btn btn-primary auth-btn", href: `/auth/login?provider=${encodeURIComponent(p.name)}&next=${next}`, text: `Sign in with ${p.label}` })
        );
      }
      card.querySelector("a").focus();
    })
    .catch(() => card.append(el("p", { class: "auth-note", text: "Could not load the sign-in options. Reload to retry." })))
    .finally(() => {
      card.append(guide);
      authSite.then((s) => s.home_url && card.append(el("p", { class: "auth-note" }, el("a", { href: s.home_url, text: `← Back to ${s.home_label}` }))));
    });
}

const boardRole = (board) => (auth.me && auth.me.boards && auth.me.boards[board]) || null;

// Login is enough: every signed-in user can write, and every member of a board administers it.
// The members panel is therefore a plain list: invite by email, remove a member - no roles.
function updateControls() {
  if (!auth.me) return;
  $("#new-btn").hidden = false;
  const members = $("#members-btn");
  if (members) members.hidden = !(state.board !== "*" && boardRole(state.board));
}

function renderUserMenu() {
  const u = auth.me.user;
  if (auth.me.kind !== "user" || !u) return; // KANBAN_AUTH=off (SYSTEM) or a token: no personal menu
  const name = u.name || u.email || `user #${u.id}`;
  $("#user-btn").replaceChildren(avatar(name), el("span", { class: "user-name", text: name }));
  $("#user-id").replaceChildren(
    el("strong", { text: name }),
    u.email ? el("span", { class: "muted", text: u.email }) : el("span", { class: "muted", text: "No verified email" }),
    auth.me.is_owner ? el("span", { class: "tag", text: "owner" }) : null
  );
  $("#user-menu").hidden = false;
  const pop = $("#user-pop");
  const toggle = (open) => {
    pop.hidden = !open;
    $("#user-btn").setAttribute("aria-expanded", String(open));
  };
  $("#user-btn").addEventListener("click", (e) => {
    e.stopPropagation();
    toggle(pop.hidden);
  });
  document.addEventListener("click", (e) => {
    if (!pop.hidden && !pop.contains(e.target)) toggle(false);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !pop.hidden) toggle(false);
  });
  $("#signout-btn").addEventListener("click", signOut);
}

async function signOut() {
  try {
    const r = await post("/auth/logout", {});
    location.href = r.logout_url || "/";
  } catch (e) {
    fail(e);
  }
}

// ---------------------------------------------------------------- members panel (board members)
const sendJSON = (method, path, body) =>
  api(path, { method, headers: { "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body) });

function roleSelect(value, onchange) {
  const s = el("select", { class: "member-role", "aria-label": "Role" }, BOARD_ROLES.map((r) => el("option", { value: r, text: r })));
  s.value = value;
  s.addEventListener("change", onchange);
  return s;
}

// The members list and the invite form for one board, as a node that can sit in a modal or a drawer.
// `load()` fetches and paints the list; the caller decides what to do when it rejects.
function membersPanel(board) {
  const base = `/api/boards/${encodeURIComponent(board)}`;
  const list = el("div", { class: "member-list" });
  const email = el("input", { type: "email", placeholder: "name@example.com", "aria-label": "Email to invite", autocomplete: "off", required: true });
  const invite = el("button", { class: "btn btn-primary", type: "submit", text: "Invite" });
  const form = el(
    "form",
    { class: "member-invite" },
    el("label", { class: "opt" }, "Email", email),
    invite
  );
  const node = el("div", { class: "members-panel" }, list, form, el("p", { class: "muted member-hint", text: "An invited person joins the board the first time they sign in with that (verified) email." }));

  async function load() {
    const { members } = await api(`${base}/members`);
    list.replaceChildren(
      ...members.map((m) => {
        const label = m.name || m.email || `user #${m.user_id}`;
        const isMe = !!(auth.me && auth.me.user && auth.me.user.id === m.user_id);
        const sel = roleSelect(m.role, async () => {
          try {
            await sendJSON("PUT", `${base}/members/${m.user_id}`, { role: sel.value });
            toast(`${label} is now ${sel.value}`);
            if (isMe) location.reload(); // our own permissions changed
          } catch (e) {
            fail(e);
            sel.value = m.role;
          }
        });
        const rm = el("button", { class: "icon-btn", type: "button", "aria-label": `Remove ${label}`, title: "Remove" }, icon("x"));
        rm.addEventListener("click", async () => {
          rm.disabled = true;
          try {
            await sendJSON("DELETE", `${base}/members/${m.user_id}`);
            toast(`Removed ${label}`);
            if (isMe) location.reload();
            else await load();
          } catch (e) {
            fail(e);
            rm.disabled = false;
          }
        });
        return el(
          "div",
          { class: "member-row" },
          avatar(label),
          el("div", { class: "member-who" }, el("span", { class: "member-name", text: label }), m.name && m.email ? el("span", { class: "muted", text: m.email }) : null, !m.name ? el("span", { class: "tag", text: "invited" }) : null),
          rm
        );
      })
    );
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    invite.disabled = true;
    try {
      const out = await post(`${base}/invites`, { email: email.value.trim() });
      toast(out.pending ? `Invited ${out.email}` : `Added ${out.email}`);
      email.value = "";
      await load();
    } catch (err) {
      fail(err);
    } finally {
      invite.disabled = false;
    }
  });
  return { node, load };
}

async function membersModal(board = state.board) {
  if (board === "*" || boardRole(board) !== "admin") return;
  const panel = membersPanel(board);
  const node = el(
    "div",
    { class: "modal members", role: "dialog", "aria-modal": "true", "aria-label": "Board members" },
    el("div", { class: "modal-head" }, el("h2", { text: `Members of ${board}` }), el("span", { class: "spacer" }), el("button", { class: "icon-btn", type: "button", "aria-label": "Close", onclick: () => closeModal(false) }, icon("x"))),
    el("div", { class: "modal-body" }, panel.node)
  );
  openModal(node);
  try {
    await panel.load();
  } catch (e) {
    fail(e);
    closeModal(false);
  }
}

async function authInit() {
  try {
    auth.me = await api("/api/me");
  } catch (e) {
    return fail(e); // a 401 already raised the sign-in screen
  }
  $("#members-btn").append(icon("users"));
  $("#members-btn").addEventListener("click", () => membersModal());
  renderUserMenu();
  updateControls();
  $("#f-board").addEventListener("change", updateControls);
  new MutationObserver(updateControls).observe($("#f-board"), { childList: true }); // options arrive after the first fetch
}
document.addEventListener("DOMContentLoaded", authInit);

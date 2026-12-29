"use strict";
/* Agent Kanban — web UI v3. Vanilla JS, no build step, no external requests.
   Every piece of task/agent text reaches the DOM through textContent (via el()),
   never through innerHTML.
   The UI is plain scripts sharing one global scope, loaded in order by index.html: app-base (helpers, api,
   formatting, modal), app-state, the views (app-board, app-needs, app-backlog, app-agents, app-dashboard, app-history),
   app-drawer, then app.js (new task, keys, live updates, init). Top-level code may only call what an
   earlier file (or its own) defines; function bodies run later and can use anything. */

// ---------------------------------------------------------------- helpers
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const SVGNS = "http://www.w3.org/2000/svg";
const P = (d) => ["path", { d }];
const ICONS = {
  search: [["circle", { cx: 11, cy: 11, r: 7 }], P("m20 20-3.5-3.5")],
  plus: [P("M12 5v14M5 12h14")],
  x: [P("M18 6 6 18M6 6l12 12")],
  "chevron-left": [P("m15 18-6-6 6-6")],
  inbox: [P("M22 12h-6l-2 3h-4l-2-3H2"), P("M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z")],
  board: [["rect", { x: 3, y: 3, width: 18, height: 18, rx: 2 }], P("M8 7v7M12 7v4M16 7v9")],
  users: [P("M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"), ["circle", { cx: 9, cy: 7, r: 4 }], P("M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75")],
  sun: [["circle", { cx: 12, cy: 12, r: 4 }], P("M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41")],
  moon: [P("M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z")],
  monitor: [["rect", { x: 2, y: 3, width: 20, height: 14, rx: 2 }], P("M8 21h8M12 17v4")],
  keyboard: [["rect", { x: 2, y: 6, width: 20, height: 12, rx: 2 }], P("M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10")],
  link: [P("M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"), P("M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71")],
  pr: [["circle", { cx: 18, cy: 18, r: 3 }], ["circle", { cx: 6, cy: 6, r: 3 }], P("M13 6h3a2 2 0 0 1 2 2v7M6 9v12")],
  check: [P("M20 6 9 17l-5-5")],
  alert: [P("M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"), P("M12 9v4M12 17h.01")],
  pause: [["rect", { x: 6, y: 4, width: 4, height: 16, rx: 1 }], ["rect", { x: 14, y: 4, width: 4, height: 16, rx: 1 }]],
  play: [P("M6 3l14 9-14 9V3z")],
  arrow: [P("M5 12h14M12 5l7 7-7 7")],
  chevl: [P("M19 12H5M12 19l-7-7 7-7")],
  message: [P("M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z")],
  pulse: [P("M22 12h-4l-3 9L9 3l-3 9H2")],
  shield: [P("M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z")],
  file: [P("M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"), P("M14 2v6h6M16 13H8M16 17H8")],
  copy: [["rect", { x: 9, y: 9, width: 13, height: 13, rx: 2 }], P("M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1")],
  clock: [["circle", { cx: 12, cy: 12, r: 10 }], P("M12 6v6l4 2")],
  rotate: [P("M3 12a9 9 0 1 0 3-6.7L3 8"), P("M3 3v5h5")],
  userx: [["circle", { cx: 9, cy: 7, r: 4 }], P("M2 21v-2a4 4 0 0 1 4-4h6a4 4 0 0 1 4 4v2M17 8l5 5M22 8l-5 5")],
  chart: [P("M3 3v16a2 2 0 0 0 2 2h16"), P("M8 16v-5M12 16V8M16 16v-3M20 16V6")],
  info: [["circle", { cx: 12, cy: 12, r: 10 }], P("M12 16v-4M12 8h.01")],
  sliders: [P("M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6")],
  archive: [["rect", { x: 2, y: 3, width: 20, height: 5, rx: 1 }], P("M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8M10 12h4")],
  trash: [P("M3 6h18M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2")],
  edit: [P("M12 20h9"), P("M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z")],
  bold: [P("M7 5h6a3.5 3.5 0 0 1 0 7H7zM7 12h7a3.5 3.5 0 0 1 0 7H7z")],
  italic: [P("M19 4h-9M14 20H5M15 4 9 20")],
  code: [P("m16 18 6-6-6-6M8 6l-6 6 6 6")],
  heading: [P("M6 4v16M18 4v16M6 12h12")],
  list: [P("M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01")],
  quote: [P("M10 11H6a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v7c0 2.5-1.5 4-4 5M20 11h-4a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v7c0 2.5-1.5 4-4 5")],
  image: [["rect", { x: 3, y: 3, width: 18, height: 18, rx: 2 }], ["circle", { cx: 9, cy: 9, r: 2 }], P("m21 15-3.1-3.1a2 2 0 0 0-2.8 0L6 21")],
  layers: [P("M12 2 2 7l10 5 10-5-10-5Z"), P("M2 17l10 5 10-5M2 12l10 5 10-5")],
  menu: [P("M3 6h18M3 12h18M3 18h18")],
  panel: [["rect", { x: 3, y: 3, width: 18, height: 18, rx: 2 }], P("M9 3v18")],
  book: [P("M4 19.5A2.5 2.5 0 0 1 6.5 17H20"), P("M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z")],
  unlock: [["rect", { x: 3, y: 11, width: 18, height: 11, rx: 2 }], P("M7 11V7a5 5 0 0 1 9.9-1")],
  home: [P("M3 10.5 12 3l9 7.5"), P("M5 9.5V21h14V9.5"), P("M10 21v-6h4v6")],
  calendar: [["rect", { x: 3, y: 4, width: 18, height: 18, rx: 2 }], P("M16 2v4M8 2v4M3 10h18")],
  "calendar-days": [["rect", { x: 3, y: 4, width: 18, height: 18, rx: 2 }], P("M16 2v4M8 2v4M3 10h18M8 14h.01M12 14h.01M16 14h.01M8 18h.01M12 18h.01")],
  flag: [P("M4 22V3"), P("M4 4h13l-2.5 4L17 12H4")],
  sparkles: [P("M12 3l1.8 4.9L19 9.7l-5.2 1.8L12 16.5l-1.8-5L5 9.7l5.2-1.8L12 3Z"), P("M19 15v4M21 17h-4M5 3v3M6.5 4.5h-3")],
  translate: [P("M4 5h9M8.5 3v2M11 5c-.8 4-3.2 6.8-7 8.5M6 8.5c1.2 2.2 3 3.7 5.5 4.5"), P("m12.5 21 4-9.5 4 9.5M14 18h5")],
  // issue types
  bolt: [P("M13 2 4 14h7l-1 8 9-12h-7l1-8Z")],
  bookmark: [P("M6 3h12v18l-6-4-6 4V3Z")],
  bug: [["circle", { cx: 12, cy: 12, r: 6 }]],
  subtask: [P("M7 4v9a3 3 0 0 0 3 3h7"), P("m14 13 3 3-3 3")],
};

function icon(name, cls) {
  const svg = document.createElementNS(SVGNS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "i" + (cls ? " " + cls : ""));
  svg.setAttribute("aria-hidden", "true");
  for (const [tag, attrs] of ICONS[name] || []) {
    const n = document.createElementNS(SVGNS, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    svg.append(n);
  }
  return svg;
}

function el(tag, attrs, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "text") e.textContent = v;
    else if (k === "value") e.value = v;
    else if (k.startsWith("on") && typeof v === "function") e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    e.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return e;
}

const store = {
  get(k, d) {
    try {
      const v = localStorage.getItem(k);
      return v === null ? d : v;
    } catch {
      return d;
    }
  },
  set(k, v) {
    try {
      localStorage.setItem(k, v);
    } catch {
      /* private mode etc. — preferences just won't stick */
    }
  },
};

// ---------------------------------------------------------------- markdown + screenshots
function md(text, cls) {
  const d = MD.render(text, { onImage: (n) => openLightboxAt(n.src) });
  if (cls) d.classList.add(...cls.split(" "));
  return d;
}

let lightbox = null;
let lightboxKey = null;
function openLightboxAt(src) {
  const scope = state.task ? $("#drawer") : document;
  const imgs = [...new Map($$(".md-img img, .gallery img", scope).map((i) => [i.getAttribute("src"), i.getAttribute("alt") || ""])).entries()];
  let idx = Math.max(0, imgs.findIndex(([s]) => s === src));
  if (!imgs.length) imgs.push([src, ""]);
  const img = el("img", { class: "lb-img", alt: "" });
  const cap = el("a", { class: "lb-cap", target: "_blank", rel: "noopener noreferrer" });
  const show = (i) => {
    idx = (i + imgs.length) % imgs.length;
    img.src = imgs[idx][0];
    img.alt = imgs[idx][1];
    cap.href = imgs[idx][0];
    cap.textContent = `${imgs[idx][1]}  (${idx + 1}/${imgs.length}) — open original`;
  };
  const close = () => {
    window.removeEventListener("keydown", onKey, true);
    node.remove();
    if (lightbox === node) lightbox = null;
    if (lightboxKey === onKey) lightboxKey = null;
  };
  const onKey = (e) => {
    if (!["Escape", "ArrowLeft", "ArrowRight"].includes(e.key)) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    if (e.key === "Escape") close();
    else show(idx + (e.key === "ArrowLeft" ? -1 : 1));
  };
  const nav = (d, label, ic) => el("button", { class: "icon-btn lb-nav", type: "button", "aria-label": label, onclick: (e) => (e.stopPropagation(), show(idx + d)) }, icon(ic));
  const node = el(
    "div",
    { class: "lightbox", role: "dialog", "aria-modal": "true", "aria-label": "Screenshot", onclick: (e) => e.target === node && close() },
    el("button", { class: "icon-btn lb-close", type: "button", "aria-label": "Close (Esc)", onclick: close }, icon("x")),
    imgs.length > 1 ? nav(-1, "Previous", "chevl") : null,
    el("figure", {}, img, el("figcaption", {}, cap)),
    imgs.length > 1 ? nav(1, "Next", "arrow") : null
  );
  // re-entry: the previous lightbox's key handler must go too, or it keeps
  // swallowing the arrow keys of the new one (it is registered first).
  if (lightboxKey) {
    window.removeEventListener("keydown", lightboxKey, true);
    lightboxKey = null;
  }
  if (lightbox) {
    lightbox.remove();
    lightbox = null;
  }
  lightbox = node;
  lightboxKey = onKey;
  window.addEventListener("keydown", onKey, true);
  document.body.append(node);
  show(idx);
  $(".lb-close", node).focus();
}

const galleryCache = new Map(); // task id -> {at, items}
function gallerySection(id) {
  const grid = el("div", { class: "gallery" });
  const sec = el("div", { class: "section", hidden: true }, el("div", { class: "section-head" }, el("h3", { text: "Screenshots" }), el("span", { class: "save-hint", text: `${MD.s3Bucket()}/${id}/` })), grid);
  const fill = (items) => {
    const imgs = items.filter((i) => MD.isImageKey(i.key));
    if (!imgs.length) return;
    grid.replaceChildren(
      ...imgs.map((i) => {
        const src = MD.proxyUrl(i.key);
        const name = i.key.slice(i.key.indexOf("/") + 1);
        return el(
          "a",
          { class: "gallery-item", href: src, target: "_blank", rel: "noopener noreferrer", title: name, onclick: (e) => !(e.metaKey || e.ctrlKey || e.shiftKey) && (e.preventDefault(), openLightboxAt(src)) },
          el("img", { src, alt: name, loading: "lazy" }),
          el("span", { text: name })
        );
      })
    );
    sec.hidden = false;
  };
  const hit = galleryCache.get(id);
  if (hit && Date.now() - hit.at < 60000) fill(hit.items);
  else
    api("/api/s3-list?card=" + id)
      .then((r) => {
        galleryCache.set(id, { at: Date.now(), items: r.items || [] });
        fill(r.items || []);
      })
      .catch(() => {});
  return sec;
}

// A non-2xx response as an Error. A 401 also raises the sign-in screen (auth.js) and is flagged so
// callers' fail() toasts stay quiet.
async function httpError(r) {
  const j = await r.json().catch(() => ({}));
  const err = new Error(j.error || "HTTP " + r.status);
  if (r.status === 401) {
    err.authRequired = true;
    onAuthRequired();
  }
  return err;
}

async function api(path, opts) {
  const write = !!(opts && opts.method && opts.method !== "GET");
  return trackRequest(
    (async () => {
      const r = await fetch(path, opts);
      if (!r.ok) throw await httpError(r);
      return r.json();
    })(),
    write
  );
}

// GET with ETag revalidation: an unchanged board answers 304 with no body and we
// reuse the payload we already hold. The payload is treated as read-only.
const tagged = new Map(); // url -> { etag, body }
async function apiTagged(path) {
  const hit = tagged.get(path);
  const r = await fetch(path, hit ? { headers: { "If-None-Match": hit.etag } } : undefined);
  if (r.status === 304 && hit) return hit.body;
  if (!r.ok) throw await httpError(r);
  const body = await r.json();
  const etag = r.headers.get("ETag");
  tagged.delete(path);
  if (etag) {
    tagged.set(path, { etag, body });
    if (tagged.size > 24) tagged.delete(tagged.keys().next().value); // a few boards x filters x search terms
  }
  return body;
}
const post = (path, body) =>
  api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

// ---------------------------------------------------------------- time + formatting
const now = () => Date.now() / 1000;
function ago(t) {
  if (!t) return "—";
  const s = Math.round(now() - t);
  if (s < 10) return "just now";
  if (s < 60) return s + "s ago";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h ago";
  return Math.floor(s / 86400) + "d ago";
}
function dur(s) {
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s / 60) + "m " + String(s % 60).padStart(2, "0") + "s";
  if (s < 86400) return Math.floor(s / 3600) + "h " + String(Math.floor((s % 3600) / 60)).padStart(2, "0") + "m";
  return Math.floor(s / 86400) + "d " + Math.floor((s % 86400) / 3600) + "h";
}
const absTime = (t) => (t ? new Date(t * 1000).toLocaleString() : "");

const STATUS_LABEL = {
  backlog: "Backlog",
  todo: "To do",
  claimed: "Claimed",
  in_progress: "In progress",
  waiting_ci: "Waiting (CI)",
  review: "Review",
  human: "Human",
  blocked: "Blocked",
  paused: "Paused",
  done: "Done",
  cancelled: "Cancelled",
};
const label = (s) => STATUS_LABEL[s] || s;
const PRIO_LABEL = { 1: "Urgent", 2: "Normal", 3: "Low" };
const CLOSED = new Set(["done", "cancelled"]);
// Planned work parked for later: open, but off the board and never handed out by claim. It has its own tab.
const BACKLOG = "backlog";
// Waits for a person: an agent asked something, or the task was made for a person.
const HUMAN = "human";
const LEASED = new Set(["claimed", "in_progress", "waiting_ci"]);

function hue(name) {
  let h = 0;
  for (const ch of name) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return h;
}
function initials(name) {
  if (/^[A-Za-z]{1,2}\d+$/.test(name)) return name.slice(0, 3).toUpperCase();
  const parts = name.replace(/[_-]+/g, " ").trim().split(/\s+|(?=[A-Z][a-z])/);
  return (parts.length > 1 ? parts[0][0] + parts[1][0] : name.slice(0, 2)).toUpperCase();
}
function avatar(name, level, lg) {
  const a = el("span", { class: "avatar" + (lg ? " lg" : ""), title: name, "aria-hidden": "true" }, initials(name));
  a.style.setProperty("--h", hue(name));
  if (level) a.append(el("span", { class: "presence", "data-s": level }));
  return a;
}
function prio(p) {
  return el("span", { class: "prio", "data-p": p, title: "Priority: " + (PRIO_LABEL[p] || p) }, el("i"), el("i"), el("i"));
}
function statusPill(s) {
  return el("span", { class: "status-pill", "data-status": s, text: label(s) });
}
function laneTag(l) {
  return el("span", { class: "tag lane-" + l, text: l });
}

// Issue types: the rules live in hierarchy.js (loaded before this file).
const { TYPES, TYPE_META, typeOf, childTypes, allowedTypes, epicOf, epicLanes } = HIER;
function typeIcon(type) {
  const m = TYPE_META[type] || TYPE_META.task;
  return el("span", { class: "type-icon", "data-type": type, title: m.label, role: "img", "aria-label": m.label }, icon(m.icon, "sm"));
}
function progressBar(p) {
  const pct = p.total ? Math.round((100 * p.done) / p.total) : 0;
  const fill = el("div", { class: "child-progress-fill" });
  fill.style.width = pct + "%";
  return el(
    "div",
    { class: "child-progress", title: `${p.done} of ${p.total} done` },
    el("div", { class: "child-progress-bar" }, fill),
    el("span", { class: "child-progress-text", text: `${p.done}/${p.total}` })
  );
}

// ---------------------------------------------------------------- toasts + modal
function toast(msg, kind) {
  const t = el("div", { class: "toast" + (kind === "err" ? " err" : ""), role: kind === "err" ? "alert" : "status" });
  t.append(icon(kind === "err" ? "alert" : "check"), el("span", { text: msg }));
  $("#toasts").append(t);
  setTimeout(() => {
    t.classList.add("out");
    setTimeout(() => t.remove(), 220);
  }, kind === "err" ? 6000 : 2800);
}
const fail = (e) => {
  if (!e.authRequired) toast(e.message || String(e), "err");
};

const FOCUSABLE_SELECTOR = 'a[href], button, input, select, textarea, [tabindex]:not([tabindex="-1"])';
function focusableIn(root) {
  return [...root.querySelectorAll(FOCUSABLE_SELECTOR)].filter(
    (n) => !n.disabled && !n.hidden && n.getClientRects().length > 0
  );
}
function trapFocus(e, root) {
  if (e.key !== "Tab") return;
  const items = focusableIn(root);
  if (!items.length) return e.preventDefault();
  const first = items[0];
  const last = items[items.length - 1];
  const active = document.activeElement;
  if (!root.contains(active)) {
    e.preventDefault();
    (e.shiftKey ? last : first).focus();
  } else if (e.shiftKey && active === first) {
    e.preventDefault();
    last.focus();
  } else if (!e.shiftKey && active === last) {
    e.preventDefault();
    first.focus();
  }
}

let modalOnClose = null;
let modalReturnFocus = null;
let modalInert = [];
function openModal(node, onClose) {
  const m = $("#modal");
  modalReturnFocus = document.activeElement;
  if (m.hidden) {
    modalInert = [...document.body.children]
      .filter((n) => n !== m && n.id !== "toasts" && n.tagName !== "SCRIPT")
      .map((n) => [n, n.inert]);
    for (const [n] of modalInert) n.inert = true;
  }
  m.replaceChildren(node);
  m.hidden = false;
  modalOnClose = onClose || null;
  const first = node.querySelector("[autofocus]") || node.querySelector("input, textarea, select, button");
  if (first) first.focus();
}
function closeModal(result) {
  const m = $("#modal");
  if (m.hidden) return;
  m.hidden = true;
  m.replaceChildren();
  for (const [n, wasInert] of modalInert) n.inert = wasInert;
  modalInert = [];
  const cb = modalOnClose;
  modalOnClose = null;
  if (cb) cb(result);
  if (modalReturnFocus && document.contains(modalReturnFocus)) modalReturnFocus.focus();
}
$("#modal").addEventListener("mousedown", (e) => {
  if (e.target === e.currentTarget) closeModal(false);
});
$("#modal").addEventListener("keydown", (e) => trapFocus(e, $("#modal")));

const BLOCKER_KINDS = ["decision", "credential", "external", "upstream", "infra"];
// Blocking needs a reason (core refuses the transition without one): ask for it before the write.
function blockerKindDialog() {
  return new Promise((resolve) => {
    const sel = el("select", { name: "blocker_kind" });
    for (const kind of BLOCKER_KINDS) sel.append(el("option", { value: kind, text: kind }));
    const ok = el("button", { class: "btn btn-primary", type: "button", text: "Block" });
    const cancel = el("button", { class: "btn btn-ghost", type: "button", text: "Cancel" });
    const node = el(
      "div",
      { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": "Block task" },
      el("div", { class: "modal-head" }, el("h2", { text: "Block task" })),
      el(
        "div",
        { class: "modal-body" },
        el("p", { class: "muted", text: "Why is it blocked? The owner inbox filters on this." }),
        sel
      ),
      el("div", { class: "modal-foot" }, el("span"), el("div", { class: "row-actions" }, cancel, ok))
    );
    ok.addEventListener("click", () => closeModal(sel.value));
    cancel.addEventListener("click", () => closeModal(null));
    openModal(node, (r) => resolve(r || null));
    sel.focus();
  });
}

/* Answer a task that waits for a person. The answer goes into its history and the task back to To do, where the
   next agent (or the one that asked) reads it. Resolves to the text, or null when cancelled. */
function answerDialog(t, question) {
  return new Promise((resolve) => {
    const text = el("textarea", { class: "input", rows: 5, "aria-label": "Your answer", placeholder: "What you decided or did" });
    const ok = el("button", { class: "btn btn-primary", type: "button", text: "Send back to agents" });
    const cancel = el("button", { class: "btn btn-ghost", type: "button", text: "Cancel" });
    const send = () => (text.value.trim() ? closeModal(text.value.trim()) : text.focus());
    ok.addEventListener("click", send);
    text.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) send();
    });
    cancel.addEventListener("click", () => closeModal(null));
    const title = `Answer #${t.id}`;
    openModal(
      el(
        "div",
        { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": title },
        el("div", { class: "modal-head" }, el("h2", { text: title })),
        el("div", { class: "modal-body" }, el("p", { class: "human-q", text: question || t.title }), text),
        el("div", { class: "modal-foot" }, el("span"), el("div", { class: "row-actions" }, cancel, ok))
      ),
      (r) => resolve(r || null)
    );
    text.focus();
  });
}

function confirmDialog(title, body, okLabel, danger) {
  return new Promise((resolve) => {
    const ok = el("button", { class: "btn " + (danger ? "btn-danger" : "btn-primary"), type: "button", text: okLabel });
    const cancel = el("button", { class: "btn btn-ghost", type: "button", text: "Cancel" });
    const node = el(
      "div",
      { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": title },
      el("div", { class: "modal-head" }, el("h2", { text: title })),
      el("div", { class: "modal-body" }, el("p", { class: "muted", text: body })),
      el("div", { class: "modal-foot" }, el("span"), el("div", { class: "row-actions" }, cancel, ok))
    );
    ok.addEventListener("click", () => closeModal(true));
    cancel.addEventListener("click", () => closeModal(false));
    openModal(node, (r) => resolve(!!r));
    ok.focus();
  });
}

// ---------------------------------------------------------------- live motion
// Small cues when a live refresh changes what is on screen: a card arrives, moves or is touched, a count
// changes. All of it is off for prefers-reduced-motion and while the tab is hidden.
const REDUCED_MOTION = window.matchMedia("(prefers-reduced-motion: reduce)");
const motionOK = () => !REDUCED_MOTION.matches && !document.hidden;
const EASE_OUT = "cubic-bezier(.2, .8, .2, 1)";
// play a CSS animation class once on `node` (restarts it when the class is still there)
function flash(node, cls, ms = 1300) {
  if (!node || !motionOK()) return;
  node.classList.remove(cls);
  void node.offsetWidth;
  node.classList.add(cls);
  setTimeout(() => node.classList.remove(cls), ms);
}

// ---------------------------------------------------------------- skeletons (#4060)
// Placeholder markup shown while a view's first payload is in flight. Each view
// keeps its own shape (columns / agent cards / stat tiles / rows) so the paint
// doesn't jump when the real content replaces it.
function skEl(tag, cls, lineHeights) {
  const e = el(tag, { class: cls, "aria-hidden": "true" });
  for (const h of lineHeights || []) e.append(el("div", { class: "sk-line" + (h < 1 ? " short" : h > 1 ? " wide" : "") }));
  return e;
}
// busy marker on the view element while its first payload is in flight
function setBusy(view, busy) {
  if (busy) view.setAttribute("aria-busy", "true");
  else view.removeAttribute("aria-busy");
}

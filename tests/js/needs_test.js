// The inbox's blocked section (static/app-needs.js): grouping by blocker reason and the bulk "set reason" bar.
// Run by tests/test_web_inbox.py, which passes core's blocker kinds as JSON.
"use strict";
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const KINDS = JSON.parse(process.argv[2]);
const src = fs.readFileSync(path.join(__dirname, "../../src/agent_kanban/server/static/app-needs.js"), "utf8");

// Just enough DOM for the helpers the section builds with.
function el(tag, attrs, ...children) {
  const node = { tag, attrs: {}, children: children.flat().filter((c) => c !== null && c !== undefined), listeners: {}, textContent: "", value: "" };
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "text") node.textContent = v;
    else if (k === "value") node.value = v;
    else node.attrs[k] = v;
  }
  node.addEventListener = (type, fn) => (node.listeners[type] = fn);
  node.prepend = (c) => node.children.unshift(c);
  return node;
}
const all = (node, pred, out = []) => {
  if (typeof node !== "object") return out; // a text child
  if (pred(node)) out.push(node);
  for (const c of node.children) all(c, pred, out);
  return out;
};

function load(answer) {
  const calls = { posts: [], toasts: [] };
  const api = new Function(
    "el", "icon", "post", "toast", "fail", "scheduleRefresh", "BLOCKER_KINDS",
    src + "\nreturn { blockedGroups, blockedBody, BLOCKED_REASONS };"
  )(
    el,
    () => null,
    async (url, body) => {
      calls.posts.push([url, body]);
      return answer;
    },
    (msg, kind) => calls.toasts.push([msg, kind]),
    (e) => {
      throw e;
    },
    () => {},
    KINDS
  );
  return { ...api, calls };
}

function section(api, rows) {
  const root = el("section", {}, api.blockedBody(rows, (t) => el("div", { "data-id": t.id })));
  const boxes = all(root, (n) => n.attrs.type === "checkbox");
  const box = (label) => boxes.find((n) => n.attrs["aria-label"] === label);
  const select = all(root, (n) => n.tag === "select")[0];
  const button = all(root, (n) => n.tag === "button")[0];
  const tick = (node, on = true) => {
    node.checked = on;
    node.listeners.change();
  };
  const choose = (kind) => {
    select.value = kind;
    select.listeners.change();
  };
  return { root, box, select, button, tick, choose };
}

const ROWS = [
  { id: 1, blocker_kind: "upstream" },
  { id: 2, blocker_kind: "" },
  { id: 3, blocker_kind: "decision" },
  { id: 4 },
];

const tests = {
  // every kind the server knows has a group, plus the one for cards without a reason
  reasonsMatchTheServer() {
    const { BLOCKED_REASONS } = load();
    assert.deepEqual(BLOCKED_REASONS.map(([k]) => k).sort(), ["", ...KINDS].sort());
  },
  groupsByReasonWithNoReasonApart() {
    const groups = load().blockedGroups(ROWS);
    assert.deepEqual(groups.map((g) => [g.kind, g.rows.map((t) => t.id)]), [["decision", [3]], ["", [2, 4]], ["upstream", [1]]]);
  },
  async bulkSetSendsTheTickedCardsAndKeepsRefusedOnesTicked() {
    const api = load({ updated: [2], failed: [{ id: 4, error: "task 4 not found" }] });
    const s = section(api, ROWS);
    assert.equal(s.button.disabled, true);
    s.tick(s.box("Select all: No reason recorded"));
    assert.equal(s.box("Select #2").checked, true);
    assert.equal(s.button.disabled, true); // no reason chosen yet
    s.choose("external");
    assert.equal(s.button.disabled, false);
    s.button.listeners.click({ stopPropagation() {} });
    await new Promise((r) => setImmediate(r));
    assert.deepEqual(api.calls.posts, [["/api/blocker-kind", { ids: [2, 4], blocker_kind: "external" }]]);
    assert.equal(api.calls.toasts.at(-1)[1], "err");
    const repainted = section(api, ROWS);
    assert.equal(repainted.box("Select #2").checked, false);
    assert.equal(repainted.box("Select #4").checked, true);
    assert.equal(repainted.select.value, "external");
  },
  liveRepaintKeepsTicksAndForgetsCardsThatLeft() {
    const api = load();
    const s = section(api, ROWS);
    s.tick(s.box("Select #2"));
    s.tick(s.box("Select #3"));
    const group = s.box("Select all: No reason recorded");
    assert.equal(group.indeterminate, true);
    const without3 = section(api, ROWS.filter((t) => t.id !== 3));
    assert.equal(without3.box("Select #2").checked, true);
    assert.equal(section(api, ROWS).box("Select #3").checked, false);
  },
};

(async () => {
  for (const [name, fn] of Object.entries(tests)) {
    try {
      await fn();
    } catch (e) {
      console.error(`${name}: ${e.stack}`);
      process.exitCode = 1;
    }
  }
})();

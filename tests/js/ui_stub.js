// A minimal page for node tests of the web UI: loads real static/*.js files, in order, into one global scope under a
// small DOM stub. `api` stands in for the server: async (method, path, body) -> answer, or throws {status, error}.
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const STATIC = path.join(__dirname, "../../src/agent_kanban/server/static");

class Node {
  constructor(tag, page) {
    Object.assign(this, { tag, page, nodeType: 1, attrs: {}, kids: [], listeners: {}, style: { setProperty() {} }, dataset: {}, hidden: false, disabled: false });
    Object.assign(this, { value: "", className: "", selectionStart: 0, selectionEnd: 0, parent: null });
    const names = () => new Set(this.className.split(" ").filter(Boolean));
    const set = (s) => (this.className = [...s].join(" "));
    this.classList = {
      add: (...c) => set(new Set([...names(), ...c])),
      remove: (...c) => set(new Set([...names()].filter((x) => !c.includes(x)))),
      contains: (c) => names().has(c),
      toggle: (c, on = !names().has(c)) => (on ? this.classList.add(c) : this.classList.remove(c)),
    };
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === "hidden" || k === "disabled") this[k] = true;
  }
  getAttribute(k) {
    return k in this.attrs ? this.attrs[k] : null;
  }
  removeAttribute(k) {
    delete this.attrs[k];
  }
  append(...nodes) {
    for (const n of nodes) {
      const node = typeof n === "string" ? text(n) : n;
      node.parent = this;
      this.kids.push(node);
    }
  }
  prepend(...nodes) {
    this.replaceChildren(...nodes, ...this.kids);
  }
  replaceChildren(...nodes) {
    this.kids = [];
    this.append(...nodes);
  }
  get firstChild() {
    return this.kids[0] || null;
  }
  get textContent() {
    return this.kids.map((n) => n.textContent).join("");
  }
  set textContent(v) {
    this.replaceChildren(String(v));
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  removeEventListener() {}
  dispatchEvent(ev) {
    for (const fn of this.listeners[ev.type] || []) fn(ev);
    return true;
  }
  click() {
    return Promise.all((this.listeners.click || []).map((fn) => fn({ stopPropagation() {} })));
  }
  focus() {
    this.page.document.activeElement = this;
  }
  setSelectionRange(a, b) {
    this.selectionStart = a;
    this.selectionEnd = b;
  }
  contains(n) {
    return n === this || this.kids.some((c) => c.contains && c.contains(n));
  }
  walk() {
    return this.kids.flatMap((n) => (n.nodeType === 1 ? [n, ...n.walk()] : []));
  }
  querySelector() {
    return null;
  }
  querySelectorAll() {
    return [];
  }
}
const text = (v) => ({ nodeType: 3, textContent: v });

function loadPage(files, api, globals = {}) {
  const page = { toasts: [], calls: [] };
  const byId = new Map();
  const document = {
    activeElement: null,
    documentElement: new Node("html", page),
    hidden: false,
    createElement: (tag) => new Node(tag, page),
    createElementNS: (ns, tag) => new Node(tag, page),
    createTextNode: text,
    querySelector: (s) => byId.get(s) || byId.set(s, new Node(s, page)).get(s),
    querySelectorAll: () => [],
    getElementById: () => null,
    addEventListener() {},
    contains: () => true,
    body: { children: [] }, // openModal() makes the rest of the page inert
  };
  page.document = document;
  const fetch = async (url, opts = {}) => {
    const method = opts.method || "GET";
    const body = opts.body ? JSON.parse(opts.body) : undefined;
    page.calls.push({ method, path: url, body });
    const answer = (status, out) => ({ ok: status < 400, status, headers: new Map(), json: async () => JSON.parse(JSON.stringify(out)) });
    try {
      return answer(200, await api(method, url, body));
    } catch (e) {
      if (!e.status) throw e;
      return answer(e.status, { error: e.error });
    }
  };
  const window = { matchMedia: () => ({ matches: true }), addEventListener() {}, removeEventListener() {} };
  const quiet = { fetch, window, document, Event, URLSearchParams, location: { search: "" }, localStorage: {}, CSS: { escape: (s) => s }, requestAnimationFrame() {} };
  const MD = { render: (md) => Object.assign(new Node("div", page), { textContent: md }) };
  const ctx = vm.createContext({ ...quiet, MD, HIER: require(path.join(STATIC, "hierarchy.js")), setTimeout: () => 0, clearTimeout() {}, setInterval() {}, console, trackRequest: (p) => p, meta: null, ...globals });
  for (const f of files) vm.runInContext(fs.readFileSync(path.join(STATIC, f), "utf8"), ctx, { filename: f });
  page.run = (code) => vm.runInContext(code, ctx); // reaches the scripts' top-level const/let too
  page.toasts = () => document.querySelector("#toasts").kids.map((t) => t.textContent);
  page.find = (root, label) => root.walk().find((n) => n.attrs["aria-label"] === label || (n.tag === "button" && n.textContent === label));
  page.settle = () => new Promise((r) => setImmediate(r));
  return page;
}

async function runTests(tests) {
  for (const [name, fn] of Object.entries(tests)) {
    try {
      await fn();
    } catch (e) {
      console.error(`FAILED ${name}`);
      console.error(e);
      process.exitCode = 1;
    }
  }
  if (!process.exitCode) console.log(`${Object.keys(tests).length} passed`);
}

module.exports = { loadPage, runTests };

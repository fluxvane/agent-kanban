// The shared markdown editor (static/mdfield.js) under a minimal DOM stub: formatting helpers, the
// Write/Preview tabs, the toolbar, staged images (create modal) and live uploads (drawer).
// Run by tests/test_web_mdfield.py.
"use strict";
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SRC = fs.readFileSync(path.join(__dirname, "../../src/agent_kanban/server/static/mdfield.js"), "utf8");

const doc = { activeElement: null, createElement: null, createTextNode: (v) => ({ tag: "#text", v }) };
function makeEl(tag) {
  const e = {
    tag,
    attrs: {},
    kids: [],
    className: "",
    hidden: false,
    value: "",
    style: {},
    selectionStart: 0,
    selectionEnd: 0,
    listeners: {},
    classes: new Set(),
    setAttribute(k, v) {
      this.attrs[k] = v;
    },
    append(...k) {
      this.kids.push(...k);
    },
    replaceChildren(...k) {
      this.kids = [...k];
    },
    addEventListener(type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    },
    dispatchEvent(ev) {
      for (const fn of this.listeners[ev.type] || []) fn(ev);
      return true;
    },
    focus() {
      doc.activeElement = this;
    },
    click() {
      for (const fn of this.listeners.click || []) fn({});
    },
    contains(node) {
      return node === this || this.kids.includes(node);
    },
    setRangeText(text, start, end, mode) {
      this.value = this.value.slice(0, start) + text + this.value.slice(end);
      if (mode === "end") this.selectionStart = this.selectionEnd = start + text.length;
    },
  };
  e.classList = { toggle: (c, on) => (on ? e.classes.add(c) : e.classes.delete(c)) };
  return e;
}
doc.createElement = makeEl;

// the helper mdfield.js gets from app-base.js (same contract: attributes, then children)
function el(tag, attrs, ...children) {
  const e = doc.createElement(tag);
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
    e.append(c.tag ? c : doc.createTextNode(String(c)));
  }
  return e;
}

const calls = { toast: [], fail: [], md: [] };
const ctx = vm.createContext({
  document: doc,
  el,
  icon: () => makeEl("svg"),
  md: (text, cls) => {
    calls.md.push([text, cls]);
    return makeEl("div");
  },
  toast: (msg) => calls.toast.push(msg),
  fail: (e) => calls.fail.push(e),
  meta: { s3: { enabled: true, upload_max_bytes: 1000 } },
  Event,
  requestAnimationFrame: () => {},
  setTimeout,
});
vm.runInContext(SRC, ctx);
const { mdField, mdSurround, mdPrefixLines, mdLink } = ctx;

const settle = () => new Promise((r) => setTimeout(r, 0));
const img = (name) => ({ type: "image/png", name });
const paste = (ta, files) =>
  ta.dispatchEvent({ type: "paste", clipboardData: { files }, preventDefault: () => {} });
const select = (ta, text) => {
  const at = ta.value.indexOf(text);
  ta.selectionStart = at;
  ta.selectionEnd = at + text.length;
};
const button = (field, label) => field.root.kids[0].kids.find((b) => b.attrs["aria-label"] === label);

const tests = {
  surroundWrapsAndUnwraps() {
    const ta = makeEl("textarea");
    ta.value = "hello world";
    select(ta, "world");
    mdSurround(ta, "**", "**", "bold");
    assert.equal(ta.value, "hello **world**");
    assert.equal(ta.value.slice(ta.selectionStart, ta.selectionEnd), "world");
    mdSurround(ta, "**", "**", "bold"); // a second run on the wrapped text takes the markers off
    assert.equal(ta.value, "hello world");
    assert.equal(ta.value.slice(ta.selectionStart, ta.selectionEnd), "world");
    ta.selectionStart = ta.selectionEnd = 0;
    mdSurround(ta, "`", "`", "code");
    assert.equal(ta.value, "`code`hello world");
    assert.equal(ta.value.slice(ta.selectionStart, ta.selectionEnd), "code");
  },
  prefixTogglesEveryLine() {
    const ta = makeEl("textarea");
    ta.value = "a\n\nb";
    ta.selectionStart = 0;
    ta.selectionEnd = ta.value.length;
    mdPrefixLines(ta, "- ");
    assert.equal(ta.value, "- a\n\n- b"); // blank lines stay blank
    ta.selectionStart = 0;
    ta.selectionEnd = ta.value.length;
    mdPrefixLines(ta, "- ");
    assert.equal(ta.value, "a\n\nb");
  },
  linkUsesAUrlSelectionAsTheTarget() {
    const ta = makeEl("textarea");
    ta.value = "https://e.test/x";
    select(ta, "https://e.test/x");
    mdLink(ta);
    assert.equal(ta.value, "[text](https://e.test/x)");
    assert.equal(ta.value.slice(ta.selectionStart, ta.selectionEnd), "text");
    ta.value = "label";
    select(ta, "label");
    mdLink(ta);
    assert.equal(ta.value, "[label]()");
    assert.equal(ta.selectionStart, 8); // the caret sits between the parentheses
  },
  toolbarAndTabs() {
    const f = mdField({ value: "# hi", rows: 3 });
    const [bar, ta, view] = f.root.kids;
    assert.equal(bar.tag, "div");
    assert.equal(ta.value, "# hi");
    select(ta, "hi");
    button(f, "Bold").click();
    assert.equal(ta.value, "# **hi**");
    f.setValue("plain line");
    ta.selectionStart = 0;
    ta.selectionEnd = ta.value.length;
    button(f, "Heading").click();
    assert.equal(ta.value, "# plain line");
    button(f, "Heading").click(); // a second run takes the prefix off again
    assert.equal(ta.value, "plain line");
    const preview = bar.kids.find((b) => b.textContent === "Preview");
    const write = bar.kids.find((b) => b.textContent === "Write");
    preview.click();
    assert.equal(ta.hidden, true);
    assert.equal(view.hidden, false);
    assert.deepEqual(calls.md.at(-1), ["plain line", "mdf-view"]);
    ta.scrollHeight = 123; // what the browser reports once the textarea is visible again
    write.click();
    assert.equal(ta.hidden, false);
    assert.equal(view.hidden, true);
    assert.equal(ta.style.height, "125px"); // returning to Write re-fits (a hidden textarea measures 2px)
  },
  noImageButtonWhenImagesAreOff() {
    const f = mdField({});
    assert.equal(button(f, "Image"), undefined);
    paste(f.textarea, [img("a.png")]);
    assert.equal(f.value(), "");
  },
  stagedImagesUploadOnFlush() {
    return (async () => {
      const f = mdField({ staged: true, value: "before" });
      f.textarea.selectionStart = f.textarea.selectionEnd = f.value().length;
      paste(f.textarea, [img("a[1].png"), { type: "text/plain", name: "notes.txt" }]);
      assert.equal(f.value(), "before\n![uploading a1.png…](staged-1)\n");
      assert.equal(f.stagedCount(), 1);
      assert.equal(f.clean(), "before"); // what /api/add stores
      const seen = [];
      const out = await f.flushStaged(async (file) => {
        seen.push(file.name);
        return "![image](7/x.png)";
      });
      assert.deepEqual(seen, ["a[1].png"]); // the mark shows a cleaned-up name, the file keeps its own
      assert.equal(out.text, "before\n![image](7/x.png)\n");
      assert.equal(out.failed, 0);
      assert.equal(f.stagedCount(), 0);
      assert.equal(f.value(), out.text);
    })();
  },
  stagedImageThatFailsOrWasDeleted() {
    return (async () => {
      const f = mdField({ staged: true });
      paste(f.textarea, [img("a.png"), img("b.png")]);
      f.textarea.value = f.value().replace(/!\[uploading b\.png…\]\(staged-2\)\n/, ""); // the user deleted one
      const out = await f.flushStaged(async (file) => {
        if (file.name === "a.png") throw new Error("upload failed");
        return "![image](7/b.png)";
      });
      assert.equal(out.text, "\n"); // the failed mark is dropped, the deleted one never ran
      assert.equal(out.failed, 1);
      assert.equal(f.stagedCount(), 0);
    })();
  },
  liveUploadReplacesItsPlaceholder() {
    return (async () => {
      let done = 0;
      const f = mdField({ uploader: async () => "![image](1/y.png)", onUploadsDone: () => done++ });
      paste(f.textarea, [img("a.png")]);
      assert.equal(f.value(), "![uploading a.png…]()\n");
      assert.equal(f.busy(), true);
      await settle();
      assert.equal(f.value(), "![image](1/y.png)\n");
      assert.equal(f.busy(), false);
      assert.equal(done, 1);
      assert.equal(calls.toast.at(-1), "Image added");
    })();
  },
  liveUploadFailureRemovesThePlaceholder() {
    return (async () => {
      const boom = new Error("s3 unreachable");
      const f = mdField({ uploader: async () => { throw boom; } });
      paste(f.textarea, [img("a.png")]);
      await settle();
      assert.equal(f.value(), "");
      assert.deepEqual(calls.fail, [boom]);
    })();
  },
  keyboardShortcuts() {
    const f = mdField({ value: "word" });
    select(f.textarea, "word");
    f.textarea.dispatchEvent({ type: "keydown", key: "b", metaKey: true, preventDefault: () => {} });
    assert.equal(f.value(), "**word**");
    f.textarea.dispatchEvent({ type: "keydown", key: "k", ctrlKey: true, preventDefault: () => {} });
    assert.equal(f.value(), "**[word]()**");
  },
};

let failed = 0;
(async () => {
  for (const [name, fn] of Object.entries(tests)) {
    try {
      await fn();
      console.log("ok", name);
    } catch (e) {
      failed++;
      console.log("FAIL", name, e.message);
    }
  }
  process.exit(failed ? 1 : 0);
})();

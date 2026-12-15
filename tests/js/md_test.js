// markdown parser, sanitizer and bucket URL rewriting. Run by tests/test_web_markdown.py.
"use strict";
const assert = require("assert").strict;
const MD = require("../../src/agent_kanban/server/static/md.js");

const ALLOWED = new Set(["p", "h", "ul", "ol", "li", "pre", "blockquote", "hr", "text", "code", "strong", "em", "a", "img", "br", "table", "tr", "th", "td"]);
function walk(nodes, fn) {
  for (const n of nodes) {
    fn(n);
    if (n.c) walk(n.c, fn);
  }
}
function all(src) {
  const out = [];
  walk(MD.parse(src), (n) => out.push(n));
  return out;
}
const of = (src, t) => all(src).filter((n) => n.t === t);
const EXPIRED = "https://s3.example.test/agent-kanban/230/after-a.png?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires=604800&X-Amz-Signature=dd80";
MD.configure({ endpoint: "https://s3.example.test", bucket: "agent-kanban" }); // what /api/meta supplies

const tests = {
  keyParsing() {
    assert.equal(MD.s3Key(EXPIRED), "230/after-a.png");
    assert.equal(MD.s3Key("https://s3.example.test/agent-kanban/85/qa%20x.png"), "85/qa x.png");
    assert.equal(MD.s3Key("s3://agent-kanban/230/a.png"), "230/a.png");
    assert.equal(MD.s3Key("agent-kanban/230/a.png"), "230/a.png");
    assert.equal(MD.s3Key("230/a.png"), "230/a.png");
    for (const bad of ["https://evil.test/agent-kanban/1/a.png", "https://s3.example.test/other/1/a.png", "agent-kanban/../x", "abc/a.png", "/etc/passwd"])
      assert.equal(MD.s3Key(bad), null, bad);
  },
  urlRewriting() {
    const imgs = of(`old: ${EXPIRED}\n![shot](agent-kanban/230/b-c.png) and 230/c.webp`, "img");
    assert.deepEqual(
      imgs.map((i) => i.src),
      ["/api/s3/230/after-a.png", "/api/s3/230/b-c.png", "/api/s3/230/c.webp"]
    );
    const [a] = of("[report](s3://agent-kanban/230/r.json)", "a");
    assert.equal(a.href, "/api/s3/230/r.json");
    assert.equal(MD.proxyUrl("230/a?b#c.png"), "/api/s3/230/a%3Fb%23c.png");
  },
  globsStayText() {
    assert.deepEqual(of("-> s3 s3://agent-kanban/230/before-*.png", "img"), []);
    assert.deepEqual(of("-> s3 s3://agent-kanban/230/before-*.png", "a"), []);
  },
  trailingPunctuationStaysText() {
    const n = MD.parse("see https://example.com/x.")[0].c;
    assert.equal(n[1].href, "https://example.com/x");
    assert.equal(n[2].v, ".");
  },
  configurableEndpoint() {
    MD.configure({ endpoint: "https://minio.local:9000/", bucket: "shots" });
    try {
      assert.equal(MD.s3Key("https://minio.local:9000/shots/1/a.png"), "1/a.png");
      assert.equal(MD.s3Key(EXPIRED), null);
      assert.equal(of("shots/1/a.png", "img")[0].src, "/api/s3/1/a.png");
    } finally {
      MD.configure({ endpoint: "https://s3.example.test", bucket: "agent-kanban" });
    }
  },
  sanitizer() {
    const src = [
      "<script>alert(1)</script><img src=x onerror=alert(1)>",
      "[x](javascript:alert(1)) [y](data:text/html,hi) [z](  JaVaScRiPt:alert(1))",
      "![e](https://evil.test/track.png) ![d](data:image/png;base64,AAAA)",
      "[ok](https://gitlab.com/x) <a href=javascript:alert(1)>a</a>",
    ].join("\n\n");
    const nodes = all(src);
    for (const n of nodes) assert.ok(ALLOWED.has(n.t), n.t);
    for (const a of nodes.filter((n) => n.t === "a")) assert.match(a.href, /^(https?:\/\/|mailto:|\/api\/s3\/)/i);
    assert.deepEqual(
      nodes.filter((n) => n.t === "img"),
      [],
      "external/data images must not become <img>"
    );
    assert.ok(nodes.some((n) => n.t === "text" && n.v.includes("<script>")), "raw HTML stays literal text");
    assert.equal(MD.safeHref("javascript:alert(1)"), null);
    assert.equal(MD.safeHref("vbscript:x"), null);
  },
  blocks() {
    const b = MD.parse("# Title\n\n- one **b** `c`\n- two\n\n1. x\n2. y\n\n```\n<b>raw</b>\n```\n\n> quote\n\n---\nline1\nline2");
    assert.deepEqual(
      b.map((n) => n.t),
      ["h", "ul", "ol", "pre", "blockquote", "hr", "p"]
    );
    assert.equal(b[3].v, "<b>raw</b>");
    assert.deepEqual(
      b[6].c.map((n) => n.t),
      ["text", "br", "text"]
    );
  },
  tables() {
    const b = MD.parse("| a | b |\n| --- | --- |\n| 1 | 2 |\n| 3 | 4 |");
    assert.equal(b.length, 1);
    assert.equal(b[0].t, "table");
    const rows = b[0].c;
    assert.equal(rows.length, 3);
    assert.deepEqual(rows[0].c.map((c) => c.t), ["th", "th"]);
    assert.deepEqual(rows[1].c.map((c) => c.t), ["td", "td"]);
    assert.equal(rows[1].c[0].c[0].v, "1");
    // inline formatting inside cells
    const t2 = MD.parse("| a |\n| --- |\n| **b** `c` |")[0];
    assert.deepEqual(t2.c[1].c[0].c.map((n) => n.t), ["strong", "text", "code"]);
    // no leading/trailing pipes required, colons in the delimiter row allowed
    assert.equal(MD.parse("a | b\n:--- | ---:\n1 | 2")[0].t, "table");
    // not a table without a delimiter row: stays a paragraph
    assert.equal(MD.parse("| a | b |\n| 1 | 2 |")[0].t, "p");
    // a row shorter than the header renders as-is
    assert.equal(MD.parse("| a | b |\n| --- | --- |\n| 1 |")[0].c[1].c.length, 1);
  },
  tableInterrupts() {
    // blank line before the table: paragraph and table are separate blocks
    const b = MD.parse("intro\n\n| a |\n| --- |\n| 1 |");
    assert.deepEqual(b.map((n) => n.t), ["p", "table"]);
    // and so is a table that directly follows a paragraph line
    const direct = MD.parse("intro:\n| a |\n| --- |\n| 1 |");
    assert.deepEqual(direct.map((n) => n.t), ["p", "table"]);
    assert.equal(direct[0].c.length, 1);
  },
  taskLists() {
    const ul = MD.parse("- [ ] todo\n- [x] done\n- plain")[0];
    assert.deepEqual(ul.c.map((li) => [!!li.task, !!li.checked]), [[true, false], [true, true], [false, false]]);
    assert.equal(ul.c[0].c[0].v, "todo");
    assert.equal(ul.c[1].c[0].v, "done");
    // uppercase X counts as done
    assert.equal(MD.parse("- [X] done")[0].c[0].checked, true);
    // ordered lists stay plain
    assert.equal(MD.parse("1. [ ] x")[0].c[0].task, undefined);
  },
  nestedLists() {
    const ul = MD.parse("- a\n  - b\n  - c\n- d")[0];
    assert.equal(ul.c.length, 2, "top level keeps two items");
    const sub = ul.c[0].c.filter((n) => n.t === "ul");
    assert.equal(sub.length, 1, "nested list lives inside the parent item");
    assert.equal(sub[0].c.length, 2);
    assert.equal(sub[0].c[0].c[0].v, "b");
    // mixed nesting: ordered inside unordered
    const mix = MD.parse("- a\n  1. x\n  2. y")[0].c[0].c.find((n) => n.t === "ol");
    assert.ok(mix, "ordered child");
    assert.equal(mix.c.length, 2);
    // deeper nesting recurses
    const deep = MD.parse("- a\n  - b\n    - c")[0].c[0].c.find((n) => n.t === "ul");
    assert.ok(deep.c[0].c.some((n) => n.t === "ul"), "three levels");
    // continuation text still joins the item
    const cont = MD.parse("- a\n  continued")[0];
    assert.ok(!cont.c[0].c.some((n) => n.t === "ul"), "indented plain text is not a list");
  },
  nestedListTasks() {
    const ul = MD.parse("- [ ] parent\n  - [x] child")[0];
    assert.equal(ul.c[0].task, true);
    const sub = ul.c[0].c.find((n) => n.t === "ul");
    assert.equal(sub.c[0].checked, true);
  },
  domRendersNewBlocks() {
    const made = [];
    const node = (tag) => ({ tag, attrs: {}, kids: [], className: "", disabled: false, checked: false, setAttribute(k, v) { this.attrs[k] = v; }, append(...k) { this.kids.push(...k); }, addEventListener() {} });
    const doc = {
      createDocumentFragment: () => node("#frag"),
      createTextNode: (v) => ({ tag: "#text", v }),
      createElement: (t) => (made.push(t), node(t)),
    };
    MD.toDom(MD.parse("| a |\n| --- |\n| 1 |\n\n- [x] task"), null, doc);
    for (const t of ["table", "tr", "th", "td", "input"]) assert.ok(made.includes(t), t + " created");
  },
  domOnlyAllowlistedTags() {
    // Minimal DOM stub: records created tag names and attributes.
    const made = [];
    const node = (tag) => ({ tag, attrs: {}, kids: [], className: "", setAttribute(k, v) { this.attrs[k] = v; }, append(...k) { this.kids.push(...k); }, addEventListener() {} });
    const doc = {
      createDocumentFragment: () => node("#frag"),
      createTextNode: (v) => ({ tag: "#text", v }),
      createElement: (t) => (made.push(t), node(t)),
    };
    MD.toDom(MD.parse("<b>x</b> [a](javascript:1) ![s](230/a.png)\n# h\n```\ncode\n```"), null, doc);
    for (const t of made) assert.ok(["p", "br", "a", "img", "h1", "pre", "code"].includes(t), t);
  },
};

let failed = 0;
for (const [name, fn] of Object.entries(tests)) {
  try {
    fn();
    console.log("ok", name);
  } catch (e) {
    failed++;
    console.log("FAIL", name, e.message);
  }
}
process.exit(failed ? 1 : 0);

// Prints md.js parse() trees for a JSON corpus on stdin: {"cfg": {"endpoint","bucket"}, "cases": ["...", ...]}.
// tests/test_markdown_port.py runs it to keep agent_kanban/core/markdown.py in step with the browser renderer.
"use strict";
const MD = require("../../src/agent_kanban/server/static/md.js");

let raw = "";
process.stdin.on("data", (d) => (raw += d));
process.stdin.on("end", () => {
  const { cfg, cases } = JSON.parse(raw);
  MD.configure(cfg);
  process.stdout.write(JSON.stringify(cases.map((c) => MD.parse(c))));
});

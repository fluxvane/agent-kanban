// The UI's copy of the hierarchy rules (static/hierarchy.js). Run by tests/test_web_issue_types.py, which passes
// a JSON file of cases computed by core/hierarchy.py so both sides must agree.
"use strict";
const assert = require("assert").strict;
const fs = require("fs");
const H = require("../../src/agent_kanban/server/static/hierarchy.js");

const tests = {
  // allowedTypes() offers exactly the types the server accepts for every parent/children combination.
  matchesServer() {
    const cases = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
    assert.ok(cases.length > 50);
    for (const c of cases) {
      const t = { id: 9, type: c.type, parent_id: c.parent ? 1 : null, ancestors: c.parent ? [{ id: 1, type: c.parent }] : [], children: c.children.map((k, i) => ({ id: 20 + i, type: k })) };
      assert.deepEqual(H.allowedTypes(t), c.allowed, JSON.stringify(c));
    }
  },
  childTypesDefaultFirst() {
    assert.deepEqual(H.childTypes(null), ["task", "story", "bug", "epic"]);
    assert.deepEqual(H.childTypes({ type: "epic" }), ["task", "story", "bug"]);
    assert.deepEqual(H.childTypes({ type: "story" }), ["subtask"]);
    assert.deepEqual(H.childTypes({ type: "subtask" }), []);
    assert.deepEqual(H.childTypes({}), ["subtask"]); // a row without a type is a task
  },
  hiddenParentKeepsType() {
    assert.deepEqual(H.allowedTypes({ type: "story", parent_id: 3, ancestors: [], children: [] }), ["story"]);
  },
  epicOf() {
    assert.deepEqual(H.epicOf({ id: 1, type: "epic", title: "E" }), { id: 1, title: "E" });
    assert.deepEqual(H.epicOf({ id: 3, type: "subtask", ancestors: [{ id: 1, type: "epic", title: "E" }, { id: 2, type: "story", title: "S" }] }), { id: 1, title: "E" });
    assert.equal(H.epicOf({ id: 3, type: "subtask", ancestors: [{ id: 2, type: "task", title: "T" }] }), null);
    assert.equal(H.epicOf({ id: 4 }), null);
  },
  epicLanes() {
    const e1 = { id: 1, type: "epic", title: "Low", priority: 3 };
    const e2 = { id: 2, type: "epic", title: "High", priority: 1 };
    const a = { id: 10, type: "story", ancestors: [{ id: 1, type: "epic", title: "Low" }] };
    const b = { id: 11, type: "subtask", ancestors: [{ id: 2, type: "epic", title: "High" }, { id: 12, type: "task", title: "T" }] };
    const loose = { id: 13, type: "task", ancestors: [] };
    const closedEpicChild = { id: 14, type: "bug", ancestors: [{ id: 5, type: "epic", title: "Done epic" }] };
    const lanes = H.epicLanes([loose, a, e1, b, e2, closedEpicChild], [e1, e2, a, b, loose, closedEpicChild]);
    assert.deepEqual(lanes.map((l) => l.key), ["2", "5", "1", "none"]);
    assert.deepEqual(lanes.map((l) => l.tasks.map((t) => t.id)), [[11], [14], [10], [13]]);
    assert.equal(lanes[0].epic, e2); // the full row: its progress and status reach the header
    assert.deepEqual(lanes[1].epic, { id: 5, title: "Done epic", type: "epic" });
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

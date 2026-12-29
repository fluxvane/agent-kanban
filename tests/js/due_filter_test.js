// The deadline filter of the board (static/app-state.js). Run by tests/test_web_due_filter.py in several time zones; the
// clock is fixed late on 10 March 2026, when UTC is already on another day in some of them.
"use strict";
const assert = require("assert").strict;
const { loadPage, runTests } = require("./ui_stub.js");

class Clock extends Date {
  constructor(...a) {
    super(...(a.length ? a : [2026, 2, 10, 23, 30]));
  }
}
const task = (id, due_date, more) => ({ id, title: `T${id}`, status: "todo", type: "task", board: "acme", lane: "worker", due_date, ...more });
const TASKS = [
  task(1, "2026-03-09"),
  task(2, "2026-03-09", { status: "done" }),
  task(3, "2026-03-10", { release: "2.5" }),
  task(4, "2026-03-17", { release: "2.5" }),
  task(5, "2026-03-18", { release: "2.5" }),
  task(6, null, { release: "2.5" }),
  task(7, ""),
];
function open(search = "", tasks = TASKS) {
  const page = loadPage(["hierarchy.js", "app-base.js", "app-state.js", "app-calendar.js"], async () => ({}), {
    Date: Clock, window: { matchMedia: () => ({ matches: false, addEventListener() {} }), addEventListener() {} }, URLSearchParams, location: { search, pathname: "/" }, input: tasks, BD_SECTIONS: [["info", "Info"]], PLAN_VIEWS: [["plan", "Plan"]],
    history: { replaceState: (a, b, url) => (page.url = url) },
  });
  page.run("data = { tasks: input, boards: [] }; readURL();");
  page.shown = () => [...page.run("filteredTasks().map((t) => t.id)")];
  return page;
}

runTests({
  async eachChoiceShowsItsDays() {
    const want = { overdue: [1], today: [3], week: [3, 4], none: [6, 7], "": [1, 2, 3, 4, 5, 6, 7] };
    for (const [due, ids] of Object.entries(want)) assert.deepEqual(open(due && `?due=${due}`).shown(), ids, due);
  },
  async itCombinesWithTheRelease() {
    assert.deepEqual(open("?release=2.5&due=week").shown(), [3, 4]);
    assert.deepEqual(open("?release=2.5&due=none").shown(), [6]);
    assert.deepEqual(open("?release=2.5&due=overdue").shown(), []);
  },
  async theAddressKeepsItAndAnUnknownValueIsIgnored() {
    const page = open("?due=week");
    page.run("writeURL()");
    assert.match(page.url, /[?&]due=week\b/);
    const odd = open("?due=someday");
    assert.equal(odd.shown().length, TASKS.length);
    odd.run("writeURL()");
    assert.doesNotMatch(odd.url, /due=/);
  },
});

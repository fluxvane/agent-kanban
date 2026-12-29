// The Dashboard tab (static/app-dashboard.js): what counts as needing attention, the figures, who works on what, and the
// page itself while its parts arrive. Run by tests/test_web_dashboard.py; the clock is fixed at 10 March 2026.
"use strict";
const assert = require("assert").strict;
const { loadPage, runTests } = require("./ui_stub.js");

const task = (id, more) => ({ id, title: `T${id}`, status: "todo", type: "task", board: "acme", assignee: "", priority: 2, due_date: "", updated_at: 0, ...more });
const NEEDS = { total: 0, human: [], owner_todo: [], blocked: [], reaped: [], stale_holders: [] };
const METRICS = {
  throughput: Array.from({ length: 14 }, (_, i) => ({ day: `2026-02-${String(i + 10).padStart(2, "0")}`, created: 2, done: i < 7 ? 1 : 3 })),
  cycle_secs: { count: 1, avg: 7200, median: 3600 },
  review_secs: { count: 0, avg: null, median: null },
  in_review: 0,
  reaps: { W1: 1, W2: 4 },
  pauses: {},
};

function open(tasks, { needs = NEEDS, metrics = METRICS, recent = [], releases = [] } = {}) {
  class Clock extends Date {
    constructor(...a) {
      super(...(a.length ? a : [2026, 2, 10, 12]));
    }
    static now() {
      return new Clock().getTime();
    }
  }
  const page = loadPage(["app-base.js", "app-calendar.js", "app-admin.js", "app-dashboard.js"], async () => ({}), {
    Date: Clock, went: [], state: { tab: "dashboard", board: "acme", cal: {} }, auth: { me: null }, presence: new Map(), keepFocus: (n, f) => f(), fk: (k, n) => n,
    roadmap: { list: releases, error: "" }, plannable: (r) => r.status === "planned", releaseKey: (r) => r.name, releaseWhen: () => "soon", plural: (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`,
    input: { tasks, needs, metrics, recent },
  });
  page.run("var data = { tasks: input.tasks }, needs = input.needs, metricsData = input.metrics; dash.recent = input.recent; var switchTab = (t) => went.push(t), openDrawer = (id) => went.push(id);");
  const view = page.document.querySelector("#view-dashboard");
  return { page, view, card: (name) => view.walk().find((n) => n.attrs["aria-label"] === name) };
}

runTests({
  async figuresLeaveTheBacklogAndClosedTasksOut() {
    const { page } = open([task(1), task(2, { status: "backlog", due_date: "2026-03-01" }), task(3, { status: "done", due_date: "2026-03-01" }), task(4, { status: "in_progress" }), task(5, { status: "review", due_date: "2026-03-17" }), task(6, { status: "blocked", due_date: "2026-03-18" })]);
    const f = page.run("dashFigures(data.tasks)");
    // a parked task that is overdue still shows as overdue, as in the calendar
    assert.deepEqual({ ...f }, { open: 4, backlog: 1, running: 1, review: 1, blocked: 1, overdue: 1, soon: 1 });
  },
  async attentionListsATaskOnceWithEveryReason() {
    const late = task(1, { due_date: "2026-03-09", status: "blocked" });
    const older = task(2, { due_date: "2026-03-01" });
    const asked = task(3, { status: "human" });
    const held = task(4, { status: "in_progress" });
    const needs = { ...NEEDS, total: 4, human: [asked], blocked: [late], reaped: [held], stale_holders: [{ agent: "W1", tasks: [held] }] };
    const { page } = open([late, older, asked, held], { needs });
    const got = page.run("dashAttention(data.tasks, needs)").map(({ t, why }) => [t.id, [...why]]);
    assert.deepEqual([...got], [[3, ["human"]], [2, ["overdue"]], [1, ["overdue", "blocked"]], [4, ["stale"]]]);
  },
  async peopleAreCountedByWhatTheyHold() {
    const { page } = open([task(1), task(2, { assignee: "W1" }), task(3, { assignee: "W2", status: "in_progress", due_date: "2026-03-01" }), task(4, { assignee: "W1", status: "done" }), task(5, { status: "blocked" }), task(6, { assignee: "W1", status: "backlog" })]);
    const { free, people } = page.run("dashPeople(data.tasks)");
    assert.equal(free, 1);
    assert.deepEqual([...people].map((p) => ({ ...p })), [{ name: "W2", open: 1, running: 1, late: 1 }, { name: "W1", open: 1, running: 0, late: 0 }]);
  },
  async thePageShowsEveryCard() {
    const { page, view, card } = open([task(1, { due_date: "2026-03-11" })], { recent: [task(9, { status: "done" })], releases: [{ name: "v2", status: "planned", progress: { done: 1, total: 2 } }, { name: "v1", status: "released", progress: { done: 1, total: 1 } }] });
    page.run("renderDashboard()");
    assert.match(view.textContent, /21Done, 7 days14 more than the 7 days before/);
    assert.match(card("Due in 7 days").textContent, /T1Tomorrow/);
    assert.match(card("Created and done").textContent, /14 days: 28 created, 28 done/);
    assert.match(card("Needs attention").textContent, /Nothing is stuck/);
    assert.match(card("Releases").textContent, /v2/);
    assert.doesNotMatch(card("Releases").textContent, /v1/);
    assert.match(card("Finished last").textContent, /T9/);
    assert.match(card("Speed").textContent, /60m.*2\.0h.*5leases ran out in 30 days: W2 4, W1 1/);
    page.find(card("Due in 7 days"), "Calendar").click();
    assert.deepEqual([...page.run("went")], ["calendar"]);
  },
  async partsThatHaveNotArrivedDoNotHoldUpTheRest() {
    const { page, view, card } = open([task(1)], { needs: null, metrics: null, recent: null });
    page.run("renderDashboard()");
    assert.match(card("Where the work is").textContent, /To do1/);
    assert.match(view.textContent, /–Needs you/);
    page.run("data = null; renderDashboard()");
    assert.match(view.textContent, /Dashboard/);
  },
  async anAnswerForAnotherBoardIsDropped() {
    const { page } = open([], { metrics: null, recent: null });
    const loading = page.run("loadDashboard()");
    page.run("state.board = 'other'");
    await loading;
    assert.equal(page.run("metricsData"), null);
  },
});

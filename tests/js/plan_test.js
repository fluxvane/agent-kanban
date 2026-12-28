// The Plan and Timeline views of the Roadmap (static/app-plan.js): periods, positions on the timeline, filters, groups
// and wording. Run by tests/test_web_plan.py in several time zones; the clock is fixed at 20 May 2026.
"use strict";
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const read = (name) => fs.readFileSync(path.join(__dirname, "../../src/agent_kanban/server/static", name), "utf8");
const RealDate = Date;
class FixedDate extends RealDate {
  constructor(...args) {
    super(...(args.length ? args : [2026, 4, 20, 23, 30]));
  }
}
function el(tag, attrs, ...children) {
  const node = { tag, attrs: attrs || {}, style: {}, dataset: {}, children: children.flat(3).filter((c) => c !== null && c !== undefined && c !== false) };
  node.append = (...more) => node.children.push(...more);
  return node;
}
const text = (n) => (typeof n !== "object" ? String(n) : (n.attrs.text === undefined ? "" : String(n.attrs.text)) + n.children.map(text).join(" "));
const all = (n, pred, out = []) => {
  if (typeof n !== "object") return out;
  if (pred(n)) out.push(n);
  n.children.forEach((c) => all(c, pred, out));
  return out;
};
const byClass = (n, cls) => all(n, (x) => (x.attrs.class || "").split(" ").includes(cls));

function load() {
  const state = { board: "acme", plan: { view: "plan", span: "quarter", day: "" } };
  const stub = (name) => (...args) => el(name, {}, ...args.filter((a) => typeof a === "string"));
  const api = new Function(
    "Date", "el", "icon", "CLOSED", "state", "fk", "docBtn", "docsEmpty", "statusPill", "typeIcon", "prio", "plural", "releaseKey",
    read("app-calendar.js") + read("app-plan.js") + "\nreturn { periodOf, planPeriod, dayAt, daysBetween, plan, planGroup, planBody, planTimeline, timelineMarks, addDays, reasonText, releaseDates, deadlineCell, PLAN_FILTERS };"
  )(
    FixedDate, el, () => null, new Set(["done", "cancelled"]), state, (key, node) => node,
    (ic, t) => el("button", { text: t }), (a, b) => el("div", { class: "empty", text: `${a} ${b}` }),
    stub("status"), stub("type"), stub("prio"), (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`, (r) => r.board + "\n" + r.name
  );
  return { ...api, state };
}
const card = (id, more) => ({ id, board: "acme", title: "t" + id, status: "todo", type: "task", priority: 2, assignee: "", blocker_kind: "", due_date: "", release: "", deadline: "none", ...more });
const figures = (more) => ({ total: 2, done: 1, in_progress: 0, blocked: 0, human: 0, todo: 1, cancelled: 0, percent: 50, overdue: 0, due_soon: 0, no_deadline: 1, bugs: 0, bugs_open: 0, ...more });
const release = (name, more) => ({ board: "acme", name, status: "active", start_date: "", target_date: "", goal: "", doc: null, health: "on_track", reasons: [], figures: figures(), cards: [], ...more });
const payload = (more) => ({ board: "acme", start: "2026-04-01", end: "2026-06-30", today: "2026-05-20", elapsed: 54, figures: figures(), releases: [], tasks: [], bugs: [], undated: [], ...more });

const tests = {
  periods() {
    const { periodOf } = load();
    assert.deepEqual(periodOf("quarter", "2026-12-28"), { from: "2026-10-01", to: "2026-12-31", label: "Q4 2026" });
    assert.deepEqual(periodOf("quarter", "2028-02-29"), { from: "2028-01-01", to: "2028-03-31", label: "Q1 2028" });
    assert.deepEqual(periodOf("year", "2026-05-20"), { from: "2026-01-01", to: "2026-12-31", label: "2026" });
  },
  quartersMeetWithoutAGap() {
    const { periodOf, daysBetween } = load();
    let p = periodOf("quarter", "2024-01-01");
    for (let i = 0; i < 20; i++) {
      const d = new RealDate(+p.to.slice(0, 4), +p.to.slice(5, 7) - 1, +p.to.slice(8) + 1, 12);
      const next = periodOf("quarter", [d.getFullYear(), String(d.getMonth() + 1).padStart(2, "0"), "01"].join("-"));
      assert.equal(daysBetween(p.to, next.from), 1);
      p = next;
    }
  },
  aDaySitsWhereItsShareOfThePeriodIs() {
    const { periodOf, dayAt } = load();
    const p = periodOf("quarter", "2026-05-20"); // 91 days, over a change of the clocks in many zones
    assert.equal(dayAt(p, "2026-04-01"), 0);
    assert.equal(dayAt(p, "2026-06-30", true), 100);
    assert.equal(dayAt(p, "2026-05-01").toFixed(4), ((100 * 30) / 91).toFixed(4));
  },
  aFilterOpensGroupsAndDropsEmptyOnes() {
    const { plan, planGroup } = load();
    plan.data = payload();
    const cards = [card(1, { deadline: "overdue", due_date: "2026-05-01" }), card(2)];
    assert.equal(byClass(planGroup("a", "A", cards, { folded: true }), "plan-row").length, 0);
    plan.filter = "overdue";
    assert.equal(byClass(planGroup("a", "A", cards, { folded: true }), "plan-row").length, 1);
    assert.equal(planGroup("b", "B", [card(2)]), null);
  },
  longGroupsSayHowManyThereAre() {
    const { plan, planGroup } = load();
    const cards = Array.from({ length: 40 }, (_, i) => card(i + 1));
    const node = planGroup("a", "A", cards);
    assert.equal(byClass(node, "plan-row").length, 25);
    assert.match(text(node), /Show all 40/);
    plan.full.add("a");
    assert.equal(byClass(planGroup("a", "A", cards), "plan-row").length, 40);
  },
  bugsOutsideThePlanAreShownForBugsOnly() {
    const { plan, planBody } = load();
    const d = (plan.data = payload({ tasks: [card(1)], bugs: [card(9, { type: "bug" })] }));
    const names = () => byClass(planBody(d)[2], "plan-group").map((g) => g.attrs["aria-label"]);
    assert.deepEqual(names(), ["Tasks due in this period", "Open bugs outside the plan"]);
    plan.filter = "bugs";
    assert.deepEqual(names(), ["Open bugs outside the plan"]);
    plan.filter = "undated";
    assert.deepEqual(names(), ["Tasks due in this period"]);
  },
  openBugsLeavesTheFixedOnesOut() {
    const { PLAN_FILTERS } = load();
    const test = PLAN_FILTERS.find(([key]) => key === "bugs")[2];
    assert.deepEqual(["todo", "done", "cancelled"].map((status) => test(card(1, { type: "bug", status }))), [true, false, false]);
  },
  aMarkOpensExactlyItsTasksInThePlan() {
    const { plan, planBody, timelineMarks, periodOf } = load();
    const cards = [
      card(1, { due_date: "2026-05-10", deadline: "done", status: "done" }),
      card(2, { due_date: "2026-05-11", deadline: "overdue" }),
      card(3, { due_date: "2026-05-12", deadline: "cancelled", status: "cancelled" }),
      card(4, { due_date: "2026-06-12", deadline: "later" }),
    ];
    const d = (plan.data = payload({ tasks: cards, releases: [release("v", { target_date: "2026-06-01", cards: [card(9, { due_date: "2026-05-10", deadline: "overdue" })] })] }));
    plan.pick = timelineMarks(periodOf("quarter", "2026-05-20"), cards, "loose")[0].pick;
    const rows = byClass(planBody(d)[2], "plan-row").map((n) => n.attrs.title);
    assert.deepEqual(rows, ["Open #1", "Open #2"]);
  },
  marksNeverSitOnEachOther() {
    const { timelineMarks, periodOf, addDays } = load();
    for (const [span, px] of [["quarter", 496], ["year", 496]]) {
      const p = periodOf(span, "2026-05-20"); // 496 px: the track on a phone, the narrowest there is
      const cards = Array.from({ length: 40 }, (_, i) => card(i + 1, { due_date: addDays("2026-04-10", i), deadline: "later" }));
      const at = timelineMarks(p, cards, "loose").map((m) => (parseFloat(m.style.left) * px) / 100);
      for (let i = 1; i < at.length; i++) assert.ok(at[i] - at[i - 1] >= 16, `${span}: ${at[i] - at[i - 1]} px`);
    }
  },
  wording() {
    const { plan, reasonText, releaseDates, deadlineCell } = load();
    plan.data = payload();
    assert.equal(reasonText({ kind: "late", n: 1 }), "1 open task past the target date");
    assert.match(releaseDates(release("v", { target_date: "2026-05-18" })), /2 days past$/);
    assert.match(releaseDates(release("v", { target_date: "2026-05-20" })), /today$/);
    assert.equal(releaseDates(release("v")), "No dates");
    assert.match(text(deadlineCell(card(1, { deadline: "overdue", due_date: "2026-05-19" }))), /1 day late/);
    assert.match(text(deadlineCell(card(1, { deadline: "soon", due_date: "2026-05-23" }))), /in 3 days/);
    assert.equal(text(deadlineCell(card(1))).trim(), "No deadline");
  },
  barsAreCutAtThePeriodAndAMissingStartIsAMilestone() {
    const { plan, planTimeline } = load();
    const d = (plan.data = payload({
      releases: [
        release("long", { start_date: "2026-01-01", target_date: "2026-12-31" }),
        release("exact", { start_date: "2026-04-01", target_date: "2026-06-30" }),
        release("milestone", { target_date: "2026-06-30" }),
        release("slipped", { target_date: "2026-03-01" }),
        release("slipped bar", { start_date: "2026-02-01", target_date: "2026-03-31" }),
      ],
    }));
    const tl = planTimeline(d)[0];
    const bars = byClass(tl, "tl-bar");
    assert.deepEqual(bars.map((b) => [b.style.left, b.style.width]), [["0%", "100%"], ["0%", "100%"]]);
    assert.deepEqual(bars.map((b) => /cut-l cut-r/.test(b.attrs.class)), [true, false]);
    assert.equal(byClass(tl, "tl-stone").length, 1);
    assert.equal(byClass(tl, "tl-out").length, 2);
    assert.equal(byClass(tl, "tl-now").length, 1);
  },
  aMarkHasTheColourOfItsWorstTask() {
    const { timelineMarks, periodOf } = load();
    const marks = timelineMarks(periodOf("quarter", "2026-05-20"), [
      card(1, { due_date: "2026-05-10", deadline: "done", status: "done" }),
      card(2, { due_date: "2026-05-10", deadline: "overdue" }),
      card(3, { due_date: "2026-05-15", deadline: "done", status: "done" }),
      card(4, { due_date: "2026-05-20", deadline: "cancelled", status: "cancelled" }),
      card(5, { due_date: "2026-07-01", deadline: "later" }),
    ], "loose");
    assert.deepEqual(marks.map((m) => m.attrs["data-due"]), ["overdue", "done"]);
    assert.match(marks[0].attrs.title, /2 deadlines, 1 open/);
  },
};

for (const [name, fn] of Object.entries(tests)) {
  try {
    fn();
  } catch (e) {
    console.error(`${name}: ${e.stack}`);
    process.exitCode = 1;
  }
}

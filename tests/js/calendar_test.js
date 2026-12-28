// The Calendar tab (static/app-calendar.js): which days a view shows, paging, what is overdue, and the drawer's deadline
// field. Run by tests/test_web_calendar.py in several time zones; the clock is fixed at 10 March 2026.
"use strict";
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const src = fs.readFileSync(path.join(__dirname, "../../src/agent_kanban/server/static/app-calendar.js"), "utf8");
const RealDate = Date;
class FixedDate extends RealDate {
  constructor(...args) {
    super(...(args.length ? args : [2026, 2, 10, 23, 30]));
  }
}

function el(tag, attrs, ...children) {
  const node = { tag, attrs: attrs || {}, children: children.flat(), value: (attrs || {}).value || "", listeners: {}, validity: { badInput: false } };
  node.addEventListener = (type, fn) => (node.listeners[type] = fn);
  return node;
}
function load(ok = true) {
  const saves = [];
  const api = new Function(
    "Date", "el", "icon", "CLOSED", "save",
    src + "\nreturn { calDays, calStep, weekStart, addDays, isOverdue, byUrgency, dueField, dueTag, isoDay, dayDate, dayText };"
  )(FixedDate, el, () => null, new Set(["done", "cancelled"]), async (id, fields) => (saves.push([id, fields]), ok));
  return { ...api, saves };
}
const settle = () => new Promise((r) => setImmediate(r));

const tests = {
  viewsShowWholeWeeksFromMonday() {
    const { calDays } = load();
    assert.deepEqual(calDays("today", "2026-03-10"), ["2026-03-10"]);
    const week = calDays("week", "2026-03-15"); // a Sunday belongs to the week before it
    assert.deepEqual([week.length, week[0], week[6]], [7, "2026-03-09", "2026-03-15"]);
    const span = (iso) => ((d) => [d.length, d[0], d.at(-1)])(calDays("month", iso));
    assert.deepEqual(span("2026-03-10"), [42, "2026-02-23", "2026-04-05"]);
    assert.deepEqual(span("2026-04-30"), [35, "2026-03-30", "2026-05-03"]);
    assert.deepEqual(span("2027-02-14"), [28, "2027-02-01", "2027-02-28"]);
  },
  everyDayOfEveryMonthIsShownOnce() {
    const { calDays, calStep, addDays, isoDay, dayDate } = load();
    let month = "2024-01-01";
    for (let i = 0; i < 60; i++, month = calStep("month", month, 1)) {
      const days = calDays("month", month);
      assert.equal(new Set(days).size, days.length);
      assert.equal(days.length % 7, 0);
      const next = calStep("month", month, 1);
      for (let d = month; d < next; d = addDays(d, 1)) assert.ok(days.includes(d), d);
      assert.ok(days[6] >= month && days.at(-7) < next, "no week without a day of the month");
      assert.equal(isoDay(dayDate(month)), month);
    }
    assert.equal(month, "2029-01-01");
  },
  pagingCrossesMonthsAndYears() {
    const { calStep } = load();
    assert.equal(calStep("today", "2026-12-31", 1), "2027-01-01");
    assert.equal(calStep("week", "2026-03-03", -1), "2026-02-24");
    assert.equal(calStep("month", "2026-01-31", 1), "2026-02-01");
    assert.equal(calStep("month", "2026-01-31", -1), "2025-12-01");
  },
  headingsNameTheGregorianMonthOfTheGrid() {
    // a browser set to Persian names its own calendar's month unless told otherwise
    const real = FixedDate.prototype.toLocaleDateString;
    FixedDate.prototype.toLocaleDateString = function (_, opts) {
      return real.call(this, "fa-IR-u-nu-latn", opts);
    };
    try {
      const year = load().dayText("2026-12-28", { year: "numeric" });
      assert.ok(year.includes("2026"), year);
    } finally {
      delete FixedDate.prototype.toLocaleDateString;
    }
  },
  overdueIsOpenAndBeforeToday() {
    const { isOverdue } = load();
    const at = (due_date, status = "todo") => isOverdue({ due_date, status });
    assert.deepEqual([at("2026-03-09"), at("2026-03-10"), at("2026-03-09", "done"), at(""), at(undefined)], [true, false, false, false, false]);
    assert.equal(at("2026-03-01", "backlog"), true);
  },
  urgentFirstAndClosedLast() {
    const rows = [
      { id: 1, priority: 1, status: "done" },
      { id: 3, priority: 2, status: "todo" },
      { id: 2, priority: 2, status: "review" },
      { id: 4, priority: 1, status: "todo" },
    ];
    assert.deepEqual(rows.sort(load().byUrgency).map((t) => t.id), [4, 2, 3, 1]);
  },
  async aPickedDaySavesAtOnce() {
    const { dueField, saves } = load();
    const box = dueField({ id: 7, due_date: "" });
    box.value = "2026-03-12";
    box.listeners.change();
    box.listeners.blur();
    await settle();
    assert.deepEqual(saves, [[7, { due_date: "2026-03-12" }]]);
  },
  async aTypedDaySavesOnceWhenTheFieldIsLeft() {
    const { dueField, saves } = load();
    const box = dueField({ id: 7, due_date: "2026-03-01" });
    for (const [key, value] of [["1", "2026-03-01"], ["2", "2026-03-12"]]) {
      box.listeners.keydown({ key });
      box.value = value;
      box.listeners.change();
    }
    assert.deepEqual(saves, []);
    box.listeners.blur();
    await settle();
    assert.deepEqual(saves, [[7, { due_date: "2026-03-12" }]]);
  },
  async halfADateIsPutBackAndAnEmptyOneClears() {
    const { dueField, saves } = load();
    const box = dueField({ id: 7, due_date: "2026-03-01" });
    box.value = "";
    box.validity.badInput = true;
    box.listeners.blur();
    assert.deepEqual([box.value, saves], ["2026-03-01", []]);
    box.validity.badInput = false;
    box.value = "";
    box.listeners.change();
    await settle();
    assert.deepEqual(saves, [[7, { due_date: "" }]]);
  },
  async aRefusedSaveShowsTheOldDayAgain() {
    const { dueField } = load(false);
    const box = dueField({ id: 7, due_date: "2026-03-01" });
    box.value = "2026-03-12";
    box.listeners.change();
    await settle();
    assert.equal(box.value, "2026-03-01");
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

// The Admin page (static/app-admin.js): who gets it, what it shows, and the filter over the people. Run by
// tests/test_web_admin.py.
"use strict";
const assert = require("assert").strict;
const { loadPage, runTests } = require("./ui_stub.js");

const person = (id, more) => ({ id, name: `P${id}`, email: `p${id}@example.com`, joined_at: 1773000000, last_active: null, status: "", boards: 1, open_tasks: 2, agents: false, ...more });
const ANSWER = {
  today: "2026-03-10",
  people: { total: 1204, invited: 1, disabled: 0, new_7d: 1, new_30d: 3, active_today: 1, active_7d: 2, active_prev_7d: 5, active_30d: 3, active_prev_30d: 3 },
  daily: Array.from({ length: 30 }, (_, i) => ({ day: new Date(Date.UTC(2026, 1, 9 + i)).toISOString().slice(0, 10), active: i % 4 })),
  work: { boards: 4, tasks_open: 9, tasks_new_7d: 2, agent_users_30d: 1 },
  users: [person(1, { last_active: "2026-03-10", agents: true }), person(2, { last_active: "2026-03-04" }), person(3, { last_active: "2026-03-03" }), person(4, { name: "", status: "invited" }), person(5, { status: "disabled", last_active: "2026-03-10" })],
  users_total: 5,
  server: { version: "1.2.3", schema_version: 35 },
};

function open(api, me = { super_admin: true }) {
  const page = loadPage(["app-base.js", "app-admin.js"], api, { state: { tab: "admin" }, auth: { me }, went: [], writeURL() {}, render() {}, setBusy() {}, skEl: () => null, keepFocus: (n, f) => f(), fk: (k, n) => n });
  const view = page.document.querySelector("#view-admin");
  return { page, view, names: () => view.walk().filter((n) => n.className === "member-name").map((n) => n.textContent) };
}

runTests({
  async itShowsTheNumbersAndThePeople() {
    const { page, view, names } = open(async () => ANSWER);
    await page.run("loadUsage()");
    assert.equal(page.calls[0].path, "/api/admin/usage");
    assert.match(view.textContent, /1,204People/);
    assert.match(view.textContent, /3 fewer than the 7 days before/);
    assert.match(view.textContent, /same as the 30 days before/);
    assert.deepEqual(names(), ["P1", "P2", "P3", "p4@example.com", "P5"]);
    assert.equal(view.walk().filter((n) => n.className.startsWith("usage-bar")).length, 30);
  },
  async theFiltersAndTheSearch() {
    const { page, view, names } = open(async () => ANSWER);
    await page.run("loadUsage()");
    await page.find(view, "Active, 7 days").click();
    assert.deepEqual(names(), ["P1", "P2"], "seven days, today included; a disabled account is not active");
    await page.find(view, "Quiet").click();
    assert.deepEqual(names(), ["P3"]);
    await page.find(view, "Invited").click();
    assert.deepEqual(names(), ["p4@example.com"]);
    await page.find(view, "All").click();
    const search = page.find(view, "Find a person");
    search.value = "P2@EX";
    search.dispatchEvent({ type: "input" });
    assert.deepEqual(names(), ["P2"]);
    search.value = "nobody";
    search.dispatchEvent({ type: "input" });
    assert.match(view.textContent, /Nobody matches/);
  },
  async aLongListIsShownInPages() {
    const users = Array.from({ length: 45 }, (_, i) => person(i + 1));
    const { page, view, names } = open(async () => ({ ...ANSWER, users, users_total: 45 }));
    await page.run("loadUsage()");
    assert.deepEqual([names().length, names()[0]], [20, "P1"]);
    assert.equal(page.find(view, "Prev").disabled, true);
    await page.find(view, "Next").click();
    await page.find(view, "Next").click();
    assert.deepEqual(names(), ["P41", "P42", "P43", "P44", "P45"]);
    assert.equal(page.find(view, "Next").disabled, true);
    assert.match(view.textContent, /41\u201345 of 45/);
    const search = page.find(view, "Find a person");
    search.value = "p1";
    search.dispatchEvent({ type: "input" });
    assert.equal(names()[0], "P1", "a search starts at its first page");
  },
  async theSwitchGivesOnePersonTheAiHelp() {
    const { page, view } = open(async (method) => (method === "POST" ? { user_id: 1, ai_access: true } : ANSWER));
    await page.run("loadUsage()");
    const box = page.find(view, "AI for tasks: P1");
    box.checked = true;
    await box.dispatchEvent({ type: "change" });
    assert.deepEqual(page.calls.at(-1), { method: "POST", path: "/api/admin/ai-access", body: { user_id: 1, enabled: true } });
  },
  async aLiveUpdateOfTheBoardsLeavesThePageAlone() {
    const { page, view } = open(async () => ANSWER);
    await page.run("loadUsage()");
    const before = view.kids[0];
    page.run("renderAdmin()");
    assert.equal(view.kids[0], before);
  },
  async anErrorCanBeTriedAgain() {
    let broken = true;
    const { page, view, names } = open(async () => {
      if (broken) throw { status: 500, error: "internal error" };
      return ANSWER;
    });
    await page.run("loadUsage()");
    broken = false;
    await page.find(view, "Try again").click();
    assert.equal(names().length, 5);
  },
  async anybodyElseIsSentToTheBoard() {
    const { page, view } = open(async () => ANSWER, { super_admin: false });
    page.run("renderAdmin()");
    assert.deepEqual([page.run("state.tab"), view.kids.length], ["board", 0]);
  },
  async daysAreSaidInWords() {
    const { page } = open(async () => ANSWER);
    const when = (day) => page.run(`usageWhen(${JSON.stringify(day)}, "2026-03-10")`);
    assert.deepEqual([null, "2026-03-10", "2026-03-09", "2026-02-20", "2025-12-31"].map(when), ["Never", "Today", "Yesterday", "18 days ago", "Dec 31, 2025"]);
  },
});

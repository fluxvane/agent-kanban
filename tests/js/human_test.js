// Tasks that wait for a person: the inbox group and the answer dialog. Run by tests/test_human_status.py.
"use strict";
const assert = require("assert").strict;
const { loadPage, runTests } = require("./ui_stub.js");

const task = { id: 5, title: "Deploy", board: "b", priority: 2, status: "human", assignee: "W1", created_by: "MAIN", updated_at: 1, description: "", question: "Which region?" };
const none = { owner_todo: [], blocked: [], reaped: [], stale_holders: [] };

function open(needs) {
  const page = loadPage(["auth.js", "app-base.js", "app-needs.js"], async () => ({}), {
    state: { tab: "needs", board: "b" }, needs, openDrawer() {}, scheduleRefresh() {}, setBusy() {}, skEl() {},
  });
  page.run("renderNeeds()");
  page.view = page.document.querySelector("#view-needs");
  page.modal = page.document.querySelector("#modal");
  page.sent = () => page.calls.filter((c) => c.method === "POST");
  return page;
}

const tests = {
  theQuestionIsShownFirst() {
    const page = open({ ...none, human: [task], total: 1 });
    const text = page.view.textContent;
    assert.match(text, /Human · 1/);
    assert.match(text, /Which region\?/);
    assert.match(text, /from W1/);
  },
  async anAnswerGoesBackWithTheTask() {
    const page = open({ ...none, human: [task], total: 1 });
    page.find(page.view, "Answer").click();
    await page.settle();
    assert.match(page.modal.textContent, /Which region\?/);
    page.find(page.modal, "Send back to agents").click();
    await page.settle();
    assert.deepEqual(page.sent(), [], "an empty answer is not sent");
    page.find(page.modal, "Your answer").value = " eu-west-1 ";
    page.find(page.modal, "Send back to agents").click();
    await page.settle();
    assert.deepEqual(page.sent(), [{ method: "POST", path: "/api/update", body: { id: 5, status: "todo", note: "eu-west-1" } }]);
  },
  async cancelSendsNothing() {
    const page = open({ ...none, human: [task], total: 1 });
    page.find(page.view, "Answer").click();
    await page.settle();
    page.find(page.modal, "Cancel").click();
    await page.settle();
    assert.deepEqual(page.sent(), []);
  },
  anOlderServerWithoutTheGroupStillWorks() {
    assert.match(open({ ...none, blocked: [{ ...task, last_note: "x", blocked_by: [] }], total: 1 }).view.textContent, /Blocked · 1/);
  },
};
runTests(tests);

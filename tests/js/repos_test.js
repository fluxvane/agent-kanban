// The Repositories section of the board page (static/app-repos.js) under a DOM stub. Run by tests/test_web_repos.py.
"use strict";
const assert = require("assert").strict;
const { loadPage, runTests } = require("./ui_stub.js");

const repo = (over = {}) => ({ id: 7, provider: "gitlab", path: "acme/app", url: "https://git.example.com/acme/app", hooks_url: "https://git.example.com/acme/app/-/hooks", auto_close: false, webhook: true, last_event_at: null, ...over });
const providers = [{ name: "gitlab", label: "GitLab" }, { name: "github", label: "GitHub" }];

function open(answers = {}) {
  const server = { repos: [repo()], projects: [], remove: { ok: true, hook_left: false }, ...answers };
  const page = loadPage(["auth.js", "app-base.js", "app-boards.js", "app-repos.js"], async (method, path) => {
    if (path.includes("/connect/projects")) return { projects: server.projects };
    if (method === "GET" && path.endsWith("/repos")) return { repos: server.repos, providers };
    if (method === "DELETE" && path.includes("/repos/")) return server.remove;
    return method === "POST" ? { imported: null } : {};
  }, { state: { tab: "boards", board: "b", panel: "b" } });
  page.run("renderPanel = () => {}; bp.name = 'b'; bp.data = { name: 'b', my_role: 'admin' }");
  page.section = (admin) => page.run(`bdRepos({ name: "b" }, ${admin})`);
  page.modal = page.document.querySelector("#modal");
  page.server = server;
  page.sent = () => page.calls.filter((c) => c.method !== "GET");
  return page;
}
const buttons = (root) => root.walk().filter((n) => n.tag === "button").map((n) => n.attrs["aria-label"] || n.textContent);

const tests = {
  async onlyAnAdminGetsControls() {
    const page = open();
    await page.run("loadRepos('b')");
    assert.deepEqual(buttons(page.section(true)), ["Add from GitLab", "Add from GitHub", "Remove acme/app"]);
    const viewer = page.section(false);
    assert.deepEqual(buttons(viewer), []);
    assert.equal(viewer.walk().find((n) => n.tag === "input").disabled, true);
  },
  async anAnswerForAnotherBoardIsDropped() {
    const page = open();
    const loading = page.run("loadRepos('b')");
    page.run("bp.name = 'c'; bp.repos = null");
    await loading;
    assert.equal(page.run("bp.repos"), null);
  },
  webhookState() {
    const hookState = open().run("hookState");
    assert.equal(hookState(repo({ webhook: false }))[1], "No webhook");
    assert.equal(hookState(repo())[1], "Webhook on, no event yet");
    assert.match(hookState(repo({ last_event_at: 1 }))[1], /^Last event \d+d ago$/);
  },
  async removingAsksFirstAndNamesAWebhookThatIsLeft() {
    const page = open({ remove: { ok: true, hook_left: true } });
    await page.run("loadRepos('b')");
    for (const answer of ["Cancel", "Remove repository"]) {
      const done = page.find(page.section(true), "Remove acme/app").click();
      await page.find(page.modal, answer).click();
      await done;
      await page.settle();
      assert.equal(page.sent().length, answer === "Cancel" ? 0 : 1);
    }
    assert.deepEqual([page.sent()[0].method, page.sent()[0].path], ["DELETE", "/api/boards/b/repos/7"]);
    assert.match(page.modal.textContent, /still exists on GitLab/);
  },
  async closingThePickerRevokesTheToken() {
    const page = open({ projects: [{ id: 1, path: "acme/app", linked: true }, { id: 2, path: "acme/api", linked: false }] });
    page.run("openRepoPicker('b', { name: 'gitlab', label: 'GitLab' })");
    await page.settle();
    assert.ok(page.find(page.modal, "Renew the webhook of acme/app"));
    await page.find(page.modal, "Add acme/api").click();
    assert.deepEqual(page.sent()[0].body, { provider: "gitlab", project_id: 2 });
    assert.match(page.toasts()[0], /recent merge requests could not be read/);
    await page.find(page.modal, "Done").click();
    assert.deepEqual([page.sent()[1].method, page.sent()[1].path], ["DELETE", "/api/boards/b/connect"]);
  },
};
runTests(tests);

// The Docs tab (static/app-docs.js) under a DOM stub: above all, that text being written survives whatever happens to
// the doc meanwhile. Run by tests/test_web_docs.py.
"use strict";
const assert = require("assert").strict;
const { loadPage, runTests } = require("./ui_stub.js");

const FILES = ["auth.js", "app-base.js", "mdfield.js", "app-boards.js", "app-docs.js"];
const doc = (over = {}) => ({ board: "b", slug: "plan", kind: "decision", title: "Plan", body: "one\n", status: "active", superseded_by: null, rev: 1, created_at: 100, updated_at: 100, updated_by: "W1", tasks: [], my_role: "admin", ...over });
const missing = { status: 400, error: "doc 'plan' not found on board 'b'" };

// A page on ?tab=docs&board=b&doc=plan. `server.doc` is what the server holds (null: no such doc).
async function open(over = {}, globals = {}) {
  const server = { doc: doc(over), list: { docs: [], total: 0 }, refuse: null, hold: null };
  const api = async (method, path, body) => {
    if (path.startsWith("/auth/site")) return {};
    if (path.startsWith("/api/docs?")) return server.list;
    if (method === "GET") {
      if (!server.doc) throw missing;
      return server.doc;
    }
    if (server.hold) await server.hold;
    if (server.refuse) throw server.refuse;
    if (method === "DELETE") {
      server.doc = null;
      return { ok: true };
    }
    if (server.doc && body.base_rev !== server.doc.rev) throw { status: 400, error: "doc 'plan' changed" };
    if (!server.doc && body.base_rev) throw missing;
    server.doc = doc({ ...server.doc, title: body.title, body: body.body + "\n", rev: server.doc ? server.doc.rev + 1 : 1 });
    return { rev: server.doc.rev };
  };
  const page = loadPage(FILES, api, {
    state: { tab: "docs", board: "b", doc: "plan" },
    store: null,
    writeURL() {},
    visibleBoards: () => [],
    selectBoard() {},
    ...globals,
  });
  page.server = server;
  page.ui = page.run("docsUI");
  page.view = page.document.querySelector("#view-docs");
  page.load = page.run("loadDocs");
  await page.load();
  return page;
}
async function edit(page) {
  await page.find(page.view, "Edit").click();
  const { root } = page.ui.draft;
  page.title = page.find(root, "Title");
  page.text = page.find(root, "Text");
  page.save = root.walk().filter((n) => n.tag === "button").pop();
  page.box = root.walk().find((n) => n.className === "doc-newer");
  assert.equal(page.view.firstChild, root);
  return page;
}
const saves = (page) => page.calls.filter((c) => c.method === "POST").map((c) => c.body);
const gets = (page) => page.calls.filter((c) => c.method === "GET").length;

const tests = {
  async anUntouchedEditorTakesTheNewText() {
    const page = await edit(await open());
    page.find(page.ui.draft.root, "What changed").value = "my summary";
    page.server.doc = doc({ rev: 2, title: "Plan B", body: "two\n", updated_by: "W2" });
    await page.load();
    assert.equal(page.text.value, "two");
    assert.equal(page.title.value, "Plan B");
    assert.equal(page.box.hidden, true);
    assert.equal(page.save.disabled, false);
    assert.equal(page.find(page.ui.draft.root, "What changed").value, "my summary");
    page.text.value = "two and mine";
    await page.save.click();
    assert.equal(saves(page)[0].base_rev, 2); // based on the revision that is on screen
    assert.equal(page.server.doc.body, "two and mine\n");
  },
  async typedTextIsKeptAndTheNewerVersionIsShownBesideIt() {
    for (const field of ["text", "title"]) {
      const page = await edit(await open());
      page[field].value = "mine";
      page.server.doc = doc({ rev: 2, title: "Plan B", body: "two\n", updated_by: "W2" });
      await page.load();
      assert.equal(page[field].value, "mine");
      assert.equal(page.box.hidden, false);
      assert.match(page.box.textContent, /W2 saved revision 2 while you were writing/);
      assert.equal(page.find(page.box, "Newer version").value, "two\n");
      assert.equal(page.save.disabled, true); // until the user says which one to keep
      const box = page.box.kids[0];
      await page.load();
      assert.equal(page.box.kids[0], box); // the same revision again repaints nothing
      await page.find(page.box, "Keep mine").click();
      assert.equal(page[field].value, "mine");
      assert.equal(page.box.hidden, true);
      await page.save.click();
      assert.equal(saves(page)[0].base_rev, 2);
    }
  },
  async theNewerVersionReplacesTypedTextOnlyAfterAYes() {
    const page = await edit(await open());
    page.text.value = "mine";
    page.server.doc = doc({ rev: 2, body: "two\n" });
    await page.load();
    for (const [answer, want] of [["Cancel", "mine"], ["Use the newer version", "two"]]) {
      const asked = page.find(page.box, "Use the newer version").click();
      await page.find(page.document.querySelector("#modal"), answer).click();
      await asked;
      assert.equal(page.text.value, want);
    }
    assert.equal(page.box.hidden, true);
  },
  async aRefusedSaveKeepsTheTextAndShowsWhatIsThere() {
    const page = await edit(await open());
    page.text.value = "mine";
    page.server.doc = doc({ rev: 2, body: "two\n" });
    await page.save.click(); // nobody told this page about revision 2
    assert.equal(page.text.value, "mine");
    assert.equal(page.box.hidden, false);
    assert.equal(page.server.doc.body, "two\n");
  },
  async aSaveThatFailsForAnotherReasonCanBeRepeated() {
    const page = await edit(await open());
    page.text.value = "mine";
    page.server.refuse = { status: 500, error: "internal" };
    await page.save.click();
    assert.deepEqual([page.text.value, page.box.hidden, page.save.disabled], ["mine", true, false]);
    assert.deepEqual(page.toasts(), ["internal"]);
  },
  async aRefreshDuringASaveDoesNotReportTheUsersOwnRevision() {
    const page = await edit(await open());
    page.text.value = "mine";
    let release;
    page.server.hold = new Promise((r) => (release = r));
    const saving = page.save.click();
    page.server.doc = doc({ rev: 2, body: "mine\n", updated_by: "OWNER" }); // stored, the answer is on its way
    await page.load();
    assert.equal(page.box.hidden, true);
    page.server.doc = doc();
    release();
    await saving;
  },
  async aDocDeletedWhileWritingIsCreatedAgainFromTheText() {
    const page = await edit(await open());
    page.text.value = "mine";
    page.server.doc = null;
    await page.load();
    assert.equal(page.text.value, "mine");
    assert.match(page.box.textContent, /This doc was deleted/);
    const asked = gets(page);
    await page.load();
    await page.load();
    assert.equal(gets(page), asked, "a doc that is gone is not asked for again on every event");
    await page.save.click();
    const [body] = saves(page);
    assert.equal(body.base_rev, undefined);
    assert.deepEqual([body.kind, body.title, body.body], ["decision", "Plan", "mine"]);
    assert.equal(page.server.doc.body, "mine\n");
    assert.equal(page.ui.draft, null);
  },
  async aSaveAfterADeletionNobodyAnnouncedKeepsTheText() {
    const page = await edit(await open());
    page.text.value = "mine";
    page.server.doc = null;
    await page.save.click();
    assert.equal(page.text.value, "mine");
    assert.equal(page.save.textContent, "Save as a new doc");
    page.server.doc = doc({ created_at: 200, body: "theirs\n" }); // and somebody else is faster
    await page.save.click();
    assert.equal(page.text.value, "mine");
    assert.equal(page.server.doc.body, "theirs\n");
    assert.equal(page.find(page.box, "Newer version").value, "theirs\n");
  },
  async theLastCopyOfADeletedDocIsUnsavedText() {
    const page = await edit(await open());
    page.server.doc = null;
    await page.load();
    assert.equal(page.ui.draft.dirty(), true); // Cancel and closing the tab ask first
  },
  async aDocCreatedAgainAtTheSameRevisionIsAnotherVersion() {
    const page = await edit(await open());
    page.text.value = "mine";
    page.server.doc = doc({ created_at: 200, body: "theirs\n" });
    await page.load();
    assert.equal(page.box.hidden, false);
    assert.equal(page.text.value, "mine");
  },
  async aDeletedDocLeavesACalmPage() {
    const page = await open();
    page.server.doc = null;
    await page.load();
    assert.match(page.view.textContent, /This doc is gone/);
    assert.match(page.view.textContent, /“Plan” was deleted/);
    assert.equal(page.find(page.view, "Edit"), undefined);
    const asked = gets(page);
    await page.load();
    assert.equal(gets(page), asked);
    await page.find(page.view, "Docs").click(); // and the way back works
    await page.settle();
    assert.equal(page.calls.at(-1).path, "/api/docs?board=b&limit=50&status=active");
    assert.match(page.view.textContent, /No docs yet/);
  },
  async aFailedRefreshKeepsThePageAndTriesAgain() {
    const page = await open();
    const was = page.server.doc;
    page.server = Object.defineProperty(page.server, "doc", { get: () => { throw { status: 500, error: "internal" }; }, set() {}, configurable: true });
    await page.load();
    assert.ok(page.find(page.view, "Edit"));
    Object.defineProperty(page.server, "doc", { value: { ...was, title: "Back" }, writable: true });
    await page.load();
    assert.match(page.view.textContent, /Back/);
  },
  async onlyAnAdminDeletesAndOnlyAfterAYes() {
    assert.equal((await open({ my_role: "viewer" })).view.walk().some((n) => n.textContent === "Delete"), false);
    const page = await open();
    const modal = page.document.querySelector("#modal");
    let done = page.find(page.view, "Delete").click();
    assert.match(modal.textContent, /its text and its whole history\. This cannot be undone/);
    await page.find(modal, "Cancel").click();
    await done;
    assert.ok(page.server.doc);
    done = page.find(page.view, "Delete").click();
    await page.find(modal, "Delete doc").click();
    await done;
    await page.settle();
    const call = page.calls.find((c) => c.method === "DELETE");
    assert.deepEqual([call.path, call.body], ["/api/docs/plan", { board: "b" }]);
    assert.equal(page.run("state").doc, null);
    assert.match(page.view.textContent, /No docs yet/);
  },
  async aRefusedDeletionSaysWhyAndStays() {
    const page = await open();
    page.server.refuse = { status: 400, error: "doc 'old' names it as its replacement" };
    const done = page.find(page.view, "Delete").click();
    await page.find(page.document.querySelector("#modal"), "Delete doc").click();
    await done;
    assert.deepEqual(page.toasts(), ["doc 'old' names it as its replacement"]);
    assert.ok(page.find(page.view, "Edit"));
  },
  async deletingADocKeepsUnsavedTextOfIt() {
    for (const [typed, left] of [["mine", true], ["one", false]]) {
      const page = await edit(await open());
      page.text.value = typed;
      page.run("goDocs('plan')"); // away from the editor, the draft stays
      await page.settle();
      const done = page.find(page.view, "Delete").click();
      await page.find(page.document.querySelector("#modal"), "Delete doc").click();
      await done;
      assert.equal(!!page.ui.draft, left);
    }
  },
  async theListSaysWhenMoreMatchAndShowsThem() {
    const page = await open();
    const rows = (n) => Array.from({ length: n }, (_, i) => doc({ slug: "d" + i }));
    page.server.list = { docs: rows(50), total: 120 };
    page.run("showDocsList()");
    await page.settle();
    assert.match(page.view.textContent, /Showing 50 of 120/);
    page.server.list = { docs: rows(100), total: 120 };
    await page.find(page.view, "Show more").click();
    await page.settle();
    assert.match(page.calls.at(-1).path, /limit=100\b/);
    assert.match(page.view.textContent, /Showing 100 of 120/);
    page.server.list = { docs: rows(120), total: 120 };
    await page.find(page.view, "Show more").click();
    await page.settle();
    assert.doesNotMatch(page.view.textContent, /Showing/);
    page.server.list = { docs: rows(500), total: 700 };
    await page.load();
    assert.match(page.view.textContent, /Showing 500 of 700: search to find the others/);
    assert.equal(page.find(page.view, "Show more"), undefined);
  },
  async onlyActiveDocsAndTheCurrentOneCanReplaceADoc() {
    const page = await open({ status: "superseded", superseded_by: "archived-one" });
    page.server.list = { docs: [doc(), doc({ slug: "new", title: "New" })], total: 2 };
    await page.find(page.view, "Properties").click();
    await page.settle();
    assert.equal(page.calls.at(-1).path, "/api/docs?board=b&limit=500"); // the server leaves out what is not active
    const modal = page.document.querySelector("#modal");
    const by = modal.walk().filter((n) => n.tag === "select")[2];
    assert.deepEqual(by.kids.map((o) => o.value), ["archived-one", "new"]);
    assert.equal(by.value, "archived-one");
  },
};
runTests(tests);

// Smart create in the New task dialog (static/app-assist.js): what it sends, what it fills in, undo, stop, and the images
// that are only marks in the text. Run by tests/test_web_assist.py.
"use strict";
const assert = require("assert").strict;
const { loadPage, runTests } = require("./ui_stub.js");

class FakeFile {
  constructor(name) {
    Object.assign(this, { name, type: "image/png", size: 3 });
  }
  async arrayBuffer() {
    return Uint8Array.from([1, 2, 3]).buffer;
  }
}
const ANSWER = { title: "Fix the upload", description: "## What happens\nIt hangs.", type: "bug" };

// `s3`: image storage is on. The dialog is stood in for by its three controls.
function open(api, { s3 = true, on = true, images = 4 } = {}) {
  const fetchApi = async (method, path, body) => api(method, path, body);
  const page = loadPage(["app-base.js", "mdfield.js", "app-assist.js"], fetchApi, { AbortController, btoa, Uint8Array, fk: (key, node) => node, File: FakeFile });
  page.run(`meta = { s3: { enabled: ${s3}, upload_max_bytes: 2097152 }, llm: { enabled: ${on}, images_max: ${images} } };
    var title = el("input", {}), typeSel = el("select", {}), busy = [];
    typeSel.options = [{ value: "task" }, { value: "bug" }]; typeSel.value = "task";
    var descField = mdField({ staged: ${s3} });
    descField.textarea.setRangeText = function (t, a, b) { this.value = this.value.slice(0, a) + t + this.value.slice(b); this.selectionStart = this.selectionEnd = a + t.length; };
    var ai = smartCreate({ title, descField, typeSel, board: () => "acme", onBusy: (v) => busy.push(v) });`);
  return {
    page,
    ai: page.run("ai"),
    get title() { return page.run("title"); },
    get desc() { return page.run("descField"); },
    get type() { return page.run("typeSel"); },
    busy: () => page.run("busy"),
    press: (label) => page.find(page.run("ai.root"), label).click(),
    note: () => page.run("ai.root").walk().filter((n) => n.tag === "p").map((n) => n.textContent).join(""),
  };
}
const files = (...names) => names.map((n) => new FakeFile(n));

runTests({
  async withoutAModelThereIsNothing() {
    assert.equal(open(async () => ANSWER, { on: false }).ai, null);
  },
  async aDraftFillsTheFormAndUndoPutsItBack() {
    const ui = open(async () => ANSWER);
    ui.title.value = "lỗi upload";
    ui.desc.setValue("mạng chậm");
    await ui.press("Write with AI");
    const { path, body } = ui.page.calls[0];
    assert.equal(path, "/api/assist");
    assert.deepEqual({ ...body }, { action: "draft", board: "acme", title: "lỗi upload", description: "mạng chậm", images: [], types: ["task", "bug"] });
    assert.deepEqual([ui.title.value, ui.desc.value(), ui.type.value], [ANSWER.title, ANSWER.description, "bug"]);
    assert.match(ui.note(), /check it before you create/);
    assert.deepEqual([...ui.busy()], [true, false]);
    await ui.press("Undo");
    assert.deepEqual([ui.title.value, ui.desc.value(), ui.type.value], ["lỗi upload", "mạng chậm", "task"]);
  },
  async anEmptyFormAsksForWordsInsteadOfCalling() {
    const ui = open(async () => ANSWER);
    await ui.press("Write with AI");
    await ui.press("Translate to English");
    assert.equal(ui.page.calls.length, 0);
    assert.match(ui.note(), /Write a few words/);
  },
  async anErrorChangesNothingAndUnlocks() {
    const ui = open(async () => {
      throw { status: 502, error: "The AI service cannot be reached" };
    });
    ui.title.value = "x";
    await ui.press("Write with AI");
    assert.deepEqual([ui.title.value, ui.desc.value(), ui.title.readOnly, ui.ai.busy()], ["x", "", false, false]);
    assert.match(ui.page.toasts().join(), /cannot be reached/);
  },
  async theFormIsLockedWhileItWritesAndStopLeavesItAlone() {
    let finish;
    const ui = open(() => new Promise((_, reject) => (finish = reject)));
    ui.title.value = "x";
    const run = ui.press("Write with AI");
    await ui.page.settle();
    assert.deepEqual([ui.title.readOnly, ui.ai.busy()], [true, true]);
    ui.press("Stop");
    finish(new Error("aborted")); // what fetch does with an aborted signal
    await run;
    assert.match(ui.note(), /Stopped/);
    assert.deepEqual([ui.title.value, ui.ai.busy(), ui.page.toasts()], ["x", false, []]);
  },
  async stagedImagesAreReadAndTheirMarksSurvive() {
    const ui = open(async (m, p, body) => ({ ...ANSWER, description: `It hangs, see\n${body.description.match(/\[\[image-\d\]\]/)[0]}\nend` }));
    ui.desc.addImages(files("a.png", "b.png"));
    ui.title.value = "x";
    await ui.press("Write with AI");
    const sent = ui.page.calls[0].body;
    assert.deepEqual([...sent.images], ["AQID", "AQID"]);
    assert.doesNotMatch(sent.description, /staged-/);
    // the first where the model left it, the second, which it lost, at the end
    assert.match(ui.desc.value(), /see\n!\[uploading a\.png…\]\(staged-1\)\nend\n\n!\[uploading b\.png…\]\(staged-2\)$/);
    assert.equal(ui.desc.stagedFiles().length, 2);
  },
  async imagesGoInTheOrderOfTheirMarks() {
    const ui = open(async () => ANSWER);
    const one = files("actual.png")[0], two = files("expected.png")[0];
    one.arrayBuffer = async () => Uint8Array.from([1]).buffer;
    two.arrayBuffer = async () => Uint8Array.from([2]).buffer;
    ui.desc.addImages([one]);
    ui.desc.textarea.selectionStart = ui.desc.textarea.selectionEnd = 0; // the second goes above the first
    ui.desc.addImages([two]);
    await ui.press("Write with AI");
    assert.match(ui.page.calls[0].body.description, /^\[\[image-1\]\]\n+\[\[image-2\]\]/);
    assert.deepEqual([...ui.page.calls[0].body.images], [btoa("\x02"), btoa("\x01")]);
  },
  async anAttachedImageAloneIsNoText() {
    for (const [button, images] of [["Translate to English", 4], ["Write with AI", 0]]) {
      const ui = open(async () => ANSWER, { images });
      ui.desc.addImages(files("a.png"));
      await ui.press(button);
      assert.equal(ui.page.calls.length, 0, button);
      assert.match(ui.note(), /Write a few words/);
    }
  },
  async anImageWhoseMarkWasDeletedIsNotSent() {
    const ui = open(async () => ANSWER);
    ui.desc.addImages(files("a.png"));
    ui.desc.setValue("only words");
    await ui.press("Write with AI");
    assert.equal(ui.page.calls[0].body.images.length, 0);
  },
  async formatLaysOutTheDescriptionOnly() {
    const ui = open(async () => ({ title: "", description: "- mạng chậm\n- bị treo", type: "" }));
    ui.title.value = "lỗi upload";
    await ui.press("Format Markdown");
    assert.equal(ui.page.calls.length, 0, "there is no description to format");
    assert.match(ui.note(), /Write a description first/);
    ui.desc.setValue("mạng chậm, bị treo");
    ui.desc.addImages(files("a.png"));
    await ui.press("Format Markdown");
    const { body } = ui.page.calls[0];
    assert.deepEqual([body.action, body.images.length], ["format", 0]);
    assert.deepEqual([ui.title.value, ui.type.value], ["lỗi upload", "task"]);
    assert.match(ui.desc.value(), /^- mạng chậm\n- bị treo\n\n!\[uploading a\.png…\]/);
    assert.match(ui.note(), /Formatted by AI/);
    await ui.press("Undo");
    assert.match(ui.desc.value(), /mạng chậm, bị treo/);
  },
  async translateSendsNoImages() {
    const ui = open(async () => ({ title: "", description: "slow network", type: "" }));
    ui.title.value = "giữ nguyên";
    ui.desc.setValue("mạng chậm");
    ui.desc.addImages(files("a.png"));
    await ui.press("Translate to English");
    assert.equal(ui.page.calls[0].body.images.length, 0);
    assert.deepEqual([ui.title.value, ui.type.value], ["giữ nguyên", "task"], "an empty title or type changes nothing");
    assert.match(ui.desc.value(), /^slow network\n\n!\[uploading a\.png…\]/);
  },
  async withoutImageStorageAPastedImageIsReadButNotAttached() {
    const ui = open(async () => ANSWER, { s3: false });
    const paste = { type: "paste", clipboardData: { files: files("shot.png") }, prevented: false, preventDefault() { this.prevented = true; } };
    ui.desc.textarea.dispatchEvent(paste);
    assert.equal(paste.prevented, true);
    assert.match(ui.note(), /not attached/);
    await ui.press("Write with AI");
    assert.equal(ui.page.calls[0].body.images.length, 1);
    assert.equal(ui.desc.value(), ANSWER.description);
    await ui.press("Remove shot.png");
    ui.title.value = "x";
    await ui.press("Write with AI");
    assert.equal(ui.page.calls[1].body.images.length, 0);
  },
  async aModelThatReadsTextOnlyGetsNoImages() {
    const ui = open(async () => ANSWER, { images: 0 });
    assert.equal(ui.page.find(ui.ai.root, "Read image"), undefined);
    ui.title.value = "x";
    ui.desc.addImages(files("a.png"));
    await ui.press("Write with AI");
    assert.equal(ui.page.calls[0].body.images.length, 0);
    assert.match(ui.desc.value(), /staged-1/, "it stays attached to the task");
  },
  async tooManyImagesAreRefusedHere() {
    const ui = open(async () => ANSWER);
    ui.desc.addImages(files("1", "2", "3", "4", "5"));
    await ui.press("Write with AI");
    assert.equal(ui.page.calls.length, 0);
    assert.match(ui.note(), /at most 4 images/);
  },
});

"use strict";
/* Smart create, in the New task dialog: a model writes the task from rough notes in any language and from images, or
   translates it into English, or lays it out as Markdown. It fills in the form and creates nothing: the person reads it, can undo it, and sends it.
   Backend: POST /api/assist (server/routes/assist.py). Shown only when the server has a model configured.
   Loaded before app.js, which opens the dialog. */

// action -> what the note says while it runs, and afterwards
const ASSIST_SAYS = { draft: ["Writing…", "Written"], translate: ["Translating…", "Translated"], format: ["Formatting…", "Formatted"] };

const smartCreateOn = () => !!(meta && meta.llm && meta.llm.enabled);

// A staged image is a mark in the text that names a file only this page has. The model sees a token in its place, and
// the marks come back afterwards; one it lost goes to the end, so no image is dropped without a word.
function hideMarks(text) {
  const marks = [];
  const out = text.replace(STAGED_RE, (mark) => `[[image-${marks.push(mark)}]]`);
  // the staged numbers in the order of the text: [[image-1]] is the first image that is sent
  const order = marks.map((mark) => +mark.match(/\(staged-(\d+)\)$/)[1]);
  return { text: out, order, words: out.replace(/\[\[image-\d+\]\]/g, "").trim(), restore: (answer) => marks.reduce((acc, mark, i) => (acc.includes(`[[image-${i + 1}]]`) ? acc.replace(`[[image-${i + 1}]]`, () => mark) : `${acc}\n\n${mark}`), answer).trim() };
}

// The images as base64, small enough together for one request (base64 adds a third).
async function assistImages(files) {
  const each = Math.floor((meta.s3.upload_max_bytes * 0.7) / Math.max(1, files.length));
  return Promise.all(
    files.map(async (file) => {
      const blob = UPLOAD_TYPES.includes(file.type) && file.size <= each ? file : await shrinkImage(file, each);
      const bytes = new Uint8Array(await blob.arrayBuffer());
      let raw = "";
      for (let i = 0; i < bytes.length; i += 32768) raw += String.fromCharCode(...bytes.subarray(i, i + 32768));
      return btoa(raw);
    })
  );
}

/* The block under the description. `title`, `typeSel` are the dialog's controls, `descField` its markdown field,
   `board()` the chosen board; `onBusy(on)` keeps the dialog from being sent while the model writes.
   -> {root, busy()}, or null when the server has no model. */
function smartCreate({ title, descField, typeSel, board, onBusy }) {
  if (!smartCreateOn()) return null;
  const max = meta.llm.images_max; // 0: the model reads text only
  const HINT = `Write a few words in any language${max ? ", or add a screenshot" : ""}. You get a clear task in English to check.`;
  const only = []; // images the model reads that are not attached: this server stores none
  let running = null; // the AbortController of the request
  const note = el("p", { role: "status" });
  const files = el("div", { class: "ai-row", hidden: true });

  const say = (...parts) => note.replaceChildren(...parts);
  const paintFiles = () => {
    files.hidden = !only.length;
    files.replaceChildren(
      ...only.map((f) =>
        el("span", { class: "ai-file", title: "Read by the AI, not attached to the task" }, icon("image", "sm"), el("span", { text: f.name || "image" }), el("button", { class: "icon-btn", type: "button", "aria-label": `Remove ${f.name || "image"}`, onclick: () => (only.splice(only.indexOf(f), 1), paintFiles()) }, icon("x", "sm")))
      )
    );
  };

  async function run(action) {
    const before = { title: title.value, text: descField.value(), type: typeSel.value };
    const hidden = hideMarks(before.text);
    const attached = new Map(descField.stagedFiles());
    const images = action === "draft" && max ? [...hidden.order.map((n) => attached.get(n)).filter(Boolean), ...only] : [];
    if (action === "format" && !hidden.words) {
      say("Write a description first.");
      return descField.textarea.focus();
    }
    if (!before.title.trim() && !hidden.words && !images.length) {
      say(max ? "Write a few words or add an image first." : "Write a few words first.");
      return title.focus();
    }
    if (images.length > max) return say(`The AI reads at most ${max} images: remove some first.`);
    running = new AbortController();
    const mine = running;
    lock(true);
    say(el("span", { class: "ai-spin", "aria-hidden": "true" }), images.length ? "Reading the image and writing: this can take half a minute…" : ASSIST_SAYS[action][0], fk("ai-stop", el("button", { class: "linkish", type: "button", text: "Stop", onclick: () => mine.abort() })));
    try {
      const body = { action, board: board(), title: before.title, description: hidden.text, images: await assistImages(images), types: [...typeSel.options].map((o) => o.value) };
      const out = await api("/api/assist", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body), signal: mine.signal });
      if (out.title) title.value = out.title;
      descField.setValue(hidden.restore(out.description || ""));
      if (out.type) typeSel.value = out.type;
      const undo = el("button", { class: "linkish", type: "button", text: "Undo" });
      undo.addEventListener("click", () => {
        title.value = before.title;
        descField.setValue(before.text);
        typeSel.value = before.type;
        say(HINT);
      });
      say(icon("check", "sm"), `${ASSIST_SAYS[action][1]} by AI: check it before you create the task.`, undo);
    } catch (e) {
      if (mine.signal.aborted) say("Stopped. Nothing was changed.");
      else {
        say(HINT);
        fail(e);
      }
    } finally {
      running = null;
      lock(false);
    }
  }

  const button = (ic, text, tip, onclick, cls = "btn btn-sm") => el("button", { class: cls, type: "button", title: tip, onclick }, icon(ic, "sm"), text);
  const picker = el("input", { type: "file", accept: UPLOAD_TYPES.join(","), multiple: true, hidden: true, "aria-label": "Images for the AI to read" });
  const take = (list) => {
    if (canUpload()) descField.addImages(list); // attached to the task as well
    else only.push(...list);
    paintFiles();
  };
  picker.addEventListener("change", () => {
    const list = imageFiles(picker);
    picker.value = "";
    if (!list.length) return;
    take(list);
    run("draft");
  });
  // without image storage the editor ignores pasted images: the model can still read them
  descField.textarea.addEventListener("paste", (e) => {
    const list = canUpload() || running || !max ? [] : imageFiles(e.clipboardData);
    if (!list.length) return;
    e.preventDefault();
    take(list);
    say("The AI will read this image. It is not attached to the task: this server has no image storage.");
  });

  const buttons = [
    button("sparkles", "Write with AI", "Turn the title, notes and images into a clear task in English", () => run("draft"), "btn btn-sm btn-primary"),
    max ? button("image", "Read image", "Write the task from a screenshot", () => picker.click()) : null,
    button("translate", "Translate to English", "Translate the title and description, and change nothing else", () => run("translate")),
    button("list", "Format Markdown", "Lay the description out as Markdown, and keep its words and language", () => run("format")),
  ].filter(Boolean);
  function lock(on) {
    for (const b of buttons) b.disabled = on;
    title.readOnly = descField.textarea.readOnly = on; // what is typed meanwhile would be overwritten
    onBusy(on);
  }
  say(HINT);
  const root = el(
    "section",
    { class: "ai", "aria-label": "Smart create", title: "Your text and images are sent to the AI service this server uses" },
    el("div", { class: "ai-row" }, el("span", { class: "ai-name" }, icon("sparkles", "sm"), "Smart create"), buttons, picker),
    files,
    note
  );
  return { root, busy: () => !!running };
}

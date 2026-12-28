"use strict";
/* Shared markdown editor field: a textarea with Write/Preview tabs, a formatting toolbar,
   keyboard shortcuts (Cmd/Ctrl+B/I/K/E) and image paste/drop/pick. Images upload live when
   the task exists (opts.uploader); before it does (the create modal) they stage locally and
   flushStaged() uploads them once /api/add answers. Loaded after app-base.js: helpers here
   are function bodies, so later files (drawer, app.js) can use them. */

// ---------------------------------------------------------------- image upload
const UPLOAD_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
const canUpload = () => !!(meta && meta.s3 && meta.s3.enabled);
const imageFiles = (dt) => (dt && dt.files ? [...dt.files].filter((f) => f.type.startsWith("image/")) : []);

// Re-encode as JPEG, scaling down, until the image fits the server's upload cap.
async function shrinkImage(file, maxBytes) {
  const bmp = await createImageBitmap(file);
  let scale = Math.min(1, 2560 / Math.max(bmp.width, bmp.height));
  for (let i = 0; i < 8; i++) {
    const c = document.createElement("canvas");
    c.width = Math.max(1, Math.round(bmp.width * scale));
    c.height = Math.max(1, Math.round(bmp.height * scale));
    c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
    const blob = await new Promise((done) => c.toBlob(done, "image/jpeg", 0.85));
    if (blob && blob.size <= maxBytes) return blob;
    scale *= 0.75;
  }
  throw new Error("Image is too large to upload");
}

async function uploadImage(taskId, file) {
  const max = (meta && meta.s3 && meta.s3.upload_max_bytes) || 2097152;
  const blob = UPLOAD_TYPES.includes(file.type) && file.size <= max ? file : await shrinkImage(file, max);
  const r = await api("/api/s3-upload?card=" + encodeURIComponent(taskId), { method: "POST", headers: { "Content-Type": blob.type }, body: blob });
  return r.markdown;
}

function autosize(ta, max) {
  const fit = () => {
    ta.style.height = "auto";
    ta.style.height = Math.min(ta.scrollHeight + 2, max || 10000) + "px";
  };
  ta.addEventListener("input", fit);
  requestAnimationFrame(fit);
}

// ---------------------------------------------------------------- formatting
// Wrap the selection in before/after; a second invocation unwraps it, whether the markers are inside
// the selection or (as right after a wrap, which leaves the text between them selected) around it.
function mdSurround(ta, before, after, placeholder) {
  const s = ta.selectionStart ?? ta.value.length;
  const e = ta.selectionEnd ?? s;
  const sel = ta.value.slice(s, e);
  const inside = sel.length >= before.length + after.length && sel.startsWith(before) && sel.endsWith(after);
  const outside = ta.value.slice(s - before.length, s) === before && ta.value.slice(e, e + after.length) === after;
  if (inside || outside) {
    const from = inside ? s : s - before.length;
    const inner = inside ? sel.slice(before.length, sel.length - after.length) : sel;
    ta.setRangeText(inner, from, outside ? e + after.length : e, "end");
    ta.selectionStart = from;
    ta.selectionEnd = from + inner.length;
  } else {
    const text = sel || placeholder || "";
    ta.setRangeText(before + text + after, s, e, "end");
    ta.selectionStart = s + before.length;
    ta.selectionEnd = s + before.length + text.length;
  }
  ta.dispatchEvent(new Event("input"));
  ta.focus();
}

// Prefix every line in the selection (toggle: a fully prefixed block loses the prefix).
function mdPrefixLines(ta, prefix) {
  const s = ta.selectionStart ?? 0;
  const e = ta.selectionEnd ?? s;
  const start = ta.value.lastIndexOf("\n", Math.max(0, s - 1)) + 1;
  let end = ta.value.indexOf("\n", e);
  if (end === -1) end = ta.value.length;
  const lines = ta.value.slice(start, end).split("\n");
  const nonEmpty = lines.filter((l) => l.trim());
  const strip = nonEmpty.length > 0 && nonEmpty.every((l) => l.startsWith(prefix));
  const next = lines.map((l) => (!l.trim() ? l : strip ? l.slice(prefix.length) : prefix + l)).join("\n");
  ta.setRangeText(next, start, end, "end");
  ta.selectionStart = start;
  ta.selectionEnd = start + next.length;
  ta.dispatchEvent(new Event("input"));
  ta.focus();
}

// [selected text](url) — a URL selection becomes the target, anything else the label.
function mdLink(ta) {
  const s = ta.selectionStart ?? ta.value.length;
  const e = ta.selectionEnd ?? s;
  const sel = ta.value.slice(s, e);
  if (/^https?:\/\/\S+$/.test(sel)) {
    const out = "[text](" + sel + ")";
    ta.setRangeText(out, s, e, "end");
    ta.selectionStart = s + 1;
    ta.selectionEnd = s + 5;
  } else {
    const text = sel || "text";
    const out = "[" + text + "]()";
    ta.setRangeText(out, s, e, "end");
    ta.selectionStart = ta.selectionEnd = s + text.length + 3;
  }
  ta.dispatchEvent(new Event("input"));
  ta.focus();
}

const STAGED_RE = /!\[uploading [^\]]*…\]\(staged-(\d+)\)/g;

/* The editor. opts:
     placeholder, value, label, cls, rows, maxHeight (px, autosize cap)
     uploader: async (file) => markdown — live image uploads (task exists)
     staged: allow staging images when no uploader is wired (create modal)
     onUploadsDone: runs when the last pending live upload finishes
   The root element is field.root; the textarea is field.textarea (listeners go there). */
function mdField(opts) {
  opts = opts || {};
  const ta = el("textarea", {
    class: "mdf-in" + (opts.cls ? " " + opts.cls : ""),
    "aria-label": opts.label || "Markdown text",
    placeholder: opts.placeholder || "",
    rows: opts.rows || 4,
  });
  if (opts.value) ta.value = opts.value;

  // ---- write/preview tabs
  const viewWrap = el("div", { hidden: true });
  const writeTab = el("button", { class: "mdf-tab on", type: "button", text: "Write" });
  const viewTab = el("button", { class: "mdf-tab", type: "button", text: "Preview" });
  const setMode = (mode) => {
    const writing = mode === "write";
    writeTab.classList.toggle("on", writing);
    viewTab.classList.toggle("on", !writing);
    ta.hidden = !writing;
    viewWrap.hidden = writing;
    if (!writing) viewWrap.replaceChildren(md(ta.value || "", "mdf-view"));
    else {
      ta.dispatchEvent(new Event("input")); // re-fit autosize: a hidden textarea measured 2px
      ta.focus();
    }
  };
  writeTab.addEventListener("click", () => setMode("write"));
  viewTab.addEventListener("click", () => setMode("preview"));

  // ---- toolbar
  const tool = (iconName, label, fn, keys) => {
    const b = el("button", { class: "mdf-btn", type: "button", title: label + (keys ? ` (${keys})` : ""), "aria-label": label }, icon(iconName, "sm"));
    b.addEventListener("mousedown", (e) => e.preventDefault()); // keep the textarea focused
    b.addEventListener("click", fn);
    return b;
  };
  const stagedFiles = new Map(); // n -> File
  let stagedSeq = 0;
  let pending = 0;

  const insertAtCursor = (mark) => {
    const at = ta.selectionStart ?? ta.value.length;
    const lead = at > 0 && ta.value[at - 1] !== "\n" ? "\n" : "";
    ta.setRangeText(lead + mark + "\n", at, ta.selectionEnd ?? at, "end");
    ta.dispatchEvent(new Event("input"));
  };

  const addLive = async (files) => {
    for (const f of files) {
      const mark = `![uploading ${(f.name || "image").replace(/[\[\]()]/g, "")}…]()`;
      insertAtCursor(mark);
      pending++;
      try {
        ta.value = ta.value.replace(mark, await opts.uploader(f));
        toast("Image added");
      } catch (err) {
        ta.value = ta.value.replace(mark + "\n", "").replace(mark, "");
        fail(err);
      } finally {
        pending--;
        ta.dispatchEvent(new Event("input"));
        if (!pending && opts.onUploadsDone) opts.onUploadsDone();
      }
    }
  };

  const addStaged = (files) => {
    for (const f of files) {
      const n = ++stagedSeq;
      stagedFiles.set(n, f);
      insertAtCursor(`![uploading ${(f.name || "image").replace(/[\[\]()]/g, "")}…](staged-${n})`);
    }
    toast(files.length === 1 ? "Image attached — it uploads when the task is created" : `${files.length} images attached — they upload when the task is created`);
  };

  const imagesEnabled = () => (opts.uploader ? canUpload() : !!opts.staged);
  const addImages = (files) => {
    if (!files.length) return;
    if (opts.uploader) addLive(files);
    else if (opts.staged) addStaged(files);
  };

  ta.addEventListener("paste", (e) => {
    const files = imageFiles(e.clipboardData);
    if (files.length && imagesEnabled()) {
      e.preventDefault();
      addImages(files);
    }
  });
  ta.addEventListener("dragover", (e) => {
    if (imagesEnabled() && e.dataTransfer && [...e.dataTransfer.items].some((i) => i.kind === "file")) e.preventDefault();
  });
  ta.addEventListener("drop", (e) => {
    const files = imageFiles(e.dataTransfer);
    if (files.length && imagesEnabled()) {
      e.preventDefault();
      ta.focus();
      addImages(files);
    }
  });

  const picker = el("input", { type: "file", accept: UPLOAD_TYPES.join(","), multiple: true, hidden: true });
  picker.addEventListener("change", () => {
    if (picker.files.length) addImages([...picker.files]);
    picker.value = "";
  });

  const bar = el(
    "div",
    { class: "mdf-bar" },
    tool("bold", "Bold", () => mdSurround(ta, "**", "**", "bold"), "⌘B"),
    tool("italic", "Italic", () => mdSurround(ta, "*", "*", "italic"), "⌘I"),
    tool("code", "Code", () => mdSurround(ta, "`", "`", "code"), "⌘E"),
    tool("link", "Link", () => mdLink(ta), "⌘K"),
    el("span", { class: "mdf-sep" }),
    tool("heading", "Heading", () => mdPrefixLines(ta, "# ")),
    tool("list", "List", () => mdPrefixLines(ta, "- ")),
    tool("quote", "Quote", () => mdPrefixLines(ta, "> ")),
    imagesEnabled() ? tool("image", "Image", () => picker.click()) : null,
    el("span", { class: "spacer" }),
    writeTab,
    viewTab
  );

  ta.addEventListener("keydown", (e) => {
    if (!(e.metaKey || e.ctrlKey)) return;
    const k = e.key.toLowerCase();
    if (k === "b") {
      e.preventDefault();
      mdSurround(ta, "**", "**", "bold");
    } else if (k === "i") {
      e.preventDefault();
      mdSurround(ta, "*", "*", "italic");
    } else if (k === "k") {
      e.preventDefault();
      mdLink(ta);
    } else if (k === "e") {
      e.preventDefault();
      mdSurround(ta, "`", "`", "code");
    }
  });

  autosize(ta, opts.maxHeight);

  const root = el("div", { class: "mdf" }, bar, ta, viewWrap, picker);
  return {
    root,
    textarea: ta,
    value: () => ta.value,
    setValue: (v) => {
      ta.value = v;
      ta.dispatchEvent(new Event("input"));
    },
    focus: () => ta.focus(),
    setMode,
    busy: () => pending > 0,
    stagedCount: () => stagedFiles.size,
    // The staged images whose mark is still in the text, as [number, File].
    stagedFiles: () => [...stagedFiles].filter(([n]) => ta.value.includes(`(staged-${n})`)),
    addImages,
    // Text with every staged-image mark removed (what /api/add can safely store).
    clean: () => ta.value.replace(STAGED_RE, "").replace(/\n{3,}/g, "\n\n").trim(),
    /* Upload every staged file through uploader(file), swapping each mark for the real
       markdown. Returns {text, failed}; with nothing staged text is the current value. */
    flushStaged: async (uploader) => {
      let text = ta.value;
      let failed = 0;
      for (const [n, file] of stagedFiles) {
        const mark = new RegExp(`!\\[uploading [^\\]]*…\\]\\(staged-${n}\\)`);
        if (!mark.test(text)) {
          stagedFiles.delete(n); // the user deleted the placeholder
          continue;
        }
        try {
          text = text.replace(mark, await uploader(file));
        } catch {
          failed++; // the mark goes: a description must never keep a placeholder that points nowhere
          text = text.replace(mark, "");
        }
        stagedFiles.delete(n);
      }
      ta.value = text;
      ta.dispatchEvent(new Event("input"));
      return { text, failed };
    },
  };
}

"use strict";
/* Small markdown renderer for task text. parse() yields a tree of allowlisted
   node types with already-vetted URLs; toDom() builds it with createElement and
   textContent only, so raw HTML in a note stays literal text. Links and images
   that point into the screenshot bucket are rewritten to the /api/s3/ proxy. */
(function (root) {
  const S3 = { endpoint: "", bucket: "agent-kanban" }; // the real values arrive through configure() from /api/meta
  const IMG_RE = /\.(png|jpe?g|gif|webp)$/i;
  const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

  function configure(cfg) {
    if (cfg && cfg.endpoint) S3.endpoint = cfg.endpoint.replace(/\/+$/, "");
    if (cfg && cfg.bucket) S3.bucket = cfg.bucket;
  }

  function validKey(k) {
    if (
      !k ||
      k.length > 1024 ||
      k.startsWith("/") ||
      k.endsWith("/") ||
      /[\x00-\x1f\x7f]/.test(k)
    )
      return null;
    return k.split("/").some((p) => p === "" || p === "." || p === "..")
      ? null
      : k;
  }

  // Same rules as agent_kanban.s3.parse_ref.
  function s3Key(ref) {
    ref = (ref || "").trim();
    const b = S3.bucket;
    if (/^https?:\/\//i.test(ref)) {
      let u, e;
      try {
        u = new URL(ref);
        e = new URL(S3.endpoint);
      } catch {
        return null;
      }
      if (
        u.protocol !== e.protocol ||
        u.host !== e.host ||
        !u.pathname.startsWith("/" + b + "/")
      )
        return null;
      try {
        return validKey(decodeURIComponent(u.pathname.slice(b.length + 2)));
      } catch {
        return null;
      }
    }
    for (const p of ["s3://" + b + "/", b + "/"])
      if (ref.startsWith(p)) return validKey(ref.slice(p.length));
    return /^\d+\/\S+$/.test(ref) ? validKey(ref) : null;
  }

  const proxyUrl = (key) =>
    "/api/s3/" + key.split("/").map(encodeURIComponent).join("/");
  const isImageKey = (key) => IMG_RE.test(key);

  function safeHref(u) {
    const key = s3Key(u);
    if (key) return proxyUrl(key);
    return /^(https?:\/\/|mailto:)/i.test((u || "").trim()) ? u.trim() : null;
  }

  // ---- inline
  function inlineRe() {
    const b = esc(S3.bucket);
    return new RegExp(
      [
        "(`+)([\\s\\S]*?[^`])\\1(?!`)", // 1,2 code
        '!\\[([^\\]]*)\\]\\(\\s*<?([^()\\s>]+)>?(?:\\s+"[^"]*")?\\s*\\)', // 3,4 image
        '\\[((?:!\\[[^\\]]*\\]\\([^)]*\\)|[^\\]])+)\\]\\(\\s*<?([^()\\s>]+)>?(?:\\s+"[^"]*")?\\s*\\)', // 5,6 link
        "\\*\\*(?=\\S)([\\s\\S]*?\\S)\\*\\*", // 7 strong
        "__(?=\\S)([\\s\\S]*?\\S)__", // 8 strong
        "(?<![\\w*])\\*(?=[^\\s*])([^*]*?[^\\s*])\\*(?![\\w*])", // 9 em
        "(https?:\\/\\/[^\\s<>\"'`|]+)", // 10 url
        "((?:s3:\\/\\/)?" + b + "\\/[^\\s<>\"'`|,;()]+)", // 11 bucket ref
        "(?<![\\w/.-])(\\d+\\/[\\w.-]+\\.(?:png|jpe?g|gif|webp))(?![\\w/])", // 12 bare card key
      ].join("|"),
      "gi",
    );
  }

  function refNode(raw) {
    if (/[*?]/.test(raw) && !/^https?:/i.test(raw)) return { t: "text", v: raw }; // a glob like 230/before-*.png names many files
    const key = s3Key(raw);
    if (key && isImageKey(key))
      return { t: "img", src: proxyUrl(key), alt: key.split("/").pop(), key };
    const href = safeHref(raw);
    return href
      ? { t: "a", href, c: [{ t: "text", v: raw }] }
      : { t: "text", v: raw };
  }

  function inline(s) {
    const out = [];
    const re = inlineRe();
    let last = 0,
      m;
    const text = (v) => v && out.push({ t: "text", v });
    while ((m = re.exec(s))) {
      let tok = m[0];
      text(s.slice(last, m.index));
      if (m[2] !== undefined)
        out.push({ t: "code", v: m[2].replace(/^ (.*) $/, "$1") });
      else if (m[4] !== undefined) {
        const key = s3Key(m[4]);
        const href = safeHref(m[4]);
        if (key && isImageKey(key))
          out.push({
            t: "img",
            src: proxyUrl(key),
            alt: m[3] || key.split("/").pop(),
            key,
          });
        else if (href)
          out.push({ t: "a", href, c: [{ t: "text", v: m[3] || m[4] }] }); // external images stay links: no third-party requests
        else text(tok);
      } else if (m[6] !== undefined) {
        const href = safeHref(m[6]);
        if (href) out.push({ t: "a", href, c: inline(m[5]) });
        else out.push(...inline(m[5]));
      } else if (m[7] !== undefined || m[8] !== undefined)
        out.push({ t: "strong", c: inline(m[7] !== undefined ? m[7] : m[8]) });
      else if (m[9] !== undefined) out.push({ t: "em", c: inline(m[9]) });
      else {
        // bare URL / key: keep trailing sentence punctuation out of the link
        const trail = (tok.match(/[.,:;!?)\]]+$/) || [""])[0];
        tok = tok.slice(0, tok.length - trail.length);
        re.lastIndex -= trail.length;
        out.push(refNode(tok));
      }
      last = re.lastIndex;
    }
    text(s.slice(last));
    return out;
  }

  // ---- blocks
  const LIST_RE = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
  const FENCE_RE = /^\s*(```+|~~~+)/;
  const HR_RE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
  const HEAD_RE = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
  const QUOTE_RE = /^\s{0,3}>\s?(.*)$/;
  const startsBlock = (l) =>
    FENCE_RE.test(l) ||
    HEAD_RE.test(l) ||
    QUOTE_RE.test(l) ||
    LIST_RE.test(l) ||
    HR_RE.test(l);

  function lines2inline(ls) {
    const c = [];
    ls.forEach((l, i) => {
      if (i) c.push({ t: "br" });
      c.push(...inline(l));
    });
    return c;
  }

  function parse(src) {
    const lines = String(src || "")
      .replace(/\r\n?/g, "\n")
      .split("\n");
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const l = lines[i];
      let m;
      if (!l.trim()) {
        i++;
      } else if ((m = l.match(FENCE_RE))) {
        const body = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith(m[1]))
          body.push(lines[i++]);
        i++;
        out.push({ t: "pre", v: body.join("\n") });
      } else if (HR_RE.test(l)) {
        out.push({ t: "hr" });
        i++;
      } else if ((m = l.match(HEAD_RE))) {
        out.push({ t: "h", level: m[1].length, c: inline(m[2]) });
        i++;
      } else if (QUOTE_RE.test(l)) {
        const body = [];
        while (i < lines.length && (m = lines[i].match(QUOTE_RE))) {
          body.push(m[1]);
          i++;
        }
        out.push({ t: "blockquote", c: parse(body.join("\n")) });
      } else if ((m = l.match(LIST_RE))) {
        const ordered = /\d/.test(m[2]);
        const list = { t: ordered ? "ol" : "ul", c: [] };
        if (ordered && parseInt(m[2], 10) !== 1)
          list.start = parseInt(m[2], 10);
        while (i < lines.length) {
          const lm = lines[i].match(LIST_RE);
          if (lm && /\d/.test(lm[2]) === ordered) {
            const item = [lm[3]];
            i++;
            while (
              i < lines.length &&
              lines[i].trim() &&
              !LIST_RE.test(lines[i]) &&
              !startsBlock(lines[i])
            )
              item.push(lines[i++].trim());
            list.c.push({ t: "li", c: lines2inline(item) });
          } else break;
        }
        out.push(list);
      } else {
        const para = [];
        while (
          i < lines.length &&
          lines[i].trim() &&
          !(para.length && startsBlock(lines[i]))
        )
          para.push(lines[i++]);
        out.push({ t: "p", c: lines2inline(para) });
      }
    }
    return out;
  }

  // ---- DOM
  const TAGS = {
    p: "p",
    ul: "ul",
    ol: "ol",
    li: "li",
    blockquote: "blockquote",
    strong: "strong",
    em: "em",
  };

  function toDom(nodes, opts, doc) {
    doc = doc || document;
    const frag = doc.createDocumentFragment();
    for (const n of nodes) {
      let e;
      if (n.t === "text") e = doc.createTextNode(n.v);
      else if (n.t === "br") e = doc.createElement("br");
      else if (n.t === "hr") e = doc.createElement("hr");
      else if (n.t === "code") {
        e = doc.createElement("code");
        e.textContent = n.v;
      } else if (n.t === "pre") {
        e = doc.createElement("pre");
        const c = doc.createElement("code");
        c.textContent = n.v;
        e.append(c);
      } else if (n.t === "h")
        e = doc.createElement("h" + Math.min(6, Math.max(1, n.level)));
      else if (n.t === "a") {
        e = doc.createElement("a");
        e.setAttribute("href", n.href);
        e.setAttribute("target", "_blank");
        e.setAttribute("rel", "noopener noreferrer");
      } else if (n.t === "img") {
        e = doc.createElement("a");
        e.setAttribute("href", n.src);
        e.setAttribute("target", "_blank");
        e.setAttribute("rel", "noopener noreferrer");
        e.className = "md-img";
        e.title = n.alt;
        const img = doc.createElement("img");
        img.setAttribute("src", n.src);
        img.setAttribute("alt", n.alt);
        img.setAttribute("loading", "lazy");
        e.append(img);
        if (opts && opts.onImage)
          e.addEventListener("click", (ev) => {
            if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button) return;
            ev.preventDefault();
            opts.onImage(n);
          });
      } else if (TAGS[n.t]) {
        e = doc.createElement(TAGS[n.t]);
        if (n.t === "ol" && n.start) e.setAttribute("start", String(n.start));
      } else continue;
      if (n.c && n.t !== "img") e.append(toDom(n.c, opts, doc));
      frag.append(e);
    }
    return frag;
  }

  function render(src, opts) {
    const div = document.createElement("div");
    div.className = "md";
    div.append(toDom(parse(src), opts));
    return div;
  }

  const api = {
    configure,
    s3Bucket: () => S3.bucket,
    s3Key,
    proxyUrl,
    isImageKey,
    safeHref,
    inline,
    parse,
    toDom,
    render,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.MD = api;
})(typeof window !== "undefined" ? window : globalThis);

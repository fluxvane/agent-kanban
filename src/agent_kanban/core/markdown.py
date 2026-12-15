"""The board UI's markdown as data: a Python port of static/md.js `parse()`, plus the lint the
`kanban_render` MCP tool returns.

The browser renders task text with static/md.js. This module answers "how will that render?" for an
agent that is about to post a description or a note: it mirrors md.js's block and inline grammar
(tests/test_markdown_port.py runs both over one corpus and compares the trees) and reports where text
silently degrades — an unclosed fence, a table without a delimiter row, a row of the wrong width, an
image or link the board will not render.

It is a lint, not a renderer: there is no DOM here and nothing here builds HTML. Stdlib only.
"""

import re
from functools import lru_cache
from urllib.parse import quote, unquote, urlsplit

# md.js uses JS regex classes: \w and \d are ASCII there, so they are spelled out here (Python's are
# Unicode-aware, which would treat "café*em*" and "٣. item" differently from the browser).
# W is a class BODY (used inside [...]), D a whole class.
W = r"A-Za-z0-9_"
D = r"[0-9]"

IMG_RE = re.compile(r"\.(png|jpe?g|gif|webp)$", re.I)
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
BAD_PCT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
LIST_RE = re.compile(rf"^(\s*)([-*+]|{D}{{1,9}}[.)])\s+(.*)$")
TASK_RE = re.compile(r"^\[([ xX])\]\s+(.*)$")
FENCE_RE = re.compile(r"^\s*(```+|~~~+)")
HR_RE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
HEAD_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
DELIM_CELL_RE = re.compile(r"^:?-{3,}:?$")
ROW_SPLIT_RE = re.compile(r"(?<!\\)\|")
TRAIL_RE = re.compile(r"[.,:;!?)\]]+$")
CODE_PAD_RE = re.compile(r"^ (.*) $")

DEFAULT_S3 = {"endpoint": "", "bucket": "agent-kanban"}  # what md.js starts with before /api/meta


def _warn(warnings, line, code, message):
    if warnings is not None:
        warnings.append({"line": line, "code": code, "message": message})


# ---- bucket references (same rules as md.js s3Key / the server's storage.s3.parse_ref) ----------


def valid_key(key):
    if not key or len(key) > 1024 or key.startswith("/") or key.endswith("/") or CTRL_RE.search(key):
        return None
    return None if any(p in ("", ".", "..") for p in key.split("/")) else key


def s3_key(ref, cfg=None):
    """The bucket object key `ref` points at, or None. cfg: {"endpoint", "bucket"}."""
    cfg = cfg or DEFAULT_S3
    ref = (ref or "").strip()
    bucket = cfg["bucket"]
    if re.match(r"^https?://", ref, re.I):
        try:
            u, e = urlsplit(ref), urlsplit(cfg["endpoint"])
        except ValueError:
            return None
        if not e.scheme or not e.netloc:  # md.js: new URL(endpoint) throws for a relative endpoint
            return None
        if u.scheme != e.scheme or u.hostname != e.hostname or u.port != e.port:
            return None
        if not u.path.startswith("/" + bucket + "/"):
            return None
        path = u.path[len(bucket) + 2 :]
        if BAD_PCT_RE.search(path):  # decodeURIComponent throws on a stray %
            return None
        try:
            return valid_key(unquote(path, errors="strict"))
        except (UnicodeDecodeError, ValueError):
            return None
    for prefix in ("s3://" + bucket + "/", bucket + "/"):
        if ref.startswith(prefix):
            return valid_key(ref[len(prefix) :])
    return valid_key(ref) if re.match(rf"^{D}+/\S+$", ref) else None


def proxy_url(key):
    return "/api/s3/" + "/".join(quote(p, safe="!*'()") for p in key.split("/"))


def is_image_key(key):
    return bool(IMG_RE.search(key))


def safe_href(u, cfg=None):
    key = s3_key(u, cfg)
    if key:
        return proxy_url(key)
    u = (u or "").strip()
    return u if re.match(r"^(https?://|mailto:)", u, re.I) else None


# ---- inline -------------------------------------------------------------------------------------


@lru_cache(maxsize=4)  # one compiled pattern per bucket name
def _inline_re(bucket):
    b = re.escape(bucket)
    return re.compile(
        "|".join(
            [
                r"(`+)([\s\S]*?[^`])\1(?!`)",  # 1,2 code
                r'!\[([^\]]*)\]\(\s*<?([^()\s>]+)>?(?:\s+"[^"]*")?\s*\)',  # 3,4 image
                r'\[((?:!\[[^\]]*\]\([^)]*\)|[^\]])+)\]\(\s*<?([^()\s>]+)>?(?:\s+"[^"]*")?\s*\)',  # 5,6 link
                r"\*\*(?=\S)([\s\S]*?\S)\*\*",  # 7 strong
                r"__(?=\S)([\s\S]*?\S)__",  # 8 strong
                rf"(?<![{W}*])\*(?=[^\s*])([^*]*?[^\s*])\*(?![{W}*])",  # 9 em
                r"(https?://[^\s<>\"'`|]+)",  # 10 url
                r"((?:s3://)?" + b + r"/[^\s<>\"'`|,;()]+)",  # 11 bucket ref
                rf"(?<![{W}/.-])({D}+/[{W}.-]+\.(?:png|jpe?g|gif|webp))(?![{W}/])",  # 12 bare card key
            ]
        ),
        re.I,
    )


def _ref_node(raw, cfg):
    if re.search(r"[*?]", raw) and not re.match(r"^https?:", raw, re.I):
        return {"t": "text", "v": raw}  # a glob like 230/before-*.png names many files
    key = s3_key(raw, cfg)
    if key and is_image_key(key):
        return {"t": "img", "src": proxy_url(key), "alt": key.split("/")[-1], "key": key}
    href = safe_href(raw, cfg)
    return {"t": "a", "href": href, "c": [{"t": "text", "v": raw}]} if href else {"t": "text", "v": raw}


def inline(s, cfg=None, warnings=None, line=0):
    """md.js inline(): the inline nodes of one line of text."""
    cfg = cfg or DEFAULT_S3
    out = []
    rx = _inline_re(cfg["bucket"])
    last = pos = 0
    while (m := rx.search(s, pos)) is not None:
        tok = m.group(0)
        if m.start() > last:
            out.append({"t": "text", "v": s[last : m.start()]})
        if m.group(2) is not None:
            out.append({"t": "code", "v": CODE_PAD_RE.sub(r"\1", m.group(2))})
        elif m.group(4) is not None:
            key, href = s3_key(m.group(4), cfg), safe_href(m.group(4), cfg)
            if key and is_image_key(key):
                out.append({"t": "img", "src": proxy_url(key), "alt": m.group(3) or key.split("/")[-1], "key": key})
            elif href:  # external images stay links: no third-party requests
                out.append({"t": "a", "href": href, "c": [{"t": "text", "v": m.group(3) or m.group(4)}]})
                _warn(
                    warnings,
                    line,
                    "image_as_link",
                    f"![{m.group(3)}]({m.group(4)}) is not a screenshot-bucket key: it renders as a link, not an image",
                )
            else:
                out.append({"t": "text", "v": tok})
                _warn(
                    warnings,
                    line,
                    "image_as_text",
                    f"![{m.group(3)}]({m.group(4)}) is not a screenshot-bucket key: it renders as literal text",
                )
        elif m.group(6) is not None:
            href = safe_href(m.group(6), cfg)
            if href:
                out.append({"t": "a", "href": href, "c": inline(m.group(5), cfg, warnings, line)})
            else:
                out.extend(inline(m.group(5), cfg, warnings, line))
                _warn(
                    warnings,
                    line,
                    "link_as_text",
                    f"[{m.group(5)}]({m.group(6)}) is not an http(s), mailto or bucket target: it renders as text",
                )
        elif m.group(7) is not None or m.group(8) is not None:
            inner = m.group(7) if m.group(7) is not None else m.group(8)
            out.append({"t": "strong", "c": inline(inner, cfg, warnings, line)})
        elif m.group(9) is not None:
            out.append({"t": "em", "c": inline(m.group(9), cfg, warnings, line)})
        else:
            # bare URL / key: keep trailing sentence punctuation out of the link
            trail = TRAIL_RE.search(tok)
            tok = tok[: len(tok) - (len(trail.group(0)) if trail else 0)]
            pos = m.start() + len(tok)
            out.append(_ref_node(tok, cfg))
            last = pos
            continue
        last = pos = m.end()
    if last < len(s):
        out.append({"t": "text", "v": s[last:]})
    return out


# ---- blocks -------------------------------------------------------------------------------------


def _starts_block(line):
    return bool(
        FENCE_RE.match(line) or HEAD_RE.match(line) or QUOTE_RE.match(line) or LIST_RE.match(line) or HR_RE.match(line)
    )


def _split_row(line):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    return [c.strip().replace("\\|", "|") for c in ROW_SPLIT_RE.split(s)]


def _is_delim_row(line):
    cells = _split_row(line)
    return len(cells) > 0 and all(DELIM_CELL_RE.match(c) for c in cells)


def _is_table_start(lines, i):
    return "|" in lines[i] and i + 1 < len(lines) and _is_delim_row(lines[i + 1])


def _lines2inline(ls, first, cfg, warnings):
    out = []
    for idx, line in enumerate(ls):
        if idx:
            out.append({"t": "br"})
        out.extend(inline(line, cfg, warnings, first + idx))
    return out


def _parse_list(lines, i, base, first, cfg, warnings):
    """A list at one indent level; deeper-indented items recurse into child lists inside their parent
    `li`. -> (node, next line index)."""
    head = LIST_RE.match(lines[i])
    ordered = bool(re.search(D, head.group(2)))
    node = {"t": "ol" if ordered else "ul", "c": []}
    if ordered and int(head.group(2)[:-1]) != 1:
        node["start"] = int(head.group(2)[:-1])
    n = len(lines)
    while i < n:
        lm = LIST_RE.match(lines[i])
        if not lm or len(lm.group(1)) != base or bool(re.search(D, lm.group(2))) != ordered:
            break
        item, subs, item_line = [lm.group(3)], [], first + i
        i += 1
        li = {"t": "li", "c": []}
        if not ordered:
            tm = TASK_RE.match(item[0])
            if tm:
                li["task"] = True
                li["checked"] = tm.group(1).lower() == "x"
                item[0] = tm.group(2)
        while i < n and lines[i].strip():
            nl = LIST_RE.match(lines[i])
            if nl:
                if len(nl.group(1)) > base:
                    sub, i = _parse_list(lines, i, len(nl.group(1)), first, cfg, warnings)
                    subs.append(sub)
                    continue
                break  # same or lower indent: the item ends here
            if _starts_block(lines[i]):
                break
            item.append(lines[i].strip())
            i += 1
        li["c"] = _lines2inline(item, item_line, cfg, warnings) + subs
        node["c"].append(li)
    return node, i


def _parse(lines, first, cfg, warnings):
    """The block nodes of `lines`; `first` is the 1-based number of lines[0] (for warnings)."""
    out = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        m = None
        if not line.strip():
            i += 1
        elif (m := FENCE_RE.match(line)) is not None:
            fence_line, body = first + i, []
            i += 1
            while i < n and not lines[i].strip().startswith(m.group(1)):
                body.append(lines[i])
                i += 1
            if i >= n:
                _warn(
                    warnings,
                    fence_line,
                    "unclosed_fence",
                    "code fence is never closed: the rest of the text renders as code",
                )
            i += 1
            out.append({"t": "pre", "v": "\n".join(body)})
        elif HR_RE.match(line):
            out.append({"t": "hr"})
            i += 1
        elif (m := HEAD_RE.match(line)) is not None:
            out.append({"t": "h", "level": len(m.group(1)), "c": inline(m.group(2), cfg, warnings, first + i)})
            i += 1
        elif QUOTE_RE.match(line):
            body = []
            while i < n and (m := QUOTE_RE.match(lines[i])) is not None:
                body.append(m.group(1))
                i += 1
            out.append({"t": "blockquote", "c": _parse(body, first + i - len(body), cfg, warnings)})
        elif LIST_RE.match(line):
            node, i = _parse_list(lines, i, len(LIST_RE.match(line).group(1)), first, cfg, warnings)
            out.append(node)
        elif _is_table_start(lines, i):
            header, header_line = _split_row(line), first + i
            rows = [{"t": "tr", "c": [{"t": "th", "c": inline(c, cfg, warnings, header_line)} for c in header]}]
            i += 2
            while i < n and lines[i].strip() and "|" in lines[i]:
                cells = _split_row(lines[i])
                if len(cells) != len(header):
                    _warn(
                        warnings,
                        first + i,
                        "table_row_width",
                        f"row has {len(cells)} cell(s), the header has {len(header)}: it renders with the cells it has",
                    )
                rows.append({"t": "tr", "c": [{"t": "td", "c": inline(c, cfg, warnings, first + i)} for c in cells]})
                i += 1
            out.append({"t": "table", "c": rows})
        else:
            para, start = [], i
            while i < n and lines[i].strip() and not (para and (_starts_block(lines[i]) or _is_table_start(lines, i))):
                if "|" in lines[i] and i + 1 < n and lines[i + 1].strip() and "|" in lines[i + 1]:
                    _warn(
                        warnings,
                        first + i,
                        "table_without_delimiter",
                        "this and the next line look like table rows, but the second is not a delimiter row "
                        "(| --- | --- |): they render as a paragraph",
                    )
                para.append(lines[i])
                i += 1
            out.append({"t": "p", "c": _lines2inline(para, first + start, cfg, warnings)})
    return out


def parse(src, cfg=None, warnings=None):
    """md.js parse(): the block tree of `src`. `warnings` (optional list) collects the lint findings."""
    lines = re.sub(r"\r\n?", "\n", str(src or "")).split("\n")
    return _parse(lines, 1, cfg or DEFAULT_S3, warnings)


def lint(src, cfg=None):
    """-> {"tree": parse(src), "warnings": [{"line", "code", "message"}, ...]}."""
    warnings = []
    tree = parse(src, cfg, warnings)
    return {"tree": tree, "warnings": warnings}

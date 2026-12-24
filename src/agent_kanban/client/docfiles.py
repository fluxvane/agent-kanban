"""Docs as Markdown files: what `agent-kanban doc export` writes and `doc push` reads. Stdlib only.

An exported file starts with a header between `---` lines (slug, title, kind, status, rev, tasks, base). `rev` makes a
later push a checked replacement of the text. The other fields have no revision, so `base` keeps their values as they were
on the board: a push sends only the fields that differ from it. A file without `base` (written by hand) sends them all.
A header without `slug` is not ours (Obsidian, Jekyll...) and stays part of the text.
"""

import json
import os
import re
import unicodedata

from agent_kanban.core.docs import SLUG_RE

_HEADER = re.compile(r"---\n(.*?\n)---(?:\n|\Z)", re.S)
_KEYS = ("slug", "title", "kind", "status", "superseded_by", "rev", "tasks", "base")
_REV_LINE = re.compile(r"^rev:.*$", re.M)
_BASE_LINE = re.compile(r"^base:.*$", re.M)


def slug_of(path):
    """A slug made from the file name; accents are dropped."""
    stem = os.path.splitext(os.path.basename(path))[0].lower().replace("đ", "d")
    plain = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:80].strip("-")


def _base(doc):
    return "base: " + json.dumps({key: doc.get(key) for key in ("kind", "status", "superseded_by", "tasks")})


def render(doc):
    """The file of a doc read with full=True."""
    head = [f"slug: {doc['slug']}", f"title: {json.dumps(doc['title'], ensure_ascii=False)}", f"kind: {doc['kind']}"]
    head.append(f"status: {doc['status']}")
    if doc["superseded_by"]:
        head.append(f"superseded_by: {doc['superseded_by']}")
    head += [f"rev: {doc['rev']}", f"tasks: {json.dumps(doc['tasks'])}", _base(doc)]
    return "---\n" + "\n".join(head) + "\n---\n" + doc["body"]


def parse(text):
    """(header dict, body) of a file; the header is {} when it has none of ours."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    m = _HEADER.match(text)
    if not m:
        return {}, text
    head = {}
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep:
            head[key.strip()] = value.strip()
    if not head.get("slug"):
        return {}, text
    unknown = sorted(set(head) - set(_KEYS))
    if unknown:
        raise ValueError(f"unknown header field {unknown[0]!r} (known: {', '.join(_KEYS)})")
    try:
        if head.get("title", "").startswith('"'):
            head["title"] = json.loads(head["title"])
        if "rev" in head:
            head["rev"] = int(head["rev"])
        if "tasks" in head:
            head["tasks"] = _ids(json.loads(head["tasks"] or "[]"))
        if head.get("base"):
            head["base"] = json.loads(head["base"])
            if not isinstance(head["base"], dict):
                raise ValueError
            head["base"]["tasks"] = _ids(head["base"].get("tasks") or [])
    except ValueError:
        raise ValueError(
            "bad header: title is text or a JSON string, rev a number, tasks a list like [12, 15], base as exported"
        ) from None
    return {key: v for key, v in head.items() if v != ""}, text[m.end() :]


def _ids(value):
    if not isinstance(value, list) or not all(type(v) is int for v in value):
        raise ValueError
    return value


def _read(path):
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except UnicodeDecodeError:
        raise ValueError("not a UTF-8 text file") from None
    except OSError as e:
        raise ValueError(e.strerror or str(e)) from None


def _changes(head, replaces):
    """The header's kind, status, superseded_by, tasks and remove_tasks that a push sends: what differs from `base`,
    or all of them when the push creates the doc."""
    base, tasks = head.get("base") if replaces else None, head.get("tasks")
    out = {key: head.get(key) for key in ("kind", "status", "superseded_by")}
    if base is None:
        return {**out, "tasks": tasks or [], "remove_tasks": []}
    out = {key: None if v == base.get(key) else v for key, v in out.items()}
    if tasks is None:  # the line was taken out: nothing said about links
        tasks = base["tasks"]
    return {
        **out,
        "tasks": sorted(set(tasks) - set(base["tasks"])),
        "remove_tasks": sorted(set(base["tasks"]) - set(tasks)),
    }


def push(k, path, agent, board=None, kind=None, base_rev=None, summary="", tasks=None, remove_tasks=None):
    """Send one file; returns write_doc's answer. The `rev` and `base` in the file's header are moved to what was
    pushed, so the same file can be edited and pushed again."""
    raw = _read(path)
    head, body = parse(raw)
    slug = head.get("slug") or slug_of(path)
    if not slug:
        raise ValueError("no slug can be made from this file name: rename it")
    if base_rev is None:
        base_rev = head.get("rev")
    send = _changes(head, bool(base_rev))
    out = k.write_doc(
        slug,
        agent,
        board=board,
        title=head.get("title"),
        kind=kind or send["kind"],
        body=body,
        base_rev=base_rev,
        summary=summary or "",
        status=send["status"],
        superseded_by=send["superseded_by"],
        tasks=sorted({*send["tasks"], *(tasks or [])}),
        remove_tasks=sorted({*send["remove_tasks"], *(remove_tasks or [])}),
    )
    text = raw
    if "rev" in head:
        text = _set_line(_REV_LINE, f"rev: {out['rev']}", text)
    if "base" in head:
        pushed = {**head["base"], **{key: head[key] for key in ("kind", "status", "tasks") if key in head}}
        if pushed.get("status") != "superseded":
            pushed["superseded_by"] = None
        elif "superseded_by" in head:
            pushed["superseded_by"] = head["superseded_by"]
        text = _set_line(_BASE_LINE, _base(pushed), text)
    if text != raw:
        _write(path, text)
    return out


def _set_line(pattern, line, text):
    """`text` with its first match of `pattern` replaced; the line keeps its ending."""
    return pattern.sub(lambda m: line + ("\r" if m.group().endswith("\r") else ""), text, count=1)


def _write(path, text):
    try:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
    except OSError as e:
        raise ValueError(f"{path}: {e.strerror or e}") from None


def export(k, folder, board=None, force=False):
    """Write every doc of the board into `folder`. Returns (written, unchanged, skipped) paths; a file that differs is
    skipped unless `force`, because it may hold edits that were not pushed."""
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as e:
        raise ValueError(f"{folder}: {e.strerror or e}") from None
    written, unchanged, skipped = [], [], []
    for item in k.list_docs(board=board, status="all")["docs"]:
        if not SLUG_RE.fullmatch(item["slug"]):  # it names a file here: never trust it blindly
            raise ValueError(f"the server sent a bad slug {item['slug']!r}")
        path = os.path.join(folder, item["slug"] + ".md")
        text = render(k.get_doc(item["slug"], board=board, full=True))
        if os.path.exists(path):
            there = _read(path)
            if there == text:
                unchanged.append(path)
                continue
            # a file of 0.8.0 has no `base` yet: that alone is no edit
            if not force and there != re.sub(r"^base:.*\n", "", text, count=1, flags=re.M):
                skipped.append(path)
                continue
        _write(path, text)
        written.append(path)
    return written, unchanged, skipped

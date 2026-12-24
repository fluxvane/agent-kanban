"""Docs as Markdown files: what `agent-kanban doc export` writes and `doc push` reads. Stdlib only.

An exported file starts with a header between `---` lines (slug, title, kind, status, rev, tasks). `rev` makes a later
push a checked replacement. A header without `slug` is not ours (Obsidian, Jekyll...) and stays part of the text.
"""

import json
import os
import re
import unicodedata

from agent_kanban.core.docs import SLUG_RE

_HEADER = re.compile(r"---\n(.*?\n)---(?:\n|\Z)", re.S)
_KEYS = ("slug", "title", "kind", "status", "superseded_by", "rev", "tasks")
_REV_LINE = re.compile(r"^rev:.*$", re.M)


def slug_of(path):
    """A slug made from the file name; accents are dropped."""
    stem = os.path.splitext(os.path.basename(path))[0].lower().replace("đ", "d")
    plain = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:80].strip("-")


def render(doc):
    """The file of a doc read with full=True."""
    head = [f"slug: {doc['slug']}", f"title: {json.dumps(doc['title'], ensure_ascii=False)}", f"kind: {doc['kind']}"]
    head.append(f"status: {doc['status']}")
    if doc["superseded_by"]:
        head.append(f"superseded_by: {doc['superseded_by']}")
    head += [f"rev: {doc['rev']}", f"tasks: {json.dumps(doc['tasks'])}"]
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
            head["tasks"] = json.loads(head["tasks"] or "[]")
    except ValueError:
        raise ValueError("bad header: title is text or a JSON string, rev a number, tasks a list like [12, 15]")
    return {key: v for key, v in head.items() if v not in ("", [])}, text[m.end() :]


def _read(path):
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except UnicodeDecodeError:
        raise ValueError("not a UTF-8 text file") from None
    except OSError as e:
        raise ValueError(e.strerror or str(e)) from None


def push(k, path, agent, board=None, kind=None, base_rev=None, summary="", tasks=None):
    """Send one file; returns write_doc's answer. The `rev` in the file's header is moved to the new one, so the same
    file can be edited and pushed again."""
    raw = _read(path)
    head, body = parse(raw)
    slug = head.get("slug") or slug_of(path)
    if not slug:
        raise ValueError("no slug can be made from this file name: rename it")
    out = k.write_doc(
        slug,
        agent,
        board=board,
        title=head.get("title"),
        kind=kind or head.get("kind"),
        body=body,
        base_rev=base_rev if base_rev is not None else head.get("rev"),
        summary=summary or "",
        status=head.get("status"),
        superseded_by=head.get("superseded_by"),
        tasks=sorted({*head.get("tasks", []), *(tasks or [])}),
    )
    if "rev" in head and head["rev"] != out["rev"]:
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(_REV_LINE.sub(lambda m: f"rev: {out['rev']}" + ("\r" if m.group().endswith("\r") else ""), raw, 1))
    return out


def export(k, folder, board=None, force=False):
    """Write every doc of the board into `folder`. Returns (written, unchanged, skipped) paths; a file that differs is
    skipped unless `force`, because it may hold edits that were not pushed."""
    os.makedirs(folder, exist_ok=True)
    written, unchanged, skipped = [], [], []
    for item in k.list_docs(board=board, status="all")["docs"]:
        if not SLUG_RE.fullmatch(item["slug"]):  # it names a file here: never trust it blindly
            raise ValueError(f"the server sent a bad slug {item['slug']!r}")
        path = os.path.join(folder, item["slug"] + ".md")
        text = render(k.get_doc(item["slug"], board=board, full=True))
        if os.path.exists(path):
            if _read(path) == text:
                unchanged.append(path)
                continue
            if not force:
                skipped.append(path)
                continue
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        written.append(path)
    return written, unchanged, skipped

"""Structured links on tasks: GitHub PRs, GitLab MRs, Jira issues, plain refs, other URLs.

`links` column holds a JSON array of {kind, ref, label, url}; it is the single
source (the legacy `mrs` CSV column is gone). `mrs` in task payloads is derived
from it with mrs_csv().
"""

import json
import re
from urllib.parse import urlparse

_GH_PR = re.compile(r"^https://github\.com/[^/]+/([^/]+)/pull/(\d+)")
_GL_MR = re.compile(r"^https://[^/]+/(?:[^/]+/)*([^/]+)/-/merge_requests/(\d+)")
_REPO_MR = re.compile(r"^[\w.-]+(?:/[\w.-]+)*![0-9]+$")
_REPO_PR = re.compile(r"^[\w.-]+#[0-9]+$")
_JIRA = re.compile(
    r"^https://[a-z0-9][a-z0-9-]{0,62}\.atlassian\.net/browse/([A-Z][A-Z0-9_]{1,9}-[0-9]{1,9})(?:[?#].*)?$"
)


def parse(ref: str) -> dict:
    """Parse one link ref into {kind, ref, label, url}."""
    ref = (ref or "").strip()
    m = _GH_PR.match(ref)
    if m:
        return {"kind": "pr", "ref": ref, "label": f"{m.group(1)}#{m.group(2)}", "url": ref}
    m = _GL_MR.match(ref)
    if m:
        return {"kind": "mr", "ref": ref, "label": f"{m.group(1)}!{m.group(2)}", "url": ref}
    m = _JIRA.fullmatch(ref)
    if m:
        return {"kind": "jira", "ref": ref, "label": m.group(1), "url": ref}
    if _REPO_MR.match(ref):
        return {"kind": "mr", "ref": ref, "label": ref, "url": None}
    if _REPO_PR.match(ref):
        return {"kind": "pr", "ref": ref, "label": ref, "url": None}
    if ref.startswith("http://") or ref.startswith("https://"):
        try:
            u = urlparse(ref)
            label = (u.netloc + u.path)[:60]
        except ValueError:  # e.g. redacted credentials left a broken netloc
            label = ref[:60]
        return {"kind": "link", "ref": ref, "label": label, "url": ref}
    if ref.startswith("file:"):
        path = ref[len("file:") :].strip()
        if path:
            return {"kind": "file", "ref": path, "label": path, "url": None}
    if "/" in ref or "\\" in ref:  # a repository path used as evidence (knowledge/…, src/…, ./x.md)
        return {"kind": "file", "ref": ref, "label": ref, "url": None}
    return {"kind": "ref", "ref": ref, "label": ref, "url": None}


def merged(row) -> list[dict]:
    """The row's stored links JSON as a list, deduped by ref, order kept. Malformed JSON reads as empty."""
    out, seen = [], set()
    try:
        stored = json.loads(row["links"] or "[]")
    except (json.JSONDecodeError, TypeError):
        stored = []
    for item in stored:
        if isinstance(item, dict) and item.get("ref") not in seen:
            seen.add(item.get("ref"))
            out.append(item)
    return out


def mrs_csv(links) -> str:
    """Comma-separated refs of the pr/mr links: the `mrs` field kept in task payloads for compatibility."""
    return ",".join(x["ref"] for x in links if x.get("kind") in ("mr", "pr"))

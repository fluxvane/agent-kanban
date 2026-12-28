"""The web UI's docs API (the Docs tab); the rules live in core/docs.py.

GET  /api/docs?board=&kind=&status=&q=&limit= the docs of a board, without their text; `total` counts all that match
GET  /api/docs/<slug>?board=&rev=             one doc with its full text, and the caller's role on the board
GET  /api/docs/<slug>/revisions?board=        its history, newest first
POST /api/docs/<slug>  {board, ...}           create or change it (as OWNER, like every write of the page)
DELETE /api/docs/<slug>  {board}              remove it with its history

The GETs carry an ETag of the answer itself (`_send_hashed`): an open page asks again on every event of the board.
"""

import re

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import docs

PATH = "/api/docs"
PAGE = 50  # docs in one list answer without `limit`
PAGE_MAX = 500
_ROUTE = re.compile(r"^/api/docs/([a-z0-9-]{1,80})(/revisions)?$")
_FIELDS = ("title", "kind", "body", "base_rev", "summary", "status", "superseded_by", "tasks", "remove_tasks")


def handle_get(h, path, q):
    """True when the request was one of these (and has been answered)."""

    def arg(name):
        return (q.get(name) or [None])[0] or None

    m = _ROUTE.match(path)
    if path == PATH:
        limit = min(int(arg("limit") or PAGE), PAGE_MAX)
        out = docs.list_docs(board=arg("board"), kind=arg("kind"), status=arg("status"), q=arg("q"), limit=limit)
    elif m and m.group(2):
        out = docs.list_revisions(m.group(1), board=arg("board"))
    elif m:
        rev = arg("rev")
        out = docs.get_doc(m.group(1), board=arg("board"), full=True, rev=int(rev) if rev else None)
        out["my_role"] = authz.board_role(out["board"])
    else:
        return False
    h._send_hashed(k.dumps(out))
    return True


def dispatch_write(h, method, path, a):
    """True when the request was one of these (and has been answered)."""
    m = _ROUTE.match(path)
    if method not in ("POST", "DELETE") or not m or m.group(2):
        return False
    if not isinstance(a, dict):
        raise ValueError("JSON object body required")
    if method == "DELETE":
        h._send(200, k.dumps(docs.delete_doc(m.group(1), board=a.get("board"))))
        return True
    fields = {key: a[key] for key in _FIELDS if a.get(key) is not None}
    h._send(200, k.dumps(docs.write_doc(m.group(1), "OWNER", board=a.get("board"), op_id=a.get("op_id"), **fields)))
    return True

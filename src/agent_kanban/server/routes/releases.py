"""The web UI's releases API (the Roadmap tab); the rules live in core/releases.py.

GET  /api/releases?board=&status=       the releases of a board ('*' = all), without their cards
GET  /api/release?board=&name=          one release with its cards
POST /api/releases  {board, release, ...}   create (create=true) or change it (as OWNER, like every write of the page)
"""

from agent_kanban import core as k

LIST_PATH = "/api/releases"
ONE_PATH = "/api/release"  # the name is a query parameter: it may hold spaces or slashes
_FIELDS = ("create", "name", "target_date", "status", "goal", "doc", "tasks", "remove_tasks", "with_children", "force")


def handle_get(h, path, q):
    """True when the request was one of these (and has been answered)."""

    def arg(key):
        return (q.get(key) or [None])[0] or None

    if path == LIST_PATH:
        out = k.list_releases(board=arg("board") or "*", status=arg("status"))
    elif path == ONE_PATH:
        out = k.get_release(arg("name") or "", board=arg("board"))
    else:
        return False
    h._send(200, k.dumps(out))
    return True


def dispatch_write(h, method, path, a):
    """True when the request was one of these (and has been answered)."""
    if method != "POST" or path != LIST_PATH:
        return False
    if not isinstance(a, dict):
        raise ValueError("JSON object body required")
    fields = {key: a[key] for key in _FIELDS if a.get(key) is not None}
    out = k.write_release(a.get("release"), "OWNER", board=a.get("board"), op_id=a.get("op_id"), **fields)
    h._send(200, k.dumps(out))
    return True

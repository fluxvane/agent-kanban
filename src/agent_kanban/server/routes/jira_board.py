"""Board <-> Jira routes: the projects and statuses a user's Jira account sees, a board's Jira mapping,
importing an issue and retrying a push. Logic lives in core/jira.py; this module
only maps HTTP to it.

    GET    /api/jira/projects            the caller's Jira projects
    GET    /api/boards/<b>/jira          the board's mapping (readers)
    PUT    /api/boards/<b>/jira          {project_key, status_map, comment_on_done?} (board admins)
    DELETE /api/boards/<b>/jira          disconnect the board (board admins)
    GET    /api/boards/<b>/jira/statuses ?project_key= (default: the board's project)
    POST   /api/boards/<b>/jira/import   {key, mode?: single|parent, lane?} (editors)
    POST   /api/tasks/<id>/jira/push     queue the anchor's pending push again (editors)

Jira off (no encryption keys or no Atlassian app) -> 404 on every route here. A hidden or missing board is a
404, a visible board the caller may not change is a 403, bad input or a failed Jira step a 400.
"""

import json
import re
from urllib.parse import unquote

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import jira as jira_core

_BOARD_RE = re.compile(r"^/api/boards/([^/]+)/jira(?:/(statuses|import))?$")
_PUSH_RE = re.compile(r"^/api/tasks/(\d{1,18})/jira/push$")
_NOT_FOUND = '{"error":"not found"}'


def _answer(h, fn):
    """Run `fn` and send its value as JSON, with the error mapping described in the module doc."""
    try:
        out = fn()
    except authz.AuthRequired:
        return h._send(401, '{"error":"authentication required"}')
    except authz.PermissionDenied as e:
        if e.hidden:
            return h._send(404, _NOT_FOUND)
        return h._send(403, json.dumps({"error": str(e)}))
    except ValueError as e:  # JiraProblem is one: a fixed code and text
        return h._send(400, json.dumps({"error": str(e), "code": getattr(e, "code", None)}))
    h._send(200, k.dumps(out))


def _board(m):
    return unquote(m.group(1))


def handle_get(h, path, q):
    """GET routes of this module; True when handled."""
    if path == "/api/jira/projects":
        if not jira_core.enabled():
            h._send(404, _NOT_FOUND)
            return True
        _answer(h, jira_core.jira_projects)
        return True
    m = _BOARD_RE.match(path)
    if not m:
        return False
    if not jira_core.enabled():
        h._send(404, _NOT_FOUND)
        return True
    board = _board(m)
    if m.group(2) == "import":
        h._send(405, '{"error":"method not allowed"}')
    elif m.group(2) == "statuses":
        project_key = (q.get("project_key") or [None])[0] or None
        _answer(h, lambda: jira_core.jira_statuses(board, project_key))
    else:
        _answer(h, lambda: jira_core.jira_board(board))
    return True


def dispatch_write(h, method, path, body):
    """PUT/DELETE/POST routes of this module with the parsed JSON body; True when handled."""
    m = _PUSH_RE.match(path)
    if m:
        if not jira_core.enabled():
            h._send(404, _NOT_FOUND)
        elif method != "POST":
            h._send(405, '{"error":"method not allowed"}')
        else:
            _answer(h, lambda: jira_core.jira_retry(int(m.group(1))))
        return True
    m = _BOARD_RE.match(path)
    if not m:
        return False
    if not jira_core.enabled():
        h._send(404, _NOT_FOUND)
        return True
    board = _board(m)
    if m.group(2) is None and method == "PUT":
        if not isinstance(body, dict) or not isinstance(body.get("project_key"), str):
            h._send(400, '{"error":"project_key and status_map required"}')
            return True
        _answer(
            h,
            lambda: jira_core.jira_board_set(
                board, body["project_key"], body.get("status_map"), body.get("comment_on_done", True)
            ),
        )
        return True
    if m.group(2) is None and method == "DELETE":
        _answer(h, lambda: jira_core.jira_board_remove(board))
        return True
    if m.group(2) == "import" and method == "POST":
        if not isinstance(body, dict) or not isinstance(body.get("key"), str):
            h._send(400, '{"error":"key required"}')
            return True
        _answer(
            h,
            lambda: jira_core.jira_import(board, body["key"], body.get("mode", "single"), body.get("lane", "worker")),
        )
        return True
    h._send(405, '{"error":"method not allowed"}')
    return True

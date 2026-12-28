"""The board data API: boards, the board payload, one task, the owner inbox, metrics, history, the agent work
log, board members and board management (create / details / edit / rename / archive / delete), and the web UI's
task writes (/api/add, /api/update, /api/note, /api/blocker-kind, /api/pause)."""

import re
from urllib.parse import unquote

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import boards, metrics

UNHANDLED = object()  # _board_get / _board_write: not one of this module's routes

_MEMBERS_RE = re.compile(r"^/api/boards/([^/]+)/members(?:/(\d+))?$")
_BOARD_RE = re.compile(r"^/api/boards/([^/]+)(?:/(rename|archive))?$")
BOARDS_PATH = "/api/boards"
_BOARD_WRITES = {("PUT", None), ("DELETE", None), ("POST", "rename"), ("POST", "archive")}


def _closed_window(q):
    """(closed_days, closed_limit) for /api/board: ?closed_days= / ?closed_limit= >
    [server] closed_days / closed_limit (KANBAN_CLOSED_DAYS / KANBAN_CLOSED_LIMIT) >
    7 days / 200 tasks. closed_days=0 lifts the time window; the limit always applies."""

    def param(key, default, lo, hi):
        v = (q.get(key) or [""])[0]
        try:
            n = int(float(v)) if v != "" else default
        except ValueError:
            raise ValueError(f"{key} must be a number")
        return max(lo, min(hi, n))

    days = param("closed_days", config.setting("server", "closed_days", 7, env="KANBAN_CLOSED_DAYS"), 0, 3650)
    limit = param("closed_limit", config.setting("server", "closed_limit", 200, env="KANBAN_CLOSED_LIMIT"), 1, 5000)
    return days, limit


def _board_payload(**kw):
    """core.board_view() for the UI: the full `description` of every task is
    swapped for `description_preview` (the drawer loads the full text from
    /api/task/<id>; search goes through the server's `q`)."""
    view = k.board_view(**kw)
    for t in view["tasks"]:
        t["description_preview"] = (t.pop("description", None) or "")[: k.DESCRIPTION_PREVIEW_CHARS]
    return view


class BoardRoutes:
    def _board_get(self, path, q):
        """GET routes of the board API; UNHANDLED for any other path."""
        m = _MEMBERS_RE.match(path)
        if m and m.group(2) is None:
            return self._send(
                200, k.dumps({"board": unquote(m.group(1)), "members": authz.list_members(unquote(m.group(1)))})
            )
        if path == BOARDS_PATH:
            archived = (q.get("archived") or ["0"])[0] not in ("", "0", "false")
            return self._send(200, k.dumps(boards.list_boards(include_archived=archived)))
        m = _BOARD_RE.match(path)
        if m and m.group(2) is None:
            return self._send(200, k.dumps(boards.board_details(unquote(m.group(1)))))
        if path == "/api/board":
            b = (q.get("board") or ["*"])[0]
            include_closed = (q.get("include_closed") or ["1"])[0] != "0"
            days, limit = _closed_window(q)
            return self._send_tagged(
                lambda: k.dumps(
                    _board_payload(
                        board=b,
                        include_closed=include_closed,
                        lane=(q.get("lane") or [None])[0] or None,
                        assignee=(q.get("assignee") or [None])[0] or None,
                        q=(q.get("q") or [None])[0] or None,
                        closed_days=days,
                        closed_limit=limit,
                    )
                ),
                extra=f"|{days}|{limit}",  # config/env defaults can change between requests
            )
        if path.startswith("/api/task/"):
            try:
                tid = int(path[len("/api/task/") :])
            except ValueError:
                return self._send(404, '{"error":"not found"}')
            try:
                events_limit = int((q.get("events_limit") or ["200"])[0])
            except ValueError:
                events_limit = 200
            t = k.get_task(tid, events_limit=max(1, min(events_limit, 1000)))
            if t is None:
                from agent_kanban.core import history

                t = history.get_closed_task(tid)  # may be archived (pruned from the live DB by gc)
            if t is None:
                return self._send(404, '{"error":"task not found"}')
            return self._send(200, k.dumps(t))
        if path == "/api/needs-me":
            b = (q.get("board") or ["*"])[0]
            return self._send_tagged(lambda: k.dumps(k.needs_me(board=b)))
        if path == "/api/metrics":
            return self._send(200, k.dumps(metrics.compute(board=(q.get("board") or ["*"])[0])))
        if path == "/api/history":
            from agent_kanban.core import history

            def _num(key):
                v = (q.get(key) or [None])[0]
                try:
                    return float(v) if v not in (None, "") else None
                except ValueError:
                    return None

            return self._send(
                200,
                k.dumps(
                    history.list_closed(
                        board=(q.get("board") or ["*"])[0],
                        assignee=(q.get("assignee") or [None])[0] or None,
                        lane=(q.get("lane") or [None])[0] or None,
                        q=(q.get("q") or [None])[0] or None,
                        since=_num("since"),
                        until=_num("until"),
                        limit=int((q.get("limit") or ["50"])[0] or 50),
                        offset=int((q.get("offset") or ["0"])[0] or 0),
                    )
                ),
            )
        if path == "/api/agent-log":
            from agent_kanban.core import history

            name = (q.get("name") or [None])[0]
            if not name:
                return self._send(400, '{"error":"name required"}')
            return self._send(
                200,
                k.dumps(
                    history.agent_work_log(
                        name,
                        board=(q.get("board") or ["*"])[0],
                        limit=int((q.get("limit") or ["50"])[0] or 50),
                        offset=int((q.get("offset") or ["0"])[0] or 0),
                    )
                ),
            )
        return UNHANDLED

    def _board_write(self, a):
        """POST /api/add, /api/update, /api/note, /api/blocker-kind, /api/pause with the parsed JSON body `a`."""
        # The route is the path without its query string: a caller may send one (?board=dev).
        # The comparisons below stay on self.path (the route-literal scan in the auth tests reads
        # them to tell a write route from a read one), so the path is normalised in place here.
        self.path = self.path.partition("?")[0]
        # Every write from the web UI is an OWNER action: the `agent` field
        # in the body is ignored so the page cannot impersonate a worker.
        if self.path == "/api/add":
            if a.get("board") == "*":
                return self._send(400, '{"error":"board required"}')
            # The page creates work to do now, for a person or for later; every other status is reached by a move.
            status = a.get("status") or "todo"
            if status not in k.NEW_STATUSES:
                return self._send(400, '{"error":"status must be human, todo or backlog"}')
            out = k.add_task(
                a["title"],
                a.get("description", ""),
                a.get("lane", "worker"),
                a.get("repo", ""),
                a.get("priority", 2),
                "OWNER",
                status=status,
                op_id=a.get("op_id"),
                board=a.get("board"),
                depends_on=a.get("depends_on"),
                parent_id=a.get("parent_id"),
                type=a.get("type"),
                due_date=a.get("due_date"),
            )
        elif self.path == "/api/update":
            prio = a.get("priority")
            if prio is not None:
                try:
                    if isinstance(prio, float) and not prio.is_integer():
                        raise ValueError("not an integer")
                    prio = int(prio)
                except (TypeError, ValueError):
                    return self._send(400, '{"error":"priority must be an integer"}')
            out = k.update(
                a["id"],
                "OWNER",
                a.get("status"),
                a.get("note"),
                a.get("mr"),
                a.get("report"),
                assignee=a.get("assignee"),
                title=a.get("title"),
                description=a.get("description"),
                priority=prio,
                op_id=a.get("op_id"),
                link=a.get("link"),
                lane=a.get("lane"),
                type=a.get("type"),
                blocker_kind=a.get("blocker_kind"),
                add_depends_on=a.get("add_depends_on"),
                remove_depends_on=a.get("remove_depends_on"),
                due_date=a.get("due_date"),
            )
        elif self.path == "/api/note":
            out = k.update(a["id"], "OWNER", note=a["note"])
        elif self.path == "/api/blocker-kind":
            if not isinstance(a.get("ids"), list):
                return self._send(400, '{"error":"ids must be a list of task ids"}')
            out = k.set_blocker_kind(a["ids"], "OWNER", a.get("blocker_kind"))
        elif self.path == "/api/pause":
            out = k.pause(a["id"], "OWNER", a["until"], a.get("note"), op_id=a.get("op_id"))
        else:
            return self._send(404, '{"error":"not found"}')
        self._send(200, k.dumps(out))

    def _boards_write(self, method, path, a):
        """Board management: POST /api/boards, PUT|DELETE /api/boards/<name>, POST .../rename and .../archive.
        True when the request was one of these (and has been answered)."""
        m = _BOARD_RE.match(path)
        create = method == "POST" and path == BOARDS_PATH
        if not create and not (m and (method, m.group(2)) in _BOARD_WRITES):
            return False
        if not isinstance(a, dict):
            self._send(400, '{"error":"JSON object body required"}')
            return True
        try:
            if create:
                if not isinstance(a.get("name"), str):
                    raise ValueError("name required")
                out = boards.create_board(a["name"], a.get("description", ""))
            else:
                name, sub = unquote(m.group(1)), m.group(2)
                if sub == "rename":
                    new = a.get("new_name")
                    if not isinstance(new, str):
                        raise ValueError("new_name required")
                    boards.require_existing(name, "admin")
                    if name == "default":
                        raise ValueError("the default board cannot be renamed")
                    boards.rename_board(name, new, "OWNER")
                    out = boards.board_details(new)
                elif sub == "archive":
                    out = boards.archive_board(name, a.get("archived"))
                elif method == "DELETE":
                    out = boards.delete_board(name)
                else:
                    out = boards.update_board(
                        name, a.get("description"), a.get("wip_limits"), a.get("add_lanes"), a.get("remove_lanes")
                    )
        except authz.PermissionDenied as e:
            if e.hidden and not isinstance(e, authz.AuthRequired):
                self._send(404, '{"error":"not found"}')
                return True
            raise
        self._send(200, k.dumps(out))
        return True

    def _members_write(self, method, body):
        """PUT /api/boards/<board>/members/<user_id> and DELETE the same path (board members).
        PUT adds the member (idempotent); membership is flat, so a body role other than "admin"
        is refused instead of silently granting full rights."""
        m = _MEMBERS_RE.match(self.path.partition("?")[0])
        if not m or m.group(2) is None:
            return self._send(404, '{"error":"not found"}')
        board, uid = unquote(m.group(1)), int(m.group(2))
        try:
            if method == "PUT":
                role = body.get("role", "admin") if isinstance(body, dict) else None
                if role != "admin":
                    return self._send(400, '{"error":"board roles were removed: every board member is an admin"}')
                return self._send(200, k.dumps(authz.set_member(board, uid)))
            self._send(200, k.dumps({"ok": True, "removed": authz.remove_member(board, uid)}))
        except authz.PermissionDenied as e:
            if e.hidden and not isinstance(e, authz.AuthRequired):
                return self._send(404, '{"error":"not found"}')
            raise

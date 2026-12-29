#!/usr/bin/env python3
"""Minimal MCP server (stdio, JSON-RPC 2.0, newline-delimited) over kanban_core. Stdlib only.

Stdout carries JSON-RPC only. The startup board/db line goes to stderr.
"""

import base64
import json
import os
import sys
import threading

from agent_kanban import __version__
from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import boards, markdown
from agent_kanban.core._base import CLOSED
from agent_kanban.server import rpc
from agent_kanban.storage import db as _db

SUPPORTED = ["2025-06-18", "2025-03-26", "2024-11-05"]

S = lambda **p: {"type": "object", "properties": p}  # noqa: E731
STR, INT = {"type": "string"}, {"type": "integer"}
STATUS = {"type": "string", "enum": k.STATUSES}
TYPE = {"type": "string", "enum": list(k.TYPES)}

BOARD, BOARD_SOURCE = None, None  # resolved in main()
REMOTE = None  # the RemoteCore when this process is a stdio proxy for a server; None in-process
_META = None  # /api/meta, fetched once (the stdio proxy asks the server)
# Whether the tools may read files on this machine (the agent's). True for stdio, False under /mcp,
# where the tools run in the server process: a path there names a file of the SERVER, not the agent's.
_LOCAL_FS = threading.local()


def _meta():
    """What /api/meta says about the server: statuses, transitions, version, and the screenshot bucket
    (endpoint, bucket, upload_max_bytes). In-process it is built on every call (it reads the current
    config); the stdio proxy asks the server once."""
    global _META
    if REMOTE is None:
        from agent_kanban.server import app

        return app.meta_payload()
    if _META is None:
        _META = REMOTE.meta()
    return _META


def _image_bytes(a):
    """(bytes, content type) of the image kanban_attach was given: `path` (a file on this machine) or
    `data_base64`. The size is checked against the server's upload cap before anything is sent."""
    path, b64 = a.get("path"), a.get("data_base64")
    if (path is None) == (b64 is None):
        raise ValueError("pass exactly one of path or data_base64")
    if path is not None and not getattr(_LOCAL_FS, "on", True):
        raise ValueError("path reads a file on the machine running this MCP server: send data_base64 instead")
    cap = _meta()["s3"]["upload_max_bytes"]
    if path is not None:
        if not isinstance(path, str):
            raise ValueError("path must be a string")
        try:
            with open(os.path.expanduser(path), "rb") as f:
                data = f.read(cap + 1)
        except OSError as e:
            raise ValueError(f"cannot read {path}: {e.strerror or e}") from None
    else:
        if not isinstance(b64, str):
            raise ValueError("data_base64 must be a string")
        try:
            data = base64.b64decode(b64, validate=True)
        except ValueError:  # binascii.Error is one
            raise ValueError("data_base64 is not valid base64") from None
    if len(data) > cap:
        raise ValueError(f"image is larger than the server's limit of {cap} bytes")
    from agent_kanban.storage import s3

    ext = s3.sniff_image(data)
    if ext is None:
        raise ValueError("not a png, jpeg, gif or webp image")
    return data, s3.IMAGE_TYPES[ext]


def _attach(a):
    """kanban_attach: store one image in a task's screenshot folder -> {"key", "markdown"}."""
    tid = a.get("id")
    if isinstance(tid, bool) or not isinstance(tid, int):
        raise ValueError("id must be a task id")
    if REMOTE is None:
        authz.effective()  # fail closed before touching anything when authorization is required
    data, ctype = _image_bytes(a)
    if REMOTE is not None:
        return REMOTE.upload_image(tid, data, ctype)
    from agent_kanban.server.routes import attachments

    attachments.authorize_upload(tid)
    return attachments.store_image(tid, data)


def _render(a):
    """kanban_render: how the board will parse `text` -> {"tree", "warnings"}."""
    text = a.get("text")
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    if REMOTE is None:
        authz.effective()
    s3 = _meta()["s3"]
    return markdown.lint(text, {"endpoint": s3["endpoint"], "bucket": s3["bucket"]})


def _context(board=None):
    ctx = k.context(board or BOARD)
    # The fallback BOARD was resolved at startup (env/config/git), not passed as an arg,
    # so context() reporting "arg" for it is wrong — restore its real source. An explicit
    # board arg is genuinely "arg"; leave its source alone. A /mcp request has no BOARD.
    if BOARD_SOURCE and not board:
        ctx["board_source"] = BOARD_SOURCE
    return ctx


def _flag(a, name):
    """Coerce a boolean-ish MCP argument. Some client stacks stringify booleans
    (e.g. "false"), which bare truthiness would treat as True."""
    v = a.get(name)
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no")
    return bool(v)


def _shaped(a, t):
    """Full task by default is opt-in (full=true); everything else compact."""
    return t if _flag(a, "full") else k.compact(t)


def _add(a):
    status = a.get("status") or "todo"
    k.check_new_status(status)  # the schema's enum: a client need not enforce it
    return k.add_task(
        a["title"],
        a.get("description", ""),
        a.get("lane", "worker"),
        a.get("repo", ""),
        a.get("priority", 2),
        a.get("created_by", "MAIN"),
        a.get("assignee", ""),
        status,
        op_id=a.get("op_id"),
        board=a.get("board") or BOARD,
        depends_on=a.get("depends_on"),
        parent_id=a.get("parent_id"),
        type=a.get("type"),
        # only when set: an older server refuses an argument it does not know
        **({"release": a["release"]} if a.get("release") else {}),
        **({"due_date": a["due_date"]} if a.get("due_date") else {}),
    )


FORMATS = ["json", "table"]


def _table(items, full, fields=None):
    """k.list_table() over items with timestamps rounded: row cells have no key for tool_text()
    to recognise them by."""
    return k.list_table(_whole_seconds(items), full, fields)


def _cursor(v):
    """Validate the optional `since` event-id cursor (None = not given)."""
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, str)) or (isinstance(v, str) and not v.strip().isdigit()):
        raise ValueError("since must be a non-negative integer event id")
    v = int(v)
    if v < 0:
        raise ValueError("since must be a non-negative integer event id")
    return v


def _page_value(v, name):
    """A limit/offset argument: None, or a non-negative integer (digit strings accepted, like `since`)."""
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        if isinstance(v, str) and v.strip().isdigit():
            v = int(v)
        else:
            raise ValueError(f"{name} must be a non-negative integer")
    if 0 > v:
        raise ValueError(f"{name} must be a non-negative integer")
    return v


def _total(filters, since):
    """The paging total: what the same call matches without a page."""
    if since is None:
        return k.count_tasks(**filters)
    try:
        return k.count_tasks(**filters, since=since)
    except ValueError as e:
        if REMOTE is None or "bad arguments for count_tasks" not in str(e):
            raise
        return k.count_tasks(**filters)  # a server older than this client cannot count by `since`


def _list(a):
    fmt = a.get("format") or "json"
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    since = _cursor(a.get("since"))
    cursor = k.last_event_id() if since is not None else None  # before the query: at-least-once
    full = _flag(a, "full")
    limit = _page_value(a.get("limit"), "limit")
    offset = _page_value(a.get("offset"), "offset") or 0
    # A full list, an explicit limit or an offset pages: the envelope with a total. A compact list is
    # capped at one page too, but stays the bare list it always was while everything fits; one row more
    # than the page shows that it does not. A compact `since` poll is capped only by an explicit limit:
    # it must deliver every change. A poll that does page gets a `total` of the changed tasks only.
    paged = limit is not None or full or (offset > 0 and since is None)
    eff_limit = limit if limit is not None else (k.LIST_PAGE_DEFAULT if paged or since is None else None)
    fetch = eff_limit if paged or eff_limit is None else eff_limit + 1
    filters = {
        "status": a.get("status"),
        "lane": a.get("lane"),
        "assignee": a.get("assignee"),
        "include_closed": a.get("include_closed", False),
        "board": a.get("board") or BOARD,
        "q": a.get("query") or None,
        "blocker_kind": a.get("blocker_kind") or None,
        # only when set: an older server refuses an argument it does not know
        **({"release": a["release"]} if a.get("release") else {}),
    }
    tasks = k.list_tasks(**filters, since=since, limit=fetch, offset=offset)
    if not paged and eff_limit is not None and len(tasks) > eff_limit:
        tasks, paged = tasks[:eff_limit], True
    items = tasks if full else [k.compact_list_item(t) for t in tasks]
    if full and not _flag(a, "with_description"):
        items = k.preview_descriptions(items)
    fields = a.get("fields") or None
    if fields:
        fields = fields.split(",") if isinstance(fields, str) else fields
        items = k.project_fields(items, fields)
    out = _table(items, full, fields) if fmt == "table" else items
    if since is None and not paged:
        return out
    env = {}
    if since is not None:
        env["cursor"] = cursor
    env["tasks"] = out
    if paged:
        env["total"] = _total(filters, since)
        env["limit"] = eff_limit
        env["offset"] = offset
    return env


DOC_PAGE = 100


def _doc_list(a):
    limit = _page_value(a.get("limit"), "limit")
    return k.list_docs(
        board=a.get("board") or BOARD,
        kind=a.get("kind"),
        status=a.get("status"),
        task_id=a.get("task_id"),
        q=a.get("query") or None,
        limit=DOC_PAGE if limit is None else limit,
        offset=_page_value(a.get("offset"), "offset") or 0,
    )


def _doc_get(a):
    if _flag(a, "history"):
        return k.list_revisions(a["slug"], board=a.get("board") or BOARD)
    d = k.get_doc(
        a["slug"],
        board=a.get("board") or BOARD,
        section=a.get("section"),
        full=_flag(a, "full"),
        rev=a.get("rev"),
    )
    if "work" in d:  # `progress` already counts the closed ones
        d["work"] = [t for t in d["work"] if t["status"] not in CLOSED]
    return d


def _doc_write(a):
    return k.write_doc(
        a["slug"],
        a["agent"],
        board=a.get("board") or BOARD,
        op_id=a.get("op_id"),
        **{key: a[key] for key in _DOC_FIELDS if a.get(key) is not None},
    )


_DOC_FIELDS = (
    "title kind body edits append base_rev summary status superseded_by tasks remove_tasks".split()  # write_doc's own
)
_RELEASE_FIELDS = "name start_date target_date status goal doc tasks remove_tasks".split()  # write_release's own


def _release_get(a):
    r = k.get_release(a["release"], board=a.get("board") or BOARD)
    if not _flag(a, "full"):  # `progress` and `counts` already cover the closed ones
        r["cards"] = [c for c in r["cards"] if c["status"] not in CLOSED]
    return r


def _release_write(a):
    return k.write_release(
        a["release"],
        a["agent"],
        board=a.get("board") or BOARD,
        op_id=a.get("op_id"),
        create=_flag(a, "create"),
        with_children=_flag(a, "with_children"),
        force=_flag(a, "force"),
        **{key: a[key] for key in _RELEASE_FIELDS if a.get(key) is not None},
    )


TOOLS = {
    "kanban_list": (
        "List tasks (active unless include_closed; status=backlog: the backlog; board '*' = all). "
        "Compact; full=true for all fields. "
        "query = text the title or description must contain. Pages at 100: {tasks,total,limit,offset} when "
        "limit/offset or full is given or more match (page on with offset); else a bare list. A full list "
        "ships description_preview unless with_description; fields projects each item to those keys. "
        "format=table: {columns,rows}. since=<event id>: {cursor,tasks} changed since.",
        S(
            lane=STR,
            status=STATUS,
            assignee=STR,
            board=STR,
            include_closed={"type": "boolean"},
            full={"type": "boolean"},
            format={"type": "string", "enum": FORMATS},
            since=INT,
            query=STR,
            blocker_kind={"type": "string", "enum": list(k.BLOCKER_KINDS)},
            limit=INT,
            offset=INT,
            fields=STR,
            with_description={"type": "boolean"},
            release=STR,
        ),
        lambda a: _list(a),
    ),
    "kanban_get": (
        "One task plus recent events (events_limit, default 30); compact=true: summary only. archived=true: closed, gone "
        "from the board.",
        {**S(id=INT, events_limit=INT, compact={"type": "boolean"}), "required": ["id"]},
        lambda a: (
            k.compact(k.read_task(a["id"], a.get("events_limit", 30)))
            if _flag(a, "compact")
            else k.read_task(a["id"], a.get("events_limit", 30))
        ),
    ),
    "kanban_add": (
        "Create a task on the resolved board (lane must exist there). type: epic > story/task/bug > "
        "subtask (parent_id); omitted, it follows the parent (none/epic -> task, else subtask). "
        "status=backlog: planned, not claimable until moved to todo; human: for a person. due_date: YYYY-MM-DD.",
        {
            **S(
                title=STR,
                description=STR,
                lane=STR,
                repo=STR,
                priority=INT,
                created_by=STR,
                assignee=STR,
                status={"type": "string", "enum": list(k.NEW_STATUSES)},
                board=STR,
                depends_on={"type": "array", "items": INT},
                parent_id=INT,
                type=TYPE,
                op_id=STR,
                full={"type": "boolean"},
                release=STR,
                due_date=STR,
            ),
            "required": ["title"],
        },
        lambda a: _shaped(a, _add(a)),
    ),
    "kanban_claim": (
        "Claim task id (any board) or the next todo in lane; null if none. lease_secs overrides the "
        "lease; force=true steals a lapsed-lease task. repo+paths (globs) declare files touched "
        "(overlap -> overlap_warning). worktree = the directory this claim works in. op_id = safe retry.",
        {
            **S(
                agent=STR,
                id=INT,
                lane=STR,
                lease_secs=INT,
                board=STR,
                op_id=STR,
                full={"type": "boolean"},
                force={"type": "boolean"},
                repo=STR,
                paths={"type": "array", "items": STR},
                worktree=STR,
                note=STR,
            ),
            "required": ["agent"],
        },
        lambda a: _shaped(
            a,
            k.claim(
                a["agent"],
                a.get("id"),
                a.get("lane"),
                a.get("lease_secs"),
                a.get("op_id"),
                board=a.get("board") or BOARD,
                force=_flag(a, "force"),
                repo=a.get("repo"),
                paths=a.get("paths"),
                worktree=a.get("worktree") or "",
                note=a.get("note"),
            ),
        ),
    ),
    "kanban_update": (
        "Update status/note/mr/link/report/title/description; lane (orchestrator/owner only); parent_id=0 "
        "detaches. Assignee updates extend "
        "the lease; 'paused' only via kanban_pause. done is blocked by an open/failed GitLab MR "
        "unless force=true + note; blocking needs blocker_kind unless force=true. status=human + note: ask a person. "
        "op_id = safe retry. "
        "release: '' removes; an epic answers release_offer (with_children adds them). due_date: '' clears.",
        {
            **S(
                id=INT,
                agent=STR,
                status=STATUS,
                note=STR,
                mr=STR,
                link=STR,
                report=STR,
                assignee=STR,
                lane=STR,
                title=STR,
                description=STR,
                parent_id=INT,
                op_id=STR,
                full={"type": "boolean"},
                force={"type": "boolean"},
                repo=STR,
                paths={"type": "array", "items": STR},
                type=TYPE,
                add_depends_on={"type": "array", "items": INT},
                remove_depends_on={"type": "array", "items": INT},
                worktree=STR,
                blocker_kind={"type": "string", "enum": list(k.BLOCKER_KINDS)},
                release=STR,
                with_children={"type": "boolean"},
                due_date=STR,
            ),
            "required": ["id", "agent"],
        },
        lambda a: _shaped(
            a,
            k.update(
                a["id"],
                a["agent"],
                a.get("status"),
                a.get("note"),
                a.get("mr"),
                a.get("report"),
                a.get("assignee"),
                op_id=a.get("op_id"),
                link=a.get("link"),
                lane=a.get("lane"),
                force=_flag(a, "force"),
                repo=a.get("repo"),
                paths=a.get("paths"),
                type=a.get("type"),
                worktree=a.get("worktree"),
                blocker_kind=a.get("blocker_kind"),
                **({"release": a["release"]} if a.get("release") is not None else {}),
                **({"with_children": True} if _flag(a, "with_children") else {}),
                **{
                    f: a[f]
                    for f in ("title", "description", "parent_id", "add_depends_on", "remove_depends_on", "due_date")
                    if a.get(f) is not None
                },
            ),
        ),
    ),
    "kanban_pause": (
        "Pause your claimed/in_progress task (429/quota). until: 'HH:MM', ISO datetime or '+30m' "
        "(<=7 days); returns to todo with resume_hint=you.",
        {**S(id=INT, agent=STR, until=STR, note=STR, op_id=STR), "required": ["id", "agent", "until"]},
        lambda a: k.pause(a["id"], a["agent"], a["until"], a.get("note"), op_id=a.get("op_id")),
    ),
    "kanban_heartbeat": (
        "Alive ping (<=10 min apart); extends your lease on task_id.",
        {**S(agent=STR, task_id=INT, note=STR), "required": ["agent"]},
        lambda a: k.heartbeat(a["agent"], a.get("task_id"), a.get("note")),
    ),
    "kanban_agents": (
        "Agents and stale flag ('*' = all boards); hides those idle >24h with no open task unless all=true.",
        S(board=STR, all={"type": "boolean"}, full={"type": "boolean"}),
        lambda a: [
            (a_ if _flag(a, "full") else k.compact_agent(a_))
            for a_ in k.agents(board=a.get("board") or BOARD)
            if _flag(a, "all") or _flag(a, "full") or not k.agent_is_idle(a_)
        ],
    ),
    "kanban_context": (
        "Server version, resolved board, lanes, roles, event_cursor (first `since` for kanban_list).",
        S(board=STR),
        lambda a: _context(a.get("board")),
    ),
    "kanban_attach": (
        "Upload an image (png/jpeg/gif/webp) to a task, get the markdown to embed. path = a file on this "
        "machine, or data_base64.",
        {**S(id=INT, path=STR, data_base64=STR), "required": ["id"]},
        _attach,
    ),
    "kanban_render": (
        "How the board will render markdown text: the parsed tree plus lint warnings. No side effects.",
        {**S(text=STR), "required": ["text"]},
        _render,
    ),
    "kanban_doc_list": (
        "The board's shared docs (plans, decisions, notes) without text: {docs,total}. Active unless status. "
        "query searches the text too and adds matching lines.",
        S(
            board=STR,
            kind={"type": "string", "enum": list(k.DOC_KINDS)},
            status={"type": "string", "enum": [*k.DOC_STATUSES, "all"]},
            task_id=INT,
            query=STR,
            limit=INT,
            offset=INT,
        ),
        _doc_list,
    ),
    "kanban_doc_get": (
        "One doc; a long one returns its outline: then ask for a section (number or title) or full=true. "
        "work = its open tasks. history=true: its revisions instead (read one with rev).",
        {
            **S(slug=STR, board=STR, section=STR, full={"type": "boolean"}, rev=INT, history={"type": "boolean"}),
            "required": ["slug"],
        },
        _doc_get,
    ),
    "kanban_doc_write": (
        "Create or change a doc (slug: a-z 0-9 dash). Text: body (replacing needs base_rev = the rev you read), "
        "edits (each old occurs exactly once) or append. superseded_by = the replacement's slug.",
        {
            **S(
                slug=STR,
                agent=STR,
                board=STR,
                title=STR,
                kind={"type": "string", "enum": list(k.DOC_KINDS)},
                body=STR,
                edits={"type": "array", "items": {**S(old=STR, new=STR), "required": ["old", "new"]}},
                append=STR,
                base_rev=INT,
                summary=STR,
                status={"type": "string", "enum": list(k.DOC_STATUSES)},
                superseded_by=STR,
                tasks={"type": "array", "items": INT},
                remove_tasks={"type": "array", "items": INT},
                op_id=STR,
            ),
            "required": ["slug", "agent"],
        },
        _doc_write,
    ),
    "kanban_release_list": (
        "The roadmap: releases by target date with progress, blocked, late. Cancelled only with status.",
        S(board=STR, status={"type": "string", "enum": [*k.RELEASE_STATUSES, "all"]}),
        lambda a: k.list_releases(board=a.get("board") or BOARD, status=a.get("status")),
    ),
    "kanban_release_show": (
        "One release: counts per status and open cards (full=true: all); waits_for = dependencies outside it.",
        {**S(release=STR, board=STR, full={"type": "boolean"}), "required": ["release"]},
        _release_get,
    ),
    "kanban_release_write": (
        "Create (create=true) or change a release. name renames; dates YYYY-MM-DD; tasks/remove_tasks move "
        "cards (one release each). released with open cards needs force.",
        {
            **S(
                release=STR,
                agent=STR,
                board=STR,
                create={"type": "boolean"},
                name=STR,
                start_date=STR,
                target_date=STR,
                status={"type": "string", "enum": list(k.RELEASE_STATUSES)},
                goal=STR,
                doc=STR,
                tasks={"type": "array", "items": INT},
                remove_tasks={"type": "array", "items": INT},
                with_children={"type": "boolean"},
                force={"type": "boolean"},
                op_id=STR,
            ),
            "required": ["release", "agent"],
        },
        _release_write,
    ),
}


# Authorization class of every tool (see authz): the board-level check lives in core, under the principal the
# caller runs as (`with authz.use(p):`; the MCP HTTP entry point sets it per request, stdio has none and is
# denied under KANBAN_AUTH=required). "any" = any authenticated principal. tests/test_authz_routes.py fails
# when a tool is added without an entry here.
TOOL_AUTH = {
    "kanban_list": "read",
    "kanban_get": "read",
    "kanban_add": "write",
    "kanban_claim": "write",
    "kanban_update": "write",
    "kanban_pause": "write",
    "kanban_heartbeat": "write",
    "kanban_agents": "read",
    "kanban_context": "any",
    "kanban_attach": "write",
    "kanban_render": "any",
    "kanban_doc_list": "read",
    "kanban_doc_get": "read",
    "kanban_doc_write": "write",
    "kanban_release_list": "read",
    "kanban_release_show": "read",
    "kanban_release_write": "write",
}


# Keys that hold epoch seconds (REAL in the DB). MCP callers get whole seconds; the DB, CLI and web
# API keep the float. Only these keys are rounded, never other numbers.
TS_KEYS = frozenset(
    {"ts", "created_at", "updated_at", "last_seen", "lease_expires_at", "paused_until", "reaped_at", "checked_at"}
)


def _whole_seconds(x):
    if isinstance(x, dict):
        return {k_: int(v) if k_ in TS_KEYS and type(v) is float else _whole_seconds(v) for k_, v in x.items()}
    if isinstance(x, list):
        return [_whole_seconds(v) for v in x]
    return x


def tool_text(out):
    """Tool result text: minified JSON with integer-second timestamps (token-cheap for agents)."""
    return dumps(_whole_seconds(out))


def dumps(x):
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"), default=str)


def message(id_, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": id_}
    msg["error" if error else "result"] = error or result
    return msg


def reply(id_, result=None, error=None):
    sys.stdout.write(dumps(message(id_, result, error)) + "\n")
    sys.stdout.flush()


def handle(req):
    """Answer one stdio message on stdout."""
    return dispatch(req, lambda *a, **kw: reply(*a, **kw))


def dispatch(req, reply, *, local_fs=True):
    """Run one JSON-RPC message; `reply(id, result=None, error=None)` receives the single answer. The
    stdio loop prints it, the HTTP endpoint (mcp_http) returns it as the response body.
    `local_fs=False` (the HTTP endpoint) refuses tools that would read a file of this process."""
    m, id_, p = req.get("method"), req.get("id"), req.get("params") or {}
    _LOCAL_FS.on = local_fs
    if id_ is None:
        # JSON-RPC notification (or an id-less request): never answered, and
        # never dispatched — a tools/call without id must not mutate state.
        return
    if m == "initialize":
        requested = p.get("protocolVersion")
        return reply(
            id_,
            {
                "protocolVersion": requested if requested in SUPPORTED else SUPPORTED[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "kanban", "version": __version__},
            },
        )
    if m == "tools/list":
        return reply(
            id_, {"tools": [{"name": n, "description": d, "inputSchema": s} for n, (d, s, _) in TOOLS.items()]}
        )
    if m == "tools/call":
        name, args = p.get("name"), p.get("arguments") or {}
        if name not in TOOLS:
            return reply(id_, error={"code": -32602, "message": f"unknown tool {name}"})
        try:
            out = TOOLS[name][2](args)
            return reply(id_, {"content": [{"type": "text", "text": tool_text(out)}]})
        except Exception as e:  # tool errors are results, not protocol errors
            text = rpc.public_text(e)
            if text is None:
                rpc.log_internal(f"tool {name}", e)
                text = "internal"
            return reply(id_, {"content": [{"type": "text", "text": f"error: {text}"}], "isError": True})
    if m == "ping":
        return reply(id_, {})
    reply(id_, error={"code": -32601, "message": f"method not found: {m}"})


def main():
    global BOARD, BOARD_SOURCE, REMOTE, k
    BOARD, BOARD_SOURCE = boards.resolve()
    from agent_kanban.client import remote

    try:
        rc = remote.from_config()
    except (ValueError, RuntimeError) as e:
        sys.stderr.write(f"agent-kanban mcp: {e}\n")
        sys.exit(1)
    if rc is not None:  # stdio proxy: the same tools, the data lives on the server
        REMOTE = k = rc
    where = f"remote={rc.url}" if rc is not None else f"db={_db.describe()}"
    sys.stderr.write(f"agent-kanban mcp {__version__}: board={BOARD} ({BOARD_SOURCE}) {where}\n")
    sys.stderr.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            handle(json.loads(line))
        except Exception as e:
            reply(None, error={"code": -32700, "message": str(e)})


if __name__ == "__main__":
    main()

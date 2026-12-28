"""`POST /api/rpc`: the remote-client entry point.

A client (remote.RemoteCore: CLI, MCP stdio proxy, hooks, plugin) sends
`{"fn": "<name>", "args": [...], "kwargs": {...}, "board": "<its default board>"}` and gets the function's
JSON value back. The function runs in-process under the caller's principal, so every authorization
check is the one already enforced inside core/boards; this module only decides WHICH functions are
callable and maps their errors to HTTP statuses.

The whitelist is exactly what cli.py, mcp_server.py and hooks.py call on core/boards for task work.
Operator commands (gc, migrate, doctor, service, serve, mr-sync) touch the database
directly and are NOT here: they are refused client-side in remote mode (remote.LOCAL_ONLY_COMMANDS).
tests/test_remote_surface.py fails when those files start calling something that is neither listed
here nor declared local.

The `board` field carries the client's resolved default (from .agent-kanban.toml / git / KANBAN_BOARD):
inside a call `boards.resolve()` never consults the server's own environment or cwd.

Stdlib only; core/boards/authz are imported lazily so that the client side (which imports this module
for the name tables) stays light.
"""

import json

# ---- name tables (client and server) ------------------------------------------------------------

# core functions callable remotely
CORE = (
    "add_task",
    "claim",
    "update",
    "set_blocker_kind",
    "pause",
    "heartbeat",
    "add_event",
    "get_task",
    "read_task",
    "list_tasks",
    "count_tasks",
    "agents",
    "context",
    "needs_me",
    "board_view",
    "last_event_id",
    "worktree_bindings",
    "list_docs",
    "get_doc",
    "write_doc",
    "list_revisions",
    "delete_doc",
    "list_releases",
    "get_release",
    "write_release",
)
# boards functions (wire name "boards.<fn>")
BOARDS = ("list_boards", "add_lane", "set_wip", "list_wip", "rename_board", "update_board")
# server-side composites that keep a hook to ONE round trip (defined below)
HOOK = ("hook_touch", "hook_session_end")

WHITELIST = frozenset(CORE + HOOK + tuple(f"boards.{n}" for n in BOARDS))

# Whitelisted functions that never mutate: the remote client retries these (and any call carrying an
# op_id, which the server applies at most once) automatically on a 5xx. Writes without an op_id are
# never retried blindly. Pinned against WHITELIST/core by tests/test_remote_surface.py.
READ_ONLY = frozenset(
    {
        "get_task",
        "read_task",
        "list_tasks",
        "count_tasks",
        "agents",
        "context",
        "needs_me",
        "board_view",
        "last_event_id",
        "worktree_bindings",
        "list_docs",
        "get_doc",
        "list_revisions",
        "list_releases",
        "get_release",
        "boards.list_boards",
        "boards.list_wip",
    }
)

# Where each whitelisted function's op_id sits in its positional args (the client reads it back out of
# an RPC envelope to report it on a failure). Pinned against core's signatures by the surface test.
OP_ID_ARG = {"add_task": 8, "claim": 4, "update": 10, "pause": 4, "write_doc": 3, "write_release": 3}

# pure helpers (formatting, constants) the clients run locally on the values they got back
LOCAL_PURE = {
    "core": frozenset(
        {
            "compact",
            "preview_descriptions",
            "project_fields",
            "compact_list_item",
            "list_table",
            "check_new_status",
            "agent_is_idle",
            "compact_agent",
            "dumps",
            "STATUSES",
            "NEW_STATUSES",
            "TYPES",
            "BLOCKER_KINDS",
            "DOC_KINDS",
            "DOC_STATUSES",
            "RELEASE_STATUSES",
            "LIST_PAGE_DEFAULT",
        }
    ),
    "boards": frozenset({"resolve"}),
}
# Calls whose result depends on the caller's DEFAULT board when no `board` is passed: the client sends
# the board it resolved (heartbeat: only for presence-only calls, see core.heartbeat).
NEEDS_DEFAULT_BOARD = frozenset(
    (
        "add_task claim list_tasks count_tasks agents context heartbeat list_docs get_doc write_doc "
        "list_revisions delete_doc list_releases get_release write_release"
    ).split()
)

MISSING_BOARD = "no board given: pass `board` (the client resolves it from .agent-kanban.toml, git or KANBAN_BOARD)"


def public_text(e):
    """The text of exception `e` that may be shown to a remote caller, or None when it must not be:
    a ValueError (PermissionDenied is one) carries a message written for the user; a Postgres DataError
    (a value the database rejected) becomes a fixed text; anything else is internal (SQL, object names,
    paths) and the caller gets nothing. Names are compared, so the client side never imports psycopg."""
    if isinstance(e, ValueError):
        return str(e)
    for c in type(e).__mro__:
        if c.__name__ == "DataError" and c.__module__.split(".")[0] == "psycopg":
            return "invalid value"
    return None


def log_internal(where, e):
    """Server log line for an error the caller is not told about: the exception type only (its text can
    carry SQL, and the call arguments can carry task text)."""
    import sys

    print(f"agent-kanban: {where} failed: {type(e).__name__}", file=sys.stderr, flush=True)


class UnknownFunction(LookupError):
    """fn is not in the whitelist (HTTP 404)."""


# ---- composites ---------------------------------------------------------------------------------


def hook_touch(agent, task_id, mr_urls=None, note=None, heartbeat=True):
    """What the post-tool-use hook does, in one call: if `agent` still holds the open task, attach the
    MR/PR urls and (when `heartbeat`) heartbeat it. -> {"held": bool, "done": ["mr", "heartbeat"]}."""
    from agent_kanban import core

    if not _held(core, agent, task_id):
        return {"held": False, "done": []}
    done = []
    for u in mr_urls or []:
        core.update(task_id, agent, mr=u)
        done.append("mr")
    if heartbeat:
        core.heartbeat(agent, task_id, note=note)
        done.append("heartbeat")
    return {"held": True, "done": done}


def hook_session_end(agent, task_id, reason="unknown"):
    """The session-end hook in one call: note that the session ended, if the agent still holds the task."""
    from agent_kanban import core

    if not _held(core, agent, task_id):
        return {"held": False}
    core.add_event(task_id, agent, "session_end", f"session ended ({reason})")
    return {"held": True}


def _held(core, agent, task_id):
    t = core.get_task(task_id, events_limit=1)
    return bool(t) and t["status"] not in ("done", "cancelled") and t["assignee"] == agent


# ---- dispatch -----------------------------------------------------------------------------------


def _target(fn):
    from agent_kanban import core
    from agent_kanban.core import boards

    if fn in HOOK:
        return globals()[fn]
    if fn.startswith("boards."):
        return getattr(boards, fn[len("boards.") :])
    if fn == "get_task":  # over the wire it is a read: every client sees archived tasks, however old it is
        fn = "read_task"
    return getattr(core, fn)


def invoke(fn, args, kwargs, board, source=None):
    """Call whitelisted `fn` in the current principal's context and return its value. Raises
    UnknownFunction (not whitelisted) or ValueError (bad shape/arguments; core's own ValueErrors and
    authz.PermissionDenied pass through)."""
    import inspect

    from agent_kanban.core import boards

    if not isinstance(fn, str) or fn not in WHITELIST:
        raise UnknownFunction(fn if isinstance(fn, str) else "?")
    if args is None:
        args = []
    if kwargs is None:
        kwargs = {}
    if not isinstance(args, list) or not isinstance(kwargs, dict):
        raise ValueError("args must be a list and kwargs an object")
    if board is not None and not isinstance(board, str):
        raise ValueError("board must be a string")
    target = _target(fn)
    try:
        given = inspect.signature(target).bind(*args, **kwargs)
    except TypeError as e:
        raise ValueError(f"bad arguments for {fn}: {e}") from None
    if fn == "add_task":
        from agent_kanban import core

        core.check_new_status(given.arguments.get("status", "todo"), handing_out=True)
    if not isinstance(source, str) or not source or len(source) > 40:
        source = "client"  # where the client found its board (env, toml, git...): informational only
    with boards.request_board(board or None, source, MISSING_BOARD):
        return target(*args, **kwargs)


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def authenticate_machine(h):
    """The principal of a machine request (RPC, /mcp): a bearer token. Returns (ok, principal); on
    not-ok the response (401/429) was already sent. With KANBAN_AUTH=required a session cookie is NOT
    accepted here (these endpoints are for tokens); with auth off, no credentials means SYSTEM like
    every other local caller, and a presented token must still be valid."""
    from agent_kanban.auth import authlimit, authz

    if authz.mode() == "required":
        p = authz.current()
        if p is None or p.kind != "token":
            from agent_kanban.server.routes import oauth as oauth_routes

            h._send(401, '{"error":"a bearer token is required"}', headers=oauth_routes.challenge_headers(h))
            return False, None
        return True, p
    if not h.headers.get("Authorization"):
        return True, None
    try:
        p = authlimit.authenticate(h, cookie=False)
    except authlimit.Blocked as e:
        h._send(429, e.body())
        return False, None
    if p is None:
        h._send(401, '{"error":"authentication required"}')
        return False, None
    return True, p


def _error(h, e):
    """HTTP answer for an exception from invoke(). A hidden object answers exactly like a missing one
    (400 with core's identical text), so nothing tells them apart; the same mapping as the web writes."""
    from agent_kanban.auth import authz

    if isinstance(e, UnknownFunction):
        return h._send(404, json.dumps({"error": f"unknown function {e.args[0]!r}"}))
    if isinstance(e, authz.AuthRequired):
        return h._send(401, '{"error":"authentication required"}')
    if isinstance(e, authz.PermissionDenied):
        return h._send(400 if e.hidden else 403, json.dumps({"error": str(e)}))
    text = public_text(e)
    return h._send(400, json.dumps({"error": text if text is not None else "internal"}))


def serve(h, raw):
    """Handler for POST /api/rpc (server.py hands over the raw body)."""
    from contextlib import nullcontext

    from agent_kanban.auth import authz

    ok, principal = authenticate_machine(h)
    if not ok:
        return
    try:
        req = json.loads(raw or b"{}")
        if not isinstance(req, dict):
            raise ValueError("request must be a JSON object")
    except ValueError:
        return h._send(400, '{"error":"body must be a JSON object"}')
    try:
        with authz.use(principal) if principal is not None else nullcontext():
            out = invoke(req.get("fn"), req.get("args"), req.get("kwargs"), req.get("board"), req.get("source"))
        body = dumps(out)
    except (ValueError, UnknownFunction) as e:  # PermissionDenied is a ValueError
        return _error(h, e)
    except Exception as e:
        if public_text(e) is not None:  # a DataError: the caller sent a value Postgres refuses
            return _error(h, e)
        log_internal("rpc", e)
        return h._send(500, '{"error":"internal"}')
    h._send(200, body)

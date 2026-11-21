"""Whole-board payloads: the web board, the owner inbox (needs_me) and the context snapshot."""

from agent_kanban import config
from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards
from agent_kanban.core._base import OPEN, STALE_SECS, STATUSES
from agent_kanban.core.presence import agents
from agent_kanban.core.reaper import _session
from agent_kanban.core.tasks import HYDRATE_STMTS, _hydrate, _hydrate_stmts, _Hydration, _task_filter, list_tasks
from agent_kanban.storage import db as _db
from agent_kanban.storage.db import LATEST_SCHEMA


def _board_tasks_capped(board, lane, assignee, q, closed_days, closed_limit):
    """All open tasks plus a bounded slice of closed ones -> (tasks, closed_truncated).
    One snapshot, so the truncated flag agrees with the rows returned."""
    closed_states = [s for s in STATUSES if s not in OPEN]
    with _session(write=False) as c:
        fsql, fa = _task_filter(boards.resolve(board)[0], lane, assignee, q)
        where = f"status = ANY(%s::text[]){fsql}"
        args = [closed_states, *fa]
        if closed_days:
            closed_where, closed_args = where + " AND updated_at >= %s", [*args, _k._now() - float(closed_days) * 86400]
        else:
            closed_where, closed_args = where, args
        open_cur, total_cur, closed_cur = c.batch(
            (f"SELECT * FROM tasks WHERE status = ANY(%s::text[]){fsql} ORDER BY priority, id", [list(OPEN), *fa]),
            (f"SELECT COUNT(*) AS n FROM tasks WHERE {where}", args),
            (
                f"SELECT * FROM tasks WHERE {closed_where} ORDER BY updated_at DESC, id DESC LIMIT %s",
                [*closed_args, max(1, int(closed_limit))],
            ),
        )
        open_rows = [dict(r) for r in open_cur]
        total = total_cur.fetchone()["n"]
        closed_rows = [dict(r) for r in closed_cur]
        rows = open_rows + closed_rows
        _hydrate(c, rows)
        return rows, total > len(closed_rows)


def board_view(board="*", include_closed=True, lane=None, assignee=None, q=None, closed_days=None, closed_limit=None):
    """Web board payload. With include_closed and closed_limit set, closed tasks are
    bounded: those updated within closed_days (None/0 = no time window), newest
    first, at most closed_limit; closed_truncated says whether older ones were left out."""
    truncated = False
    if include_closed and closed_limit is not None:
        tasks, truncated = _board_tasks_capped(board, lane, assignee, q, closed_days, closed_limit)
    else:
        tasks = list_tasks(lane=lane, assignee=assignee, include_closed=include_closed, board=board, q=q)
    return {
        "board": board,
        "statuses": STATUSES,
        "tasks": tasks,
        "closed_truncated": truncated,
        "agents": agents(board=board),
        "stale_secs": STALE_SECS,
        "now": _k._now(),
    }


def needs_me(board="*"):
    """Owner inbox: owner-lane decisions, blocked tasks, recent reaps, stale holders, stuck Jira pushes."""
    b = boards.resolve(board)[0]
    # Presence is per (board, name): an agent that went quiet on board A while
    # heart-beating on board B only strands the tasks it holds on A.
    stale = {(a["board"], a["name"]): a for a in agents(board=b) if a["stale"]}
    holders = sorted(stale)
    with _session(write=False) as c:
        now = _k._now()
        w0, a0 = authz.read_filter("board")
        s, sa = authz.task_scope()
        w, a = w0 + s, [*a0, *sa]
        if b != "*":
            w, a = w + " AND board=%s", [*a, b]
        # The jira_sync query aliases tasks as t: same param list, t-qualified predicates.
        wJ = authz.read_filter("t.board")[0] + authz.task_scope(alias="t")[0]
        if b != "*":
            wJ += " AND t.board=%s"
        # Round trip 1: every group of tasks. Round trip 2: hydration for all of them + blocked notes.
        curs = c.batch(
            (
                f"SELECT * FROM tasks WHERE lane='owner' AND status NOT IN ('done','cancelled'){w} ORDER BY priority, id",
                a,
            ),
            (f"SELECT * FROM tasks WHERE status='blocked'{w} ORDER BY priority, id", a),
            # Lease-expiry no longer clears status/assignee (see _reap_at): "reaped"
            # here means "lease lapsed recently and the task is still sitting with
            # its (possibly unresponsive) assignee", not "returned to the pool".
            (
                "SELECT * FROM tasks WHERE reaped_at IS NOT NULL AND reaped_at > %s "
                f"AND status IN ('claimed','in_progress','waiting_ci') AND assignee != ''{w} ORDER BY reaped_at DESC",
                [now - 86400] + a,
            ),
            # Anchors whose Jira push is stuck. The sync columns ride along under
            # _jira_* aliases, so this stays inside round trip 1. Scope/board predicates are
            # t-qualified (jira_sync has neither column).
            (
                "SELECT t.*, j.state AS _jira_state, j.last_error_code AS _jira_code, j.issue_key AS _jira_key "
                "FROM tasks t JOIN jira_sync j ON j.task_id = t.id "
                f"WHERE j.state IN ('waiting_user','failed'){wJ} ORDER BY t.priority, t.id",
                [*a0, *sa] + ([b] if b != "*" else []),
            ),
            *(
                (
                    "SELECT * FROM tasks WHERE assignee=%s AND status = ANY(%s::text[]) AND board=%s"
                    + s
                    + " ORDER BY priority, id",
                    [name, list(OPEN), bname, *sa],
                )
                for bname, name in holders
            ),
        )
        groups = [[dict(r) for r in cur] for cur in curs]
        owner_todo, blocked_rows, reaped_rows, jira_pending, *held_groups = groups
        ids = sorted({d["id"] for g in groups for d in g})
        if ids:
            blocked_ids = [d["id"] for d in blocked_rows]
            hcurs = c.batch(
                *_hydrate_stmts(ids),
                # a blocked task's last non-empty note
                (
                    "SELECT DISTINCT ON (task_id) task_id, message FROM events "
                    "WHERE task_id = ANY(%s::bigint[]) AND message != '' ORDER BY task_id, id DESC",
                    (blocked_ids,),
                ),
                last=True,
            )
            hyd = _Hydration(hcurs[:HYDRATE_STMTS], ids)
            last_note = {r["task_id"]: r["message"] for r in hcurs[HYDRATE_STMTS]}
        else:
            c.commit()
            hyd, last_note = _Hydration([[]] * HYDRATE_STMTS, []), {}
        for g in groups:
            for d in g:
                hyd.apply(d, deps=False)
        for t in jira_pending:
            t["jira"] = {
                "state": t.pop("_jira_state"),
                "last_error_code": t.pop("_jira_code"),
                "issue_key": t.pop("_jira_key"),
            }
        blocked = []
        for t in blocked_rows:
            t["stale"] = False
            t["last_note"] = last_note.get(t["id"], "")
            blocked.append(t)
        # reaped_at recency alone isn't enough: a plain note/update by the
        # assignee renews lease_expires_at without clearing reaped_at, so
        # without this the task would keep showing as stale here for up
        # to 24h after it already recovered.
        reaped = [t for t in reaped_rows if t["stale"]]
        stale_holders = [
            {"agent": name, "board": bname, "last_seen": stale[(bname, name)]["last_seen"], "tasks": held}
            for (bname, name), held in zip(holders, held_groups)
            if held
        ]
    # The groups overlap - a blocked task can also be an anchor whose Jira push is stuck, a reaped
    # one can still be held by a stale agent - so the total counts the distinct tasks, not the
    # sum of the group sizes.
    seen = {t["id"] for t in owner_todo}
    seen.update(t["id"] for t in blocked)
    seen.update(t["id"] for t in reaped)
    seen.update(t["id"] for t in jira_pending)
    for h in stale_holders:
        seen.update(t["id"] for t in h["tasks"])
    return {
        "board": b,
        "owner_todo": owner_todo,
        "blocked": blocked,
        "reaped": reaped,
        "stale_holders": stale_holders,
        "jira_pending": jira_pending,
        "total": len(seen),
        "now": now,
    }


def board():
    """Alias for board_view()."""
    return board_view()


def context(board=None):
    """Server/CLI context snapshot: version, db, schema, resolved board, lanes, roles, and
    event_cursor (current max events.id: where a `list_tasks(since=...)` monitor starts)."""
    from agent_kanban import __version__

    principal = authz.effective()
    b, source = boards.resolve(board)
    readable = b == "*" or authz.board_role(b, principal) is not None
    with _session(write=False) as c:
        lanes_cur, cursor_cur = c.batch(
            boards.lanes_stmt(b), ("SELECT COALESCE(MAX(id), 0) AS n FROM events", None), last=True
        )
        lanes = boards.parse_lanes(lanes_cur) if readable and b != "*" else list(boards.DEFAULT_LANES)
        event_cursor = cursor_cur.fetchone()["n"]
    return {
        "version": __version__,
        "db": _db.describe() if principal.kind == "system" else "",  # the DB host is for operators only
        "schema_version": LATEST_SCHEMA,
        "board": b,
        "board_source": source,
        "lanes": lanes,
        "event_cursor": event_cursor,
        "roles": {
            "orchestrator": config.setting("roles", "orchestrator", ["MAIN"], cast=None),
            "owner": config.setting("roles", "owner", ["OWNER"], cast=None),
        },
    }

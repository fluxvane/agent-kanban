"""Whole-board payloads: the web board, the owner inbox (needs_me) and the context snapshot."""

from agent_kanban import config
from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards
from agent_kanban.core._base import ACTIVE, NOT_A_NOTE_SQL, OPEN, STALE_SECS, STATUSES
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
    """Web board payload: every open task, the backlog included (the page shows it on its own tab).
    With include_closed and closed_limit set, closed tasks are
    bounded: those updated within closed_days (None/0 = no time window), newest
    first, at most closed_limit; closed_truncated says whether older ones were left out."""
    truncated = False
    if include_closed and closed_limit is not None:
        tasks, truncated = _board_tasks_capped(board, lane, assignee, q, closed_days, closed_limit)
    else:
        tasks = list_tasks(
            lane=lane, assignee=assignee, include_closed=include_closed, board=board, q=q, include_backlog=True
        )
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
    """Owner inbox: tasks handed to a person (status human, with the question that came with it), owner-lane
    decisions, blocked tasks, recent reaps, stale holders.
    The backlog is not waiting on anyone: nothing parked there shows up here."""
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
        # Round trip 1: every group of tasks. Round trip 2: hydration for all of them + blocked notes.
        curs = c.batch(
            (
                "SELECT * FROM tasks WHERE lane='owner' AND status NOT IN ('backlog','human','done','cancelled')"
                f"{w} ORDER BY priority, id",
                a,
            ),
            (f"SELECT * FROM tasks WHERE status='blocked'{w} ORDER BY priority, id", a),
            (f"SELECT * FROM tasks WHERE status='human'{w} ORDER BY priority, id", a),
            # Lease-expiry no longer clears status/assignee (see _reap_at): "reaped"
            # here means "lease lapsed recently and the task is still sitting with
            # its (possibly unresponsive) assignee", not "returned to the pool".
            (
                "SELECT * FROM tasks WHERE reaped_at IS NOT NULL AND reaped_at > %s "
                f"AND status IN ('claimed','in_progress','waiting_ci') AND assignee != ''{w} ORDER BY reaped_at DESC",
                [now - 86400] + a,
            ),
            *(
                (
                    "SELECT * FROM tasks WHERE assignee=%s AND status = ANY(%s::text[]) AND board=%s"
                    + s
                    + " ORDER BY priority, id",
                    [name, [s_ for s_ in ACTIVE if s_ != "human"], bname, *sa],  # human: waits for you, not for it
                )
                for bname, name in holders
            ),
        )
        groups = [[dict(r) for r in cur] for cur in curs]
        owner_todo, blocked_rows, human, reaped_rows, *held_groups = groups
        ids = sorted({d["id"] for g in groups for d in g})
        if ids:
            blocked_ids = [d["id"] for d in blocked_rows]
            hcurs = c.batch(
                *_hydrate_stmts(ids),
                # a blocked task's last non-empty note
                (
                    "SELECT DISTINCT ON (task_id) task_id, message FROM events "
                    "WHERE task_id = ANY(%s::bigint[]) AND message != '' "
                    f"AND kind NOT IN {NOT_A_NOTE_SQL} ORDER BY task_id, id DESC",
                    (blocked_ids,),
                ),
                # the question a task was handed over with (none when it was created or moved here by hand)
                (
                    "SELECT DISTINCT ON (task_id) task_id, message FROM events "
                    "WHERE task_id = ANY(%s::bigint[]) AND kind='status:human' ORDER BY task_id, id DESC",
                    ([d["id"] for d in human],),
                ),
                last=True,
            )
            hyd = _Hydration(hcurs[:HYDRATE_STMTS], ids)
            last_note = {r["task_id"]: r["message"] for r in hcurs[HYDRATE_STMTS]}
            questions = {r["task_id"]: r["message"] for r in hcurs[HYDRATE_STMTS + 1]}
        else:
            c.commit()
            hyd, last_note, questions = _Hydration([[]] * HYDRATE_STMTS, []), {}, {}
        for g in groups:
            for d in g:
                hyd.apply(d, deps=False)
        for t in human:
            t["question"] = questions.get(t["id"], "")
        blocked = []
        for t in blocked_rows:
            t["stale"] = False
            t["blocked_by"] = hyd.deps[t["id"]][2]  # unfinished dependencies: a card waiting on another card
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
    # The groups overlap - a blocked task can also be reaped or still held by a
    # stale agent - so the total counts the distinct tasks, not the sum of the
    # group sizes.
    seen = {t["id"] for t in (*human, *owner_todo)}
    seen.update(t["id"] for t in blocked)
    seen.update(t["id"] for t in reaped)
    for h in stale_holders:
        seen.update(t["id"] for t in h["tasks"])
    return {
        "board": b,
        "human": human,
        "owner_todo": owner_todo,
        "blocked": blocked,
        "reaped": reaped,
        "stale_holders": stale_holders,
        "total": len(seen),
        "now": now,
    }


def board():
    """Alias for board_view()."""
    return board_view()


def context(board=None):
    """Server/CLI context snapshot: version, db, schema, resolved board, lanes, roles,
    event_cursor (current max events.id: where a `list_tasks(since=...)` monitor starts) and
    open_tasks (how many tasks `list_tasks()` would return for this board and caller)."""
    from agent_kanban import __version__

    principal = authz.effective()
    b, source = boards.resolve(board)
    readable = b == "*" or authz.board_role(b, principal) is not None
    with _session(write=False) as c:
        fsql, fa = _task_filter(b, None, None, None)
        lanes_cur, cursor_cur, open_cur = c.batch(
            boards.lanes_stmt(b),
            ("SELECT COALESCE(MAX(id), 0) AS n FROM events", None),
            (f"SELECT COUNT(*) AS n FROM tasks WHERE status = ANY(%s::text[]){fsql}", [list(ACTIVE), *fa]),
            last=True,
        )
        lanes = boards.parse_lanes(lanes_cur) if readable and b != "*" else list(boards.DEFAULT_LANES)
        event_cursor = cursor_cur.fetchone()["n"]
        open_tasks = open_cur.fetchone()["n"]
    return {
        "version": __version__,
        "db": _db.describe() if principal.kind == "system" else "",  # the DB host is for operators only
        "schema_version": LATEST_SCHEMA,
        "board": b,
        "board_source": source,
        "lanes": lanes,
        "event_cursor": event_cursor,
        "open_tasks": open_tasks,
        "roles": {
            "orchestrator": config.setting("roles", "orchestrator", ["MAIN"], cast=None),
            "owner": config.setting("roles", "owner", ["OWNER"], cast=None),
        },
    }

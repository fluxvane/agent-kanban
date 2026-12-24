"""Read-only history: closed (done/cancelled) tasks, merging the live tables with
tasks `gc.py` has already archived into the `task_archive` table.
Nothing here deletes, modifies, or writes anything — it only reads, so gc's
retention keeps working exactly as before and closed work stays queryable
here regardless of how long ago it was archived out of the live tables.
"""

import json

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import boards as _boards
from agent_kanban.core import links as _links
from agent_kanban.core._base import CLOSED

# The archived side is cut with the very key the merge sorts by: the task's `updated_at` (`created_at`
# when it has none), read out of the archived payload. Cutting by `closed_at` instead - a different
# key - drops rows the merge would have shown and keeps rows it would not.
_ARCHIVE_ORDER = (
    "COALESCE("
    " CASE WHEN jsonb_typeof(payload::jsonb #> '{task,updated_at}') = 'number'"
    "  THEN (payload::jsonb #> '{task,updated_at}')::float8 END,"
    " CASE WHEN jsonb_typeof(payload::jsonb #> '{task,created_at}') = 'number'"
    "  THEN (payload::jsonb #> '{task,created_at}')::float8 END,"
    " 0) DESC, task_id DESC"
)


_EVENT_KEYS = ("agent", "kind", "message", "ts")


def archived_task(task_id, events_limit=30):
    """One archived task in the shape of a live one (core.get_task) plus `archived: True`, or None when it is not
    in the archive, or on a board or in a scope the caller may not see. Row and hydration share one round trip.
    What gc deletes with the task is read from the snapshot (events, MR state) or empty (dependencies)."""
    tid = int(task_id)
    limit = max(1, min(int(events_limit), 1000))
    rf, ra = authz.read_filter("board")
    ss, sa = authz.archive_scope()
    with k._session(write=False) as c:
        curs = c.batch(
            (f"SELECT board, payload FROM task_archive WHERE task_id=%s{rf}{ss}", (tid, *ra, *sa)),
            *k._hydrate_stmts([tid]),
            k._docs_stmt(tid),
            last=True,
        )
    row = curs[0].fetchone()
    snapshot = _snapshot(row["payload"]) if row else None
    if snapshot is None:
        return None
    # a board rename updates the row, not the snapshot
    t, events = {**snapshot["task"], "board": row["board"]}, snapshot.get("events") or []
    hyd = k._Hydration(curs[1 : 1 + k.HYDRATE_STMTS], [tid])
    hyd.mr[tid] = {
        m["ref"]: {key: m.get(key) or "" for key in ("state", "pipeline_status", "pipeline_detail")}
        for m in snapshot.get("mr_state") or []
    }
    hyd.apply(t, children=True)
    newest = sorted(events, key=lambda e: (e.get("ts") or 0, e.get("id") or 0), reverse=True)[:limit]
    t["events"] = [{key: e.get(key) for key in _EVENT_KEYS} for e in newest]
    t["docs"] = k._docs_from(curs[1 + k.HYDRATE_STMTS])
    t["archived"] = True
    return t


def _snapshot(payload):
    """One task_archive payload (JSON text) as gc wrote it ({task, events, mr_state}); None if malformed."""
    try:
        row = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return None
    t = row.get("task") if isinstance(row, dict) else None
    return row if isinstance(t, dict) and "id" in t else None


def _archived_task(payload):
    """(task_dict, events) from one task_archive payload (JSON text); None if malformed."""
    row = _snapshot(payload)
    if row is None:
        return None
    t = dict(row["task"])
    t["links"] = _links.merged(t)
    t["mrs"] = _links.mrs_csv(t["links"])
    t["_archived"] = True
    return t, row.get("events") or []


def _archive_filter(board, *, assignee=None, lane=None, q=None, since=None, until=None):
    """SQL WHERE (over task_archive) + args mirroring _matches() for the archived side."""
    rf, args = authz.read_filter("board")
    ss, sa = authz.archive_scope()
    sql = "true" + rf + ss
    args = [*args, *sa]
    if board != "*":
        sql += " AND board=%s"
        args.append(board)
    if assignee:
        sql += " AND payload::jsonb #>> '{task,assignee}' = %s"
        args.append(assignee)
    if lane:
        sql += " AND payload::jsonb #>> '{task,lane}' = %s"
        args.append(lane)
    if q:
        like = "%" + k._like_esc(q) + "%"
        sql += (
            " AND (COALESCE(payload::jsonb #>> '{task,title}', '') ILIKE %s ESCAPE '\\'"
            " OR COALESCE(payload::jsonb #>> '{task,description}', '') ILIKE %s ESCAPE '\\')"
        )
        args += [like, like]
    if since is not None:
        sql += " AND COALESCE(closed_at, 0) >= %s"
        args.append(since)
    if until is not None:
        sql += " AND COALESCE(closed_at, 0) <= %s"
        args.append(until)
    return sql, args


def _matches(t, *, assignee=None, lane=None, q=None, since=None, until=None):
    if assignee and t.get("assignee") != assignee:
        return False
    if lane and t.get("lane") != lane:
        return False
    if q:
        ql = q.lower()
        if ql not in (t.get("title") or "").lower() and ql not in (t.get("description") or "").lower():
            return False
    ts = t.get("updated_at") or t.get("created_at") or 0
    if since is not None and ts < since:
        return False
    if until is not None and ts > until:
        return False
    return True


def _live_closed(board):
    return [t for t in k.list_tasks(include_closed=True, board=board) if t.get("status") in CLOSED]


def list_closed(board=None, assignee=None, lane=None, q=None, since=None, until=None, limit=50, offset=0):
    """Closed tasks (done/cancelled), live + archived, newest `updated_at`
    first. Rows carry every task field except `events`/`mr_state`, which stay
    on the single-task lookup (get_closed_task) to keep a page of results
    small. `board=None` resolves the same way core.list_tasks() does (cwd/
    `.agent-kanban.toml`/env), so live and archived rows are scoped to the
    same board."""
    b = _boards.resolve(board)[0]
    live = [t for t in _live_closed(b) if _matches(t, assignee=assignee, lane=lane, q=q, since=since, until=until)]
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where, args = _archive_filter(b, assignee=assignee, lane=lane, q=q, since=since, until=until)
    with k._session(write=False) as c:
        # Only the newest offset+limit archived rows can land on the requested page.
        total_cur, rows_cur = c.batch(
            (f"SELECT COUNT(*) AS n FROM task_archive WHERE {where}", args),
            (
                f"SELECT payload FROM task_archive WHERE {where} ORDER BY {_ARCHIVE_ORDER} LIMIT %s",
                [*args, offset + limit],
            ),
            last=True,
        )
        archived_total = total_cur.fetchone()["n"]
        archived = [a[0] for a in (_archived_task(r["payload"]) for r in rows_cur) if a]
    rows = live + archived
    rows.sort(key=lambda t: t.get("updated_at") or t.get("created_at") or 0, reverse=True)
    return {
        "total": len(live) + archived_total,
        "limit": limit,
        "offset": offset,
        "tasks": rows[offset : offset + limit],
    }


def get_closed_task(task_id):
    """One closed task by id (live or archived) with its events, or None if
    it doesn't exist or isn't closed. Live tasks go through the normal
    get_task() path (full events, current mr/links state); archived tasks
    return the snapshot taken at archive time (`_archived` is the web UI's name for the flag)."""
    t = k.get_task(int(task_id))
    if t:
        return t if t.get("status") in CLOSED else None
    t = archived_task(task_id, events_limit=1000)
    if t:
        t["_archived"] = True
    return t


def agent_work_log(name, board=None, limit=50, offset=0):
    """One agent's past tasks (whatever status they're currently recorded as
    assignee for — open or closed, live or archived), newest first. Reflects
    the data model's own limit: reassigning/releasing a task overwrites its
    assignee, so this is "tasks currently attributed to `name`", not a full
    append-only history of everyone who ever touched it."""
    b = _boards.resolve(board)[0]
    live = [t for t in k.list_tasks(include_closed=True, board=b, assignee=name)]
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where, args = _archive_filter(b, assignee=name)
    with k._session(write=False) as c:
        total_cur, rows_cur = c.batch(
            (f"SELECT COUNT(*) AS n FROM task_archive WHERE {where}", args),
            (
                f"SELECT payload FROM task_archive WHERE {where} ORDER BY {_ARCHIVE_ORDER} LIMIT %s",
                [*args, offset + limit],
            ),
            last=True,
        )
        archived_total = total_cur.fetchone()["n"]
        archived = [a[0] for a in (_archived_task(r["payload"]) for r in rows_cur) if a]
    rows = live + archived
    rows.sort(key=lambda t: t.get("updated_at") or t.get("created_at") or 0, reverse=True)
    return {
        "agent": name,
        "total": len(live) + archived_total,
        "limit": limit,
        "offset": offset,
        "tasks": rows[offset : offset + limit],
    }

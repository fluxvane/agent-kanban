"""Board metrics from the `events` table.

cycle time (first claimed/reclaimed -> status:done, last 30d of completions),
time in review (status:review -> next status event, closed spans only; tasks
currently in review reported separately), lease_expired (reap) and pause
counts by agent, and tasks created and status:done events per day (14d).

Everything is computed by SQL aggregation over the `events` indexes
(idx_events_kind_ts, idx_events_task) instead of reading every event into
Python. The result is cached per (db, board, user, MAX(events.id)) for
CACHE_TTL_SECS; the expired entries are dropped when a new one is stored.
"""

import threading
import time
from collections import Counter
from datetime import date, timedelta

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import boards

CACHE_TTL_SECS = 30
_CACHE = {}  # (database url, board) -> (max event id, computed at, result)
_CACHE_LOCK = threading.Lock()


def _stat(xs):
    if not xs:
        return {"count": 0, "avg": None, "median": None}
    xs = sorted(xs)
    mid = len(xs) // 2
    median = xs[mid] if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2
    return {"count": len(xs), "avg": round(sum(xs) / len(xs), 1), "median": round(median, 1)}


def _scope(b, visible):
    """Boards the metrics cover: None = all (unrestricted '*'), else a sorted list (maybe empty)."""
    if b == "*":
        return None if visible is None else sorted(visible)
    return [b] if visible is None or b in visible else []


def _compute(c, b, now, scope="auto"):
    """Uncached metrics for resolved board `b` ('*' = every board) restricted to the boards in `scope`
    (None = unrestricted). One round trip."""
    cutoff30, cutoff14 = now - 30 * 86400, now - 14 * 86400
    if scope == "auto":
        scope = None if b == "*" else [b]
    # Per-user scope (2026-10-21): a scoped principal's metrics join tasks always —
    # boards AND ownership. An unrestricted reader keeps the old "events even for
    # dropped tasks" behavior when no board list applies.
    ts, ta = authz.task_scope(alias="t")
    if scope is not None:
        join = "JOIN tasks t ON t.id = e.task_id AND t.board = ANY(%s::text[])" + ts
        jargs = (scope, *ta)
    elif ts:
        join = "JOIN tasks t ON t.id = e.task_id" + ts
        jargs = tuple(ta)
    else:
        join, jargs = "", ()

    on_boards, bargs = ("", ()) if scope is None else (" AND t.board = ANY(%s::text[])", (scope,))
    cycles_cur, review_cur, open_review_cur, reaps_cur, pauses_cur, done_cur, created_cur = c.batch(
        # Cycle: each status:done in the last 30d minus the first claimed/reclaimed
        # event recorded before it on the same task.
        (
            f"""SELECT e.ts - (SELECT f.ts FROM events f WHERE f.task_id = e.task_id
                               AND f.kind IN ('claimed', 'reclaimed') AND f.id < e.id
                               ORDER BY f.id LIMIT 1) AS v
                FROM events e {join}
                WHERE e.kind = 'status:done' AND e.ts >= %s""",
            (*jargs, cutoff30),
        ),
        # Review: for each status:review event take the next status event of the
        # same task; if it is not another review it closes the span (consecutive
        # reviews keep the latest entry, so only the last one of a run pairs up).
        (
            f"""SELECT n.ts - e.ts AS v FROM events e {join}
                JOIN events n ON n.id = (SELECT m.id FROM events m
                                         WHERE m.task_id = e.task_id AND m.id > e.id
                                           AND m.kind LIKE 'status:%%'
                                         ORDER BY m.id LIMIT 1)
                WHERE e.kind = 'status:review' AND n.kind <> 'status:review'
                  AND n.ts IS NOT NULL AND n.ts <> 0 AND n.ts >= e.ts""",
            jargs,
        ),
        # In review now: the task's latest status event is a status:review from the last 30d.
        (
            f"""SELECT COUNT(*) AS n FROM events e {join}
            WHERE e.kind = 'status:review' AND e.ts >= %s
              AND NOT EXISTS (SELECT 1 FROM events n
                              WHERE n.task_id = e.task_id AND n.id > e.id
                                AND n.kind LIKE 'status:%%')""",
            (*jargs, cutoff30),
        ),
        # Reaps: the expired agent is named in the message ("agent=NAME; ..."),
        # the event's own agent (SYSTEM) is the fallback.
        (
            f"""SELECT CASE WHEN substr(e.message, 1, 6) = 'agent='
                            THEN substr(e.message, 7, position(';' in e.message || ';') - 7)
                            ELSE e.agent END AS name, COUNT(*) AS n
                FROM events e {join}
                WHERE e.kind = 'lease_expired' AND e.ts >= %s
                GROUP BY 1""",
            (*jargs, cutoff30),
        ),
        (
            f"""SELECT e.agent AS name, COUNT(*) AS n FROM events e {join}
                WHERE e.kind = 'status:paused' GROUP BY e.agent""",
            jargs,
        ),
        (
            f"""SELECT e.ts FROM events e {join}
                WHERE e.kind = 'status:done' AND e.ts >= %s""",
            (*jargs, cutoff14),
        ),
        # Created: gc archives a task 14 days after it was closed at the earliest, so all of these are still here.
        (f"SELECT t.created_at AS ts FROM tasks t WHERE t.created_at >= %s{on_boards}{ts}", (cutoff14, *bargs, *ta)),
        last=True,
    )
    cycles = [r["v"] for r in cycles_cur if r["v"] is not None]
    review_secs = [r["v"] for r in review_cur]
    open_review = open_review_cur.fetchone()["n"]
    reaps = {r["name"]: r["n"] for r in sorted(reaps_cur.fetchall(), key=lambda r: r["name"] or "")}
    pauses = {r["name"]: r["n"] for r in sorted(pauses_cur.fetchall(), key=lambda r: r["name"] or "")}

    # Bucket by local calendar day in Python: the process timezone, not the DB session's.
    def by_day(rows):
        return Counter(time.strftime("%Y-%m-%d", time.localtime(r["ts"])) for r in rows)

    done_by_day, created_by_day = by_day(done_cur), by_day(created_cur)

    throughput = []
    today = date.fromtimestamp(now)  # the same calendar as by_day
    for d in range(13, -1, -1):
        day = (today - timedelta(days=d)).isoformat()
        throughput.append({"day": day, "created": created_by_day[day], "done": done_by_day[day]})

    return {
        "board": b,
        "cycle_secs": _stat(cycles),
        "review_secs": _stat(review_secs),
        "in_review": open_review,
        "reaps": reaps,
        "pauses": pauses,
        "throughput": throughput,
        "now": now,
    }


def compute(board="*"):
    """Metrics for `board`, cached by (db, board, MAX(events.id)) for 30 s."""
    b, _ = boards.resolve(board or "*")
    visible = authz.visible_boards()
    scope = _scope(b, visible)
    p = authz.effective()
    key = (config.database_url(), b, None if visible is None else tuple(sorted(visible)), p.user_id)
    with k._session(write=False) as c:
        max_id = c.execute("SELECT COALESCE(MAX(id), 0) AS n FROM events").fetchone()["n"]
        now = time.time()
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
        if hit and hit[0] == max_id and now - hit[1] < CACHE_TTL_SECS:
            c.commit()
            return hit[2]
        unrestricted = scope == (None if b == "*" else [b])
        result = _compute(c, b, now) if unrestricted else _compute(c, b, now, scope)
    with _CACHE_LOCK:
        # The key carries the user, so a busy server would otherwise keep one payload per
        # (user, board) forever: drop the entries that expired while we were computing.
        for k_expired, v in list(_CACHE.items()):
            if now - v[1] >= CACHE_TTL_SECS:
                del _CACHE[k_expired]
        _CACHE[key] = (max_id, now, result)
    return result

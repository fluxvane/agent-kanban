"""Retention: keep the board small enough to stay readable.

`agent-kanban gc` (and the web service once a day, unless `[retention] auto =
false`) does, in one transaction:

1. archive `done`/`cancelled` tasks not updated for `closed_days` (default 14):
   each task with its events and MR state is stored as one JSON row in the
   `task_archive` table (see history.py), then deleted from the live tables
   (ids are never reused);
2. drop heartbeat events older than `heartbeat_days` (default 3), keeping the
   newest heartbeat per (task, agent);
3. forget agents (presence rows) not seen for `agent_days` (default 7) that
   hold no open task;
4. expire idempotency `ops` rows older than 24h;
5. forget webhook delivery ids (replay protection) older than 7 days;
6. drop the revisions of a doc beyond its newest 50.

There is no file backup or VACUUM here: backups are the database operator's job
(pg_dump) and Postgres reclaims space itself (autovacuum).

`plan()` only reads, so `gc --dry-run` and `doctor` D08 can show what would go.
"""

import json
import time

from agent_kanban import config
from agent_kanban.core.docs import KEEP_REVISIONS
from agent_kanban.storage import db as _db

OPEN = ("todo", "claimed", "in_progress", "waiting_ci", "review", "human", "blocked", "paused")
OPS_TTL_SECS = 24 * 3600
WEBHOOK_DELIVERY_TTL_SECS = 7 * 24 * 3600
REPO_MR_TTL_SECS = 90 * 24 * 3600
STAMP_KEY = "gc.last"


def settings():
    s = lambda key, default: config.setting("retention", key, default, cast=None)  # noqa: E731
    return {
        "closed_days": float(s("closed_days", 14)),
        "heartbeat_days": float(s("heartbeat_days", 3)),
        "agent_days": float(s("agent_days", 7)),
        "auto": bool(s("auto", True)),
    }


def _selectors(now, cfg):
    """SQL fragments (starting at FROM) + args for each rule; shared by plan() and run()."""
    return {
        "closed_tasks": (
            "FROM tasks WHERE status IN ('done','cancelled') AND COALESCE(updated_at, created_at, 0) < %s",
            [now - cfg["closed_days"] * 86400],
        ),
        "old_heartbeats": (
            "FROM events WHERE kind='heartbeat' AND ts < %s AND id NOT IN "
            "(SELECT MAX(id) FROM events WHERE kind='heartbeat' GROUP BY task_id, agent)",
            [now - cfg["heartbeat_days"] * 86400],
        ),
        "idle_presence": (
            "FROM presence WHERE COALESCE(last_seen, 0) < %s AND name NOT IN "
            "(SELECT assignee FROM tasks WHERE status = ANY(%s::text[]) AND assignee != '')",
            [now - cfg["agent_days"] * 86400, list(OPEN)],
        ),
        "expired_ops": ("FROM ops WHERE COALESCE(ts, 0) < %s", [now - OPS_TTL_SECS]),
        "old_webhook_deliveries": (
            "FROM webhook_deliveries WHERE received_at < %s",
            [now - WEBHOOK_DELIVERY_TTL_SECS],
        ),
        "old_repo_mrs": ("FROM repo_mrs WHERE updated_at < %s", [now - REPO_MR_TTL_SECS]),
        "old_repo_checks": ("FROM repo_checks WHERE updated_at < %s", [now - REPO_MR_TTL_SECS]),
        "old_doc_revisions": (
            "FROM doc_revisions WHERE rev <= (SELECT d.rev - %s FROM docs d WHERE d.id = doc_id)",
            [KEEP_REVISIONS],
        ),
    }


_DB_BYTES = (
    "SELECT COALESCE(SUM(pg_total_relation_size(c.oid)), 0)::bigint AS n FROM pg_class c "
    "WHERE c.relnamespace = current_schema()::regnamespace AND c.relkind = 'r'"
)


def plan(now=None):
    """Counts of what gc would remove, plus the size of the app's tables. Read-only."""
    from agent_kanban import core

    now = now or time.time()
    rules = _selectors(now, settings())
    with core._session(write=False) as c:
        *curs, size = c.batch(
            *((f"SELECT COUNT(*) AS n {sql}", args) for sql, args in rules.values()), (_DB_BYTES, None), last=True
        )
        counts = {name: cur.fetchone()["n"] for name, cur in zip(rules, curs)}
        return {"db": _db.describe(), "counts": counts, "db_bytes": size.fetchone()["n"]}


def run(dry_run=False, now=None):
    """Apply the retention rules. Returns {db, counts, archived}."""
    from agent_kanban import core

    now = now or time.time()
    cfg = settings()
    if dry_run:
        return {**plan(now), "dry_run": True}
    from agent_kanban.auth import identity, sessions
    from agent_kanban.server.routes import auth as auth_routes

    auth_routes.purge_flows()  # expired login flows and sessions: tiny tables, not part of the task counts
    sessions.purge_expired()
    identity.purge_activity()
    before = plan(now)["counts"]
    if not any(before.values()):
        return {"db": _db.describe(), "counts": before, "archived": 0}
    rules = _selectors(now, cfg)
    counts = {}
    with core._session(write=True) as c:
        sql, args = rules["closed_tasks"]
        tasks = [dict(r) for r in c.execute(f"SELECT * {sql} FOR UPDATE", args)]
        if tasks:
            ids = [t["id"] for t in tasks]
            ev_cur, mr_cur = c.batch(
                ("SELECT * FROM events WHERE task_id = ANY(%s::bigint[]) ORDER BY id", (ids,)),
                ("SELECT * FROM mr_state WHERE task_id = ANY(%s::bigint[])", (ids,)),
            )
            events, mr_states = {}, {}
            for e in ev_cur:
                events.setdefault(e["task_id"], []).append(dict(e))
            for m in mr_cur:
                mr_states.setdefault(m["task_id"], []).append(dict(m))
            archive = [
                (
                    "INSERT INTO task_archive(task_id, board, closed_at, payload) VALUES(%s,%s,%s,%s) "
                    "ON CONFLICT (task_id) DO UPDATE SET board=excluded.board, closed_at=excluded.closed_at, "
                    "payload=excluded.payload",
                    (
                        t["id"],
                        t["board"],
                        t["updated_at"] or t["created_at"],
                        json.dumps(
                            {
                                "archived_at": now,
                                "task": t,
                                "events": events.get(t["id"], []),
                                "mr_state": mr_states.get(t["id"], []),
                            },
                            ensure_ascii=False,
                            default=str,
                        ),
                    ),
                )
                for t in tasks
            ]
            c.batch(
                *archive,
                ("DELETE FROM events WHERE task_id = ANY(%s::bigint[])", (ids,)),
                ("DELETE FROM mr_state WHERE task_id = ANY(%s::bigint[])", (ids,)),
                # The dependency edges go with the task: task_deps has no FK, so the rows would
                # survive the archive and a live task would still list a task that is gone.
                (
                    "DELETE FROM task_deps WHERE task_id = ANY(%s::bigint[]) OR depends_on = ANY(%s::bigint[])",
                    (ids, ids),
                ),
                ("DELETE FROM tasks WHERE id = ANY(%s::bigint[])", (ids,)),
            )
        counts["closed_tasks"] = len(tasks)
        others = [(name, *rule) for name, rule in rules.items() if name != "closed_tasks"]
        for (name, *_), cur in zip(others, c.batch(*((f"DELETE {sql}", args) for _, sql, args in others), last=True)):
            counts[name] = cur.rowcount
    _stamp(now)
    return {"db": _db.describe(), "counts": counts, "archived": counts["closed_tasks"]}


def _stamp(now):
    """Remember the last run in the database (pods have no durable disk; replicas share it)."""
    from agent_kanban import core

    with core._session(write=True) as c:
        c.execute(
            "INSERT INTO runtime_state(key, value, updated_at) VALUES(%s, %s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (STAMP_KEY, str(now), now),
            last=True,
        )


def _last_run():
    from agent_kanban import core

    with core._session(write=False) as c:
        row = c.execute("SELECT value FROM runtime_state WHERE key=%s", (STAMP_KEY,), last=True).fetchone()
    try:
        return float(row["value"]) if row else 0.0
    except ValueError:
        return 0.0


def maybe_auto(now=None, interval=86400):
    """Called from the leader's gc job: run gc once per `interval` if enabled."""
    now = now or time.time()
    if not settings()["auto"]:
        return None
    if now - _last_run() < interval:
        return None
    result = run(now=now)
    _stamp(now)
    return result

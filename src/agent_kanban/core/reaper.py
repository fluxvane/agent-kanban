"""Lease expiry and pause return (the reaper), and the session every core call opens (it reaps first,
throttled)."""

from contextlib import contextmanager

from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core._base import NOT_A_NOTE_SQL
from agent_kanban.storage import db as _db

# The lazy reap check at the start of a core call runs at most once per this many
# seconds (by _now()) per process; the web server's loop and reap() are unthrottled.
REAP_THROTTLE_SECS = 1.0


_reap_state = {"at": None}


def conn():
    """An autocommit db.Session for ad-hoc statements (scripts, doctor, tests). The
    caller must close() it. Runs the throttled lazy reap first, like every core call. Raw SQL
    bypasses the ACL, so under authorization it is SYSTEM-only."""
    authz.require_system("raw database access")
    _maybe_reap()
    return _db.open_session("auto")


@contextmanager
def _session(write):
    """One pooled connection, one transaction (db.Session). write=True is READ COMMITTED
    (op_id check, the work and the op_id store commit atomically); write=False is a
    REPEATABLE READ READ ONLY snapshot."""
    _maybe_reap()
    with _db.session("write" if write else "read") as c:
        yield c


_REAP_EXPIRED = (
    """
WITH expired AS (
  UPDATE tasks SET reaped_at=%s, updated_at=%s
  WHERE status IN ('claimed','in_progress','waiting_ci') AND lease_expires_at IS NOT NULL
    AND lease_expires_at < %s AND (reaped_at IS NULL OR reaped_at < lease_expires_at)
  RETURNING id, assignee)
INSERT INTO events(task_id, agent, kind, message, ts)
SELECT x.id, 'SYSTEM', 'lease_expired',
       left('agent=' || COALESCE(x.assignee, '') || '; last_note='
            || COALESCE((SELECT e.message FROM events e WHERE e.task_id = x.id
                         AND e.kind NOT IN """
    + NOT_A_NOTE_SQL
    + """ ORDER BY e.id DESC LIMIT 1), ''), 500),
       %s
FROM expired x"""
)


_REAP_PAUSED = """
WITH old AS (
  SELECT id, assignee FROM tasks
  WHERE status='paused' AND (paused_until IS NULL OR paused_until < %s) FOR UPDATE),
upd AS (
  UPDATE tasks t SET status='todo', resume_hint=old.assignee, assignee='', paused_until=NULL,
                     reaped_at=%s, updated_at=%s
  FROM old WHERE t.id = old.id
  RETURNING t.id, old.assignee AS prev)
INSERT INTO events(task_id, agent, kind, message, ts)
SELECT u.id, 'SYSTEM', 'resumed_from_pause',
       left('prev_assignee=' || COALESCE(u.prev, '') || '; '
            || COALESCE((SELECT e.message FROM events e
                         WHERE e.task_id = u.id AND e.kind='status:paused' ORDER BY e.id DESC LIMIT 1), ''), 500),
       %s
FROM upd u"""


def _reap_at(now):
    """One round trip: stamp lapsed leases and return expired pauses to todo, each with a
    SYSTEM event. Lease expiry no longer demotes the task or clears the assignee (status and assignee are left alone and only reaped_at is stamped, so `stale`
    is computed (status still LEASED, lease_expires_at < now) and the same lease window
    never fires twice. A different agent takes over only via claim(..., force=True); the
    assignee un-stales it with any note/update. Concurrent reapers are safe: the second
    UPDATE re-checks its WHERE after the first commits and matches nothing.
    The indexed no-match case writes nothing, so no separate "is there work" probe."""
    with _db.session("write") as c:
        c.batch(
            (_REAP_EXPIRED, (now, now, now, now)),
            (_REAP_PAUSED, (now, now, now, now)),
            last=True,
        )


def _maybe_reap():
    now = _k._now()
    last = _reap_state["at"]
    if last is not None and 0 <= now - last < _k.REAP_THROTTLE_SECS:
        return
    _reap_state["at"] = now
    _k._reap_at(now)


def reap():
    """Explicit reap, for the web server's periodic loop and tests (never throttled)."""
    authz.require_system("reap")
    now = _k._now()
    _reap_state["at"] = now
    _k._reap_at(now)
    return {"ok": True, "ts": now}

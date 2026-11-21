"""Jira sync outbox, write side: queue one push when an anchor task reaches a mapped status.

An anchor is a task with a `jira_sync` row; children never have one, so they never reach Jira.
Everything here is plain SQL statements meant to ride the pipelines `update()` and `close_merged()` already
send, so no round trip is added and nothing touches the network (the push job does that).
"""

import json

from agent_kanban import core as _k  # test seams, see core/__init__.py

# Statuses a board may map to a Jira status (`done` is required); entering one queues a transition.
MAPPABLE = ("done", "cancelled", "review")
# Leaving one of these (reopen) queues a single Jira comment, never a backward transition.
CLOSED = ("done", "cancelled")
REOPENED = "reopened"

# The newest human who touched the task: whose Jira token pushes when the change itself was made by SYSTEM
# (merge webhook/poller). Never anyone else's token.
_CLOSER_SQL = "SELECT user_id FROM events WHERE task_id=%s AND user_id IS NOT NULL ORDER BY id DESC LIMIT 1"


def lookup_stmt(task_id):
    """`jira_sync` joined with the board mapping for one task: no row unless the task is an anchor of a
    board that is connected to Jira. `s.pending` is the status still queued for the push job: without it
    a queued push looks like a task that was never pushed."""
    return (
        "SELECT s.last_pushed, s.pending, b.status_map FROM jira_sync s "
        "JOIN tasks t ON t.id=s.task_id JOIN board_jira b ON b.board=t.board WHERE s.task_id=%s",
        (int(task_id),),
    )


def closer_stmt(task_id):
    """The newest `events.user_id IS NOT NULL` of the task (a row, or none)."""
    return _CLOSER_SQL, (int(task_id),)


def enqueue_stmt(task_id, pending, user_id=None):
    """Queue `pending` (a mapped status or `reopened`) on the task's `jira_sync` row, replacing whatever was
    queued: `state='queued'`, fresh attempts, due now. `user_id` is whose token pushes; None falls back to the
    newest human on the task's events. A task without a `jira_sync` row is left alone (no-op)."""
    now = _k._now()
    if user_id is None:
        owner_sql, owner_args = f"({_CLOSER_SQL})", [int(task_id)]
    else:
        owner_sql, owner_args = "%s", [int(user_id)]
    return (
        "UPDATE jira_sync SET pending=%s, pending_user_id=" + owner_sql + ", state='queued', attempts=0, "
        "next_at=%s, last_error_code='', updated_at=%s WHERE task_id=%s",
        (pending, *owner_args, now, now, int(task_id)),
    )


def pending_for(row, old_status, new_status):
    """What to queue for old -> new on an anchor, or None. `row` is the `lookup_stmt` row (None for a
    non-anchor). Entering a mapped status that is not already what Jira got, or leaving done/cancelled.
    A push still queued for another status is stale - the task moved on - so the new status replaces it:
    a `reopened` left over from a task that was set back to `done` must never reach Jira."""
    if row is None or new_status == old_status:
        return None
    pending = row.get("pending")
    if old_status in CLOSED and new_status not in CLOSED:
        want = REOPENED
    elif new_status not in MAPPABLE:
        return None
    elif new_status == row["last_pushed"] and not pending:
        return None  # Jira already has this status and nothing else is waiting
    else:
        try:
            mapped = json.loads(row["status_map"] or "{}")
        except (TypeError, ValueError):
            return None
        if not isinstance(mapped, dict) or new_status not in mapped:
            return None
        want = new_status
    if pending == want:
        return None  # already queued: queuing it again would restart its retry clock
    return want

"""Shared pieces of core: statuses and lease defaults, the clock, roles, event statements, small parsers."""

import json
import re
import time
from datetime import date, datetime, timedelta

from agent_kanban import config
from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core.transitions import LEASED, role_of
from agent_kanban.storage import db as _db

STATUSES = [
    "backlog",
    "todo",
    "claimed",
    "in_progress",
    "waiting_ci",
    "review",
    "human",
    "blocked",
    "paused",
    "done",
    "cancelled",
]

# Why a task is blocked, structured (#8041): '' means no kind recorded (unblocked, or blocked without one).
BLOCKER_KINDS = ["decision", "credential", "external", "upstream", "infra"]

# List paging (#8050): a list defaults to one page of this size (a compact list that fits in it stays a
# bare list); no list may ask for more than LIST_PAGE_MAX rows in one call.
LIST_PAGE_DEFAULT = 100
LIST_PAGE_MAX = 1000

# How much of a description a bulk list carries (the board payload's preview); full text is per-card.
DESCRIPTION_PREVIEW_CHARS = 200


# Every status that is not closed. `backlog` is open but parked: planned work nobody is asked to do yet.
# `human` waits for a person's answer or action: nobody leases it, and it keeps its assignee, who asked.
OPEN = ("backlog", "todo", "claimed", "in_progress", "waiting_ci", "review", "human", "blocked", "paused")
# The working set: open minus the backlog. Lists show it by default, and claim-next only draws from `todo`.
ACTIVE = tuple(s for s in OPEN if s != "backlog")
# Finished work: done or cancelled.
CLOSED = ("done", "cancelled")


STALE_SECS = config.setting("defaults", "stale_secs", 15 * 60, env="KANBAN_STALE_SECS")


LEASE_SECS_DEFAULT = _db.LEASE_SECS_DEFAULT


# waiting_ci: for agents polling CI/deploys — a much longer lease than the
# normal claimed/in_progress default so a slow pipeline doesn't get reaped.
WAITING_LEASE_SECS_DEFAULT = config.setting("defaults", "waiting_lease_secs", 2 * 3600, env="KANBAN_WAITING_LEASE_SECS")


OPS_TTL_SECS = 24 * 3600
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _now():
    return time.time()


def _row(r):
    return dict(r) if r else None


def _role(agent):
    """Transitions role of a call: the principal's when authorization is in force, else by agent name."""
    return authz.role_for(agent)


def _agent_role(agent):
    """Role of the agent NAME (role_of), never of the caller. The lease follows it: a worker-named
    agent's claim can go stale, the orchestrator/owner names hold their task until they release it.
    Permissions do NOT use this - there the principal decides (the flat model gives every signed-in
    user the same rights); the lease is a liveness mechanism and the agent name is all it has."""
    return role_of(agent)


# Event kinds that record card bookkeeping, not what an agent said: never a card's "last note".
NOT_A_NOTE_SQL = "('title','description','parent','deps','release','blocker_kind','due_date')"


def _event_stmt(task_id, agent, kind, message=""):
    return (
        "INSERT INTO events(task_id,agent,kind,message,ts,user_id) VALUES(%s,%s,%s,%s,%s,%s)",
        (task_id, agent, kind, message, _k._now(), authz.stamp()),
    )


def _event(c, task_id, agent, kind, message=""):
    c.execute(*_event_stmt(task_id, agent, kind, message))


def _priority(p):
    """Priorities are integers (1 high, 2 normal, 3 low). Accept int-like input
    such as "1" or 3.0 from CLI/MCP/web, reject anything else."""
    if isinstance(p, bool):
        raise ValueError(f"priority must be an integer, got {p!r}")
    if isinstance(p, float):
        if not p.is_integer():
            raise ValueError(f"priority must be an integer, got {p!r}")
        return int(p)
    try:
        return int(p)
    except (TypeError, ValueError):
        raise ValueError(f"priority must be an integer, got {p!r}") from None


def _iso_date(value, field):
    """A calendar day as YYYY-MM-DD, or '' for none; anything else is refused."""
    if value != "":
        try:
            if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
                raise ValueError
            date.fromisoformat(value)
        except ValueError:
            raise ValueError(f"{field} must be YYYY-MM-DD or empty, got {value!r}") from None
    return value


def _parse_until(s):
    """Accepts 'HH:MM' (next occurrence), an ISO datetime, or '+<n><s|m|h|d>'."""
    if not s:
        raise ValueError("--until required")
    s = s.strip()
    m = re.match(r"^\+(\d+)([smhd])$", s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        return _k._now() + n * mult
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        now_dt = datetime.now()
        target = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if target <= now_dt:
            target += timedelta(days=1)
        return target.timestamp()
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        raise ValueError(f"bad --until value {s!r}; use HH:MM, ISO datetime, or +30m")


def _norm_task_ids(ids):
    """Normalize a list of task ids to unique ints, or raise (existence is checked by the caller)."""
    out = []
    for i in ids or []:
        if isinstance(i, float) and not i.is_integer():  # int() would silently name another task
            raise ValueError(f"task id must be an integer, got {i!r}")
        try:
            tid = int(i)
        except (TypeError, ValueError):
            raise ValueError(f"task id must be an integer, got {i!r}") from None
        if tid not in out:
            out.append(tid)
    return out


def _stale(t):
    """A LEASED task whose lease has lapsed: still held by its assignee (the
    reaper no longer clears it, see _reap_at), but due for a heartbeat/note from
    them or an explicit claim(force=True) steal by someone else."""
    return t["status"] in LEASED and t["lease_expires_at"] is not None and t["lease_expires_at"] < _k._now()


def _like_esc(s):
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def dumps(x):
    return json.dumps(x, ensure_ascii=False, indent=2, default=str)

"""How much this server is used, for the super admin (`GET /api/admin/usage`, the Admin page).

Counts of people, boards and tasks, and one line per person: name, address, when they joined, the last day they were
active, how many boards and open tasks they have. Nothing here may name a board or a task, or carry what is written in
one: the super admin watches over the service, not over the customers' work (tests/test_super_admin.py)."""

from datetime import date, timedelta

from agent_kanban import __version__
from agent_kanban.auth import authz, identity
from agent_kanban.storage import db as _db

DAY_SECS = 86400
DAYS = 30  # days of the chart
USERS_MAX = 500  # lines of the list; the most recently active come first

_PEOPLE = """
SELECT count(*) FILTER (WHERE last_login_at IS NOT NULL AND NOT disabled) AS total,
       count(*) FILTER (WHERE last_login_at IS NULL AND NOT disabled) AS invited,
       count(*) FILTER (WHERE disabled) AS disabled,
       count(*) FILTER (WHERE last_login_at IS NOT NULL AND NOT disabled AND created_at > %s) AS new_7d,
       count(*) FILTER (WHERE last_login_at IS NOT NULL AND NOT disabled AND created_at > %s) AS new_30d,
       count(*) AS rows
FROM users"""

_ACTIVE = """
SELECT count(DISTINCT user_id) FILTER (WHERE day = %s) AS active_today,
       count(DISTINCT user_id) FILTER (WHERE day > %s) AS active_7d,
       count(DISTINCT user_id) FILTER (WHERE day > %s AND day <= %s) AS active_prev_7d,
       count(DISTINCT user_id) FILTER (WHERE day > %s) AS active_30d,
       count(DISTINCT user_id) FILTER (WHERE day <= %s) AS active_prev_30d
FROM user_activity WHERE day > %s"""

_DAILY = "SELECT day, count(*) AS active FROM user_activity WHERE day > %s GROUP BY day"

_WORK = """
SELECT (SELECT count(*) FROM boards WHERE archived_at IS NULL) AS boards,
       (SELECT count(*) FROM tasks WHERE status NOT IN ('done', 'cancelled')) AS tasks_open,
       (SELECT count(*) FROM tasks WHERE created_at > %s) AS tasks_new_7d,
       (SELECT count(DISTINCT user_id) FROM user_activity WHERE agent AND day > %s) AS agent_users_30d"""

_USERS = """
SELECT u.id, u.name, u.email, u.created_at AS joined_at, a.day AS last_active, u.ai_access,
       CASE WHEN u.disabled THEN 'disabled' WHEN u.last_login_at IS NULL THEN 'invited' ELSE '' END AS status,
       coalesce(m.n, 0) AS boards, coalesce(t.n, 0) AS open_tasks, coalesce(a.agent_day > %s, FALSE) AS agents
FROM users u
LEFT JOIN (SELECT user_id, max(day) AS day, max(day) FILTER (WHERE agent) AS agent_day
           FROM user_activity GROUP BY user_id) a ON a.user_id = u.id
LEFT JOIN (SELECT user_id, count(*) AS n FROM board_members GROUP BY user_id) m ON m.user_id = u.id
LEFT JOIN (SELECT user_id, count(*) AS n FROM tasks WHERE status NOT IN ('done', 'cancelled') GROUP BY user_id) t
       ON t.user_id = u.id
ORDER BY a.day DESC NULLS LAST, u.last_login_at DESC NULLS LAST, u.id
LIMIT %s"""


def set_ai_access(user_id, enabled):
    """Give or take one person's use of the AI writing help. Takes effect on their next request."""
    authz.require_super_admin()
    if not isinstance(user_id, int) or isinstance(user_id, bool) or not isinstance(enabled, bool):
        raise ValueError("user_id (number) and enabled (true or false) required")
    with _db.session("write") as c:
        if c.execute("UPDATE users SET ai_access=%s WHERE id=%s", (enabled, user_id)).rowcount != 1:
            raise ValueError(f"no user #{user_id}")
    return {"user_id": user_id, "ai_access": enabled}


def overview():
    """{today, people, daily, work, users, users_total, server}. Days are UTC. "Active" is a day on which somebody had
    the page open or one of their agents called the server."""
    authz.require_super_admin()
    now = _db._now()
    today = date.fromisoformat(identity.utc_day(now))

    def ago(days):
        return (today - timedelta(days=days)).isoformat()

    week, month = now - 7 * DAY_SECS, now - 30 * DAY_SECS
    with _db.session("auto") as c:
        people, active, daily, work, users = c.batch(
            (_PEOPLE, (week, month)),
            (_ACTIVE, (ago(0), ago(7), ago(14), ago(7), ago(30), ago(30), ago(60))),
            (_DAILY, (ago(DAYS),)),
            (_WORK, (week, ago(30))),
            (_USERS, (ago(30), USERS_MAX)),
            last=True,
        )
        counts = dict(people.fetchone())
        users_total = counts.pop("rows")
        by_day = {r["day"]: r["active"] for r in daily}
        return {
            "today": ago(0),
            "people": {**counts, **active.fetchone()},
            "daily": [{"day": ago(n), "active": by_day.get(ago(n), 0)} for n in range(DAYS - 1, -1, -1)],
            "work": dict(work.fetchone()),
            "users": [dict(r) for r in users],
            "users_total": users_total,
            "server": {"version": __version__, "schema_version": _db.LATEST_SCHEMA},
        }

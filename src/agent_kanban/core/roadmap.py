"""The plan of a period (a quarter, a year): what the Roadmap tab shows. Its releases with their cards, the cards due in
the period that are in none of them, the open bugs nobody planned, and how all of that stands.

Everything is computed, nothing is entered by hand. A release is
- `off_track` when its target date has passed and cards are still open;
- `at_risk` when a card is overdue, blocked, waits for a person or is due after the target date, or when much less is done than time has gone;
- `on_track` otherwise, `ready` when every card is closed, `empty` without cards, `released` once it is.
`reasons` says why. Percentages leave cancelled cards out: a dropped card is not work left to do.
"""

from datetime import date, timedelta

from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards, releases
from agent_kanban.core._base import CLOSED, _iso_date
from agent_kanban.core.reaper import _session

SOON_DAYS = 7
BEHIND_POINTS = 25  # percentage points the work may trail the time before a release is at risk
MAX_DAYS = 1100
_GROUP = {s: s for s in ("done", "cancelled", "blocked", "human", "todo")} | {"backlog": "todo"}  # else in_progress
_CLOSED_SQL = "('done','cancelled')"


def quarter(day):
    """(first, last) day of the calendar quarter `day` is in."""
    first = date(day.year, 3 * ((day.month - 1) // 3) + 1, 1)
    after = date(day.year + first.month // 10, (first.month + 2) % 12 + 1, 1)
    return first, after - timedelta(days=1)


def _day(value, name):
    if not value:
        raise ValueError(f"{name} must be YYYY-MM-DD")
    return date.fromisoformat(_iso_date(value, name))


def deadline_state(card, today):
    """done | cancelled | none | overdue | today | soon (within SOON_DAYS) | later. `today` is an ISO day."""
    if card["status"] in CLOSED:
        return card["status"]
    due = card["due_date"]
    if not due:
        return "none"
    if due <= today:
        return "today" if due == today else "overdue"
    return "soon" if due <= (date.fromisoformat(today) + timedelta(days=SOON_DAYS)).isoformat() else "later"


def _figures(cards):
    """Counts of cards that carry `deadline`. The groups done, in_progress, blocked, human and todo add up to
    `total`."""
    groups = dict.fromkeys(("done", "in_progress", "blocked", "human", "todo", "cancelled"), 0)
    for c in cards:
        groups[_GROUP.get(c["status"], "in_progress")] += 1
    cancelled = groups.pop("cancelled")
    total = sum(groups.values())
    bugs = [c for c in cards if c["type"] == "bug" and c["status"] != "cancelled"]
    return {
        "total": total,
        **groups,
        "cancelled": cancelled,
        # rounded down: 100 means that everything is done
        "percent": 100 * groups["done"] // total if total else None,
        "overdue": sum(c["deadline"] == "overdue" for c in cards),
        "due_soon": sum(c["deadline"] in ("today", "soon") for c in cards),
        "no_deadline": sum(c["deadline"] == "none" for c in cards),
        "bugs": len(bugs),
        "bugs_open": sum(c["status"] != "done" for c in bugs),
    }


def _elapsed(start, end, today):
    """Percent of the days from `start` to `end` that have gone, today included."""
    days = (end - start).days + 1
    return max(0, min(100, 100 * ((today - start).days + 1) // days))


def _health(row, cards, figures, today):
    """(health, reasons): reasons is [{"kind", "n"}], empty when nothing is wrong."""
    if row["status"] == "released":
        return "released", []
    if not figures["total"]:
        return "empty", []
    left = figures["total"] - figures["done"]
    if not left:
        return "ready", []
    target, start = row["target_date"], row["start_date"]
    late = bool(target) and target < today
    after = sum(c["status"] not in CLOSED and bool(target) and c["due_date"] > target for c in cards)
    found = [
        ("late", left if late else 0),
        ("overdue", figures["overdue"]),
        ("blocked", figures["blocked"]),
        ("human", figures["human"]),
        ("after_target", after),
    ]
    if start and target and not late and start <= today:
        gone = _elapsed(date.fromisoformat(start), date.fromisoformat(target), date.fromisoformat(today))
        found.append(("behind", gone if gone - figures["percent"] > BEHIND_POINTS else 0))
    reasons = [{"kind": kind, "n": n} for kind, n in found if n]
    return "off_track" if late else "at_risk" if reasons else "on_track", reasons


def _release_window(start, end, today):
    """SQL (alias r) for the releases of the period. The current period also carries what should have shipped before
    it, and the active releases without dates."""
    sql = (
        "r.status != 'cancelled' AND ((r.target_date >= %s AND COALESCE(NULLIF(r.start_date, ''), r.target_date) <= %s)"
    )
    args = [start, end]
    # only a start date: it runs on until it ships, and then belongs to the period it started in
    sql += " OR (r.target_date = '' AND r.start_date != '' AND r.start_date <= %s"
    sql += " AND (r.status != 'released' OR r.start_date >= %s))"
    args += [end, start]
    if start <= today <= end:
        sql += " OR (r.target_date != '' AND r.target_date < %s AND r.status != 'released')"
        sql += " OR (r.target_date = '' AND r.start_date = '' AND r.status = 'active')"
        args.append(start)
    return sql + ")", args


def _due_stmts(where, args, start, end, today):
    """Cards of the boards in `where` (alias tasks) due in the period, live and archived; in the current period also the
    open ones whose deadline passed before it."""
    scope, scope_args = authz.task_scope()
    old_scope, old_args = authz.archive_scope()
    due, due_args = "tasks.due_date BETWEEN %s AND %s", [start, end]
    if start <= today <= end:
        due += f" OR (tasks.due_date != '' AND tasks.due_date < %s AND tasks.status NOT IN {_CLOSED_SQL})"
        due_args.append(start)
    name = "LEFT JOIN release_tasks rt ON rt.task_id = {} LEFT JOIN releases r ON r.id = rt.release_id"
    old = "payload::jsonb #>> '{task,"
    return [
        (
            "SELECT tasks.id, tasks.board, tasks.title, tasks.status, tasks.type, tasks.priority, tasks.assignee, "
            f"tasks.blocker_kind, tasks.due_date, COALESCE(r.name, '') AS release FROM tasks {name.format('tasks.id')} "
            f"WHERE {where} AND ({due}){scope}",
            [*args, *due_args, *scope_args],
        ),
        (
            f"SELECT a.task_id AS id, a.board, {old}title}}' AS title, {old}status}}' AS status, "
            f"COALESCE({old}type}}', 'task') AS type, ({old}priority}}')::int AS priority, "
            f"COALESCE({old}assignee}}', '') AS assignee, '' AS blocker_kind, {old}due_date}}' AS due_date, "
            f"COALESCE(r.name, '') AS release FROM task_archive a {name.format('a.task_id')} "
            f"WHERE {where.replace('tasks.board', 'a.board')} AND ({old}due_date}}') BETWEEN %s AND %s{old_scope}",
            [*args, start, end, *old_args],
        ),
    ]


def _bugs_stmt(where, args):
    scope, scope_args = authz.task_scope()
    return (
        "SELECT tasks.id, tasks.board, tasks.title, tasks.status, tasks.type, tasks.priority, tasks.assignee, "
        "tasks.blocker_kind, tasks.due_date, COALESCE(r.name, '') AS release FROM tasks "
        "LEFT JOIN release_tasks rt ON rt.task_id = tasks.id LEFT JOIN releases r ON r.id = rt.release_id "
        f"WHERE {where} AND tasks.type = 'bug' AND tasks.status NOT IN {_CLOSED_SQL}{scope}",
        [*args, *scope_args],
    )


def _urgency(card):
    """Open cards first: by deadline (none last), then priority. Closed ones last."""
    return (card["status"] in CLOSED, card["due_date"] or "9999", card["priority"], card["id"])


def roadmap_plan(board=None, start=None, end=None, today=None):
    """The plan from `start` to `end` (ISO days, both included; default: the current calendar quarter). `today` is the
    reader's day; default: the day of the machine running core. board '*' = every board the caller can read.

    {board, start, end, today, elapsed, figures, releases: [{..., figures, health, reasons, cards}], tasks: cards due in
    the period outside those releases, bugs: open bugs outside the plan, undated: releases without any date}."""
    board = boards.resolve(board)[0]
    now = date.fromtimestamp(_k._now()) if today is None else _day(today, "today")
    if start is None and end is None:
        first, last = quarter(now)
    else:
        first, last = _day(start, "start"), _day(end, "end")
    if not 0 <= (last - first).days < MAX_DAYS:
        raise ValueError(f"end must not be before start, and a period holds at most {MAX_DAYS} days")
    start, end, today = first.isoformat(), last.isoformat(), now.isoformat()
    if board == "*":
        readable, args = authz.read_filter("r.board")
        mine, args = "true" + readable, list(args)
        task_readable, task_args = authz.read_filter("tasks.board")
        task_mine, task_args = "true" + task_readable, list(task_args)
    else:
        authz.require(board, "read")
        mine, args = "r.board=%s", [board]
        task_mine, task_args = "tasks.board=%s", [board]
    window, window_args = _release_window(start, end, today)
    where, where_args = f"{mine} AND {window}", [*args, *window_args]
    with _session(write=False) as c:
        rel_cur, card_cur, due_cur, old_cur, bug_cur, undated_cur = c.batch(
            (
                f"SELECT {releases._META} {releases._FROM} WHERE {where} "
                "ORDER BY (r.target_date = ''), r.target_date, lower(r.name), r.board",
                where_args,
            ),
            releases._cards_stmt(where, where_args),
            *_due_stmts(task_mine, task_args, start, end, today),
            _bugs_stmt(task_mine, task_args),
            (
                f"SELECT r.board, r.name, r.status FROM releases r WHERE {mine} AND r.status IN ('planned','active') "
                "AND r.target_date = '' AND r.start_date = '' ORDER BY lower(r.name), r.board",
                args,
            ),
            last=True,
        )
        rows, undated = rel_cur.fetchall(), [dict(r) for r in undated_cur]
        by_release, planned = {}, {}
        names = {r["id"]: r for r in rows}
        for card in card_cur:
            card = dict(card)
            release = names[card.pop("release_id")]
            card.update(board=release["board"], release=release["name"])
            by_release.setdefault(release["id"], []).append(card)
            planned[card["id"]] = card
        loose = [dict(card) for card in (*due_cur, *old_cur) if card["id"] not in planned]
        planned.update((card["id"], card) for card in loose)
        bugs = [dict(card) for card in bug_cur if card["id"] not in planned]
    for card in (*planned.values(), *bugs):
        card["deadline"] = deadline_state(card, today)
    out = []
    for row in rows:
        cards = sorted(by_release.get(row["id"], []), key=_urgency)
        figures = _figures(cards)
        health, reasons = _health(row, cards, figures, today)
        item = {key: row[key] for key in ("board", "name", "status", "start_date", "target_date", "goal", "doc")}
        out.append({**item, "health": health, "reasons": reasons, "figures": figures, "cards": cards})
    return {
        "board": board,
        "start": start,
        "end": end,
        "today": today,
        "elapsed": _elapsed(first, last, now),
        "figures": _figures(planned.values()),
        "releases": out,
        "tasks": sorted(loose, key=_urgency),
        "bugs": sorted(bugs, key=_urgency),
        "undated": undated,
    }

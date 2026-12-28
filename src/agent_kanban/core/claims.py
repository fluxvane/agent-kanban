"""Claiming (WIP limits, dependencies, path overlap warnings), updating and pausing a task."""

import json

from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards, hierarchy, releases
from agent_kanban.core import deps as _deps
from agent_kanban.core import links as _links
from agent_kanban.core import pathglobs as _pathglobs
from agent_kanban.core import repos as _repos
from agent_kanban.core._base import (
    BLOCKER_KINDS,
    LEASE_SECS_DEFAULT,
    LIST_PAGE_MAX,
    STATUSES,
    WAITING_LEASE_SECS_DEFAULT,
    _agent_role,
    _event_stmt,
    _iso_date,
    _norm_task_ids,
    _parse_until,
    _priority,
    _role,
    _stale,
)
from agent_kanban.core.ops import _op_replay, _op_stmts, _scope_op, _store_op_stmts
from agent_kanban.core.reaper import _session
from agent_kanban.core.redact import redact
from agent_kanban.core.tasks import _task_from, _task_stmts
from agent_kanban.core.transitions import LEASED, OWNER, UNHELD, WORKER, check_update, role_of


def _blocker_kind(value):
    """A blocker kind as stored: None leaves it, '' clears it, otherwise one of BLOCKER_KINDS."""
    if value is None or value == "":
        return value
    if value not in BLOCKER_KINDS:
        raise ValueError(f"blocker_kind must be one of {', '.join(BLOCKER_KINDS)} (or empty to clear)")
    return value


def _validate_paths(paths):
    if paths is None:
        return
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise ValueError("paths must be a list of strings")


def _worktree_clean(worktree):
    """A bound worktree path as stored on the task ('' = none): a string of at most 1024 characters,
    no control characters. The path is only ever compared and shown, never opened server-side."""
    if not isinstance(worktree, str):
        raise ValueError("worktree must be a string path")
    if len(worktree) > 1024:
        raise ValueError(f"worktree path is too long ({len(worktree)} > 1024 characters)")
    if any(ord(c) in range(32) or ord(c) == 127 for c in worktree):
        raise ValueError("worktree path must not contain control characters")
    return worktree


def _held_by(row, agent):
    """The task is held by `agent`: the name matches AND the holder is this caller (a name alone
    is ambiguous - two users may run agents with the same name on one board, 2026-10-22). Rows
    without a holder (auth off, or written before the column) match on the name."""
    if row.get("assignee") != agent:
        return False
    holder = row.get("assignee_user_id")
    return holder is None or holder == authz.stamp()


# Statuses whose task is actively being worked and so can collide with
# another claim: the normal claimed/in_progress leases, waiting_ci (lease
# expiry keeps the assignee), and review — an open MR is still "in flight"
# and its files aren't safely touchable by someone else yet.
_OVERLAP_STATUSES = ("claimed", "in_progress", "waiting_ci", "review")


def _overlap_stmt(exclude_task_id, board, repo):
    """Other tasks in _OVERLAP_STATUSES, on the same board and in the same `repo` (see
    _overlaps_from). A task with no repo can never overlap anything (nothing to compare);
    the caller skips the statement then. Scoped to `board` so two unrelated boards that
    happen to reuse the same repo name don't warn against each other."""
    ss, sa = authz.task_scope()
    return (
        "SELECT id, assignee, lane, title, paths FROM tasks "
        "WHERE repo=%s AND board=%s AND id != %s AND status = ANY(%s::text[])" + ss,
        (repo, board, int(exclude_task_id), list(_OVERLAP_STATUSES), *sa),
    )


def _overlaps_from(cur, paths):
    """Rows of _overlap_stmt whose declared `paths` overlap `paths` (see pathglobs.paths_overlap)."""
    out = []
    check = _pathglobs.overlap_checker(paths)
    memo = {}  # raw paths JSON -> overlaps? (many tasks share an identical list)
    for r in cur:
        raw = r["paths"] or "[]"
        hit = memo.get(raw)
        if hit is None:
            hit = memo[raw] = check(json.loads(raw))
        if hit:
            out.append({"id": r["id"], "assignee": r["assignee"], "lane": r["lane"], "title": r["title"]})
    return out


def _claim_finish(c, r, agent, stmts, repo, paths, op_id, worktree=""):
    """Second half of a claim: `stmts` already holds the UPDATE + event that took the task.
    Adds the optional repo/paths override, presence, the overlap warning (advisory only,
    never blocks) and the response, then commits. 2 round trips with no repo (3 with one:
    the warning event depends on the overlap query), +1 for op_id."""
    _validate_paths(paths)
    tid = r["id"]
    repo_clean, repo_hit = redact(repo) if repo else (repo, False)
    new_repo = repo_clean if repo is not None else r["repo"]
    new_paths = paths if paths is not None else json.loads(r["paths"] or "[]")
    if repo is not None or paths is not None:
        stmts.append(("UPDATE tasks SET repo=%s, paths=%s WHERE id=%s", (new_repo, json.dumps(new_paths), tid)))
        if repo_hit:
            stmts.append(_event_stmt(tid, agent, "redacted", "fields=repo"))
    if worktree:
        worktree_clean, worktree_hit = redact(worktree)
        stmts.append(("UPDATE tasks SET worktree=%s WHERE id=%s", (worktree_clean, tid)))
        if worktree_hit:
            stmts.append(_event_stmt(tid, agent, "redacted", "fields=worktree"))
    stmts += _k._touch_stmts(agent, r["board"], tid)
    overlaps = []
    if new_repo:
        curs = c.batch(*stmts, _overlap_stmt(tid, r["board"], new_repo))
        overlaps = _overlaps_from(curs[-1], new_paths)
        extra = []
        if overlaps:
            who = "; ".join(f"#{o['id']} ({o['assignee'] or 'unassigned'})" for o in overlaps)
            extra.append(_event_stmt(tid, agent, "overlap_warning", f"repo={new_repo}: {who}"[:500]))
        curs = c.batch(*extra, *_task_stmts(tid, docs=True), last=not op_id)
        out = _task_from(curs[len(extra) :], docs=True)
    else:
        curs = c.batch(*stmts, *_task_stmts(tid, docs=True), last=not op_id)
        out = _task_from(curs[len(stmts) :], docs=True)
    if overlaps:
        out["overlap_warning"] = overlaps
    if op_id:
        c.batch(*_store_op_stmts(op_id, out, "claim"), last=True)
    return out


# Lanes at their WIP limit don't hand out new tasks; a lane with headroom still serves work
# instead of stalling the queue. A limit of 0 holds its lane unconditionally. The limit
# lives in boards.wip_limits (JSON text); the held-lane test is part of the candidate
# query so picking the task takes no extra round trip.
_WIP_GUARD = """ AND NOT EXISTS (
    SELECT 1 FROM boards bd
    WHERE bd.name = t.board AND (bd.wip_limits::jsonb ->> t.lane) IS NOT NULL
      AND (SELECT COUNT(*) FROM tasks h
           WHERE h.board = t.board AND h.lane = t.lane AND h.status IN ('claimed','in_progress'))
          >= (bd.wip_limits::jsonb ->> t.lane)::int)"""


# Tasks whose dependencies are not all done are never claimable.
_DEP_GUARD = """ AND NOT EXISTS (SELECT 1 FROM task_deps d JOIN tasks t2 ON t2.id=d.depends_on
                     WHERE d.task_id=t.id AND t2.status != 'done')"""


_BOARD_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"


def claim(
    agent,
    task_id=None,
    lane=None,
    lease_secs=None,
    op_id=None,
    *,
    board=None,
    force=False,
    repo=None,
    paths=None,
    worktree="",
    note=None,
):
    """Atomically claim a specific todo task, or the highest-priority todo task in a lane.

    Concurrency: every claim on a board first takes a transaction-scoped advisory lock on
    that board. The WIP limit is a count over several rows, which row locks cannot
    protect (two claimers could lock two *different* candidates and both pass the count),
    so claims on one board are serialized for the few milliseconds of the transaction
    while claims on other boards run in parallel. On top of that the candidate row is
    taken with FOR UPDATE SKIP LOCKED, so a concurrent writer that is editing that very task
    (update/cancel) makes the claim move on to the next candidate instead of blocking.

    A claimed/in_progress/waiting_ci task whose lease has lapsed (see _stale())
    keeps its assignee (the reaper no longer clears it) — a different agent can
    only take it over here with force=True plus a `note` (the audit trail, as
    update --force), which records a `stolen` event naming the previous holder.

    `repo`/`paths` (a glob list) optionally set/override what this claim
    touches; either way, claiming warns (event + `overlap_warning` in the
    result, never blocks) when another claimed/in_progress/waiting_ci task
    in the same repo has overlapping paths. `worktree` (a directory path,
    '' for none) is bound to the task so a cleanup can see which directory
    is live; it is stored as given, never opened server-side."""
    if not agent:
        raise ValueError("agent required")
    authz.effective()  # fail closed before touching the database
    worktree = _worktree_clean(worktree)
    note_clean, note_hit = redact(note) if note else (note, False)
    if task_id is None:
        b_next = boards.resolve(board)[0]
        if b_next != "*":  # '*' is rejected below; a named board must be writable
            authz.require(b_next, "write")
            if lane == authz.OWNER_LANE and not authz.full_on(b_next):
                raise authz.PermissionDenied("only a board admin or owner can claim from the owner lane")
    op_id = _scope_op(op_id)
    with _session(write=True) as c:
        now = _k._now()
        pre = _op_stmts(op_id)
        n = len(pre)
        if task_id is not None:
            # Claim-by-id ignores board: the id is globally unique. Round trip 1 reads everything
            # either branch below can need (the row under lock, limits, blockers, lane count).
            tid = int(task_id)
            curs = c.batch(
                *pre,
                (
                    "SELECT pg_advisory_xact_lock(hashtextextended(t.board, 0)) FROM tasks t WHERE t.id=%s",
                    (tid,),
                ),
                ("SELECT * FROM tasks WHERE id=%s FOR UPDATE", (tid,)),
                ("SELECT wip_limits FROM boards WHERE name=(SELECT board FROM tasks WHERE id=%s)", (tid,)),
                (
                    "SELECT d.depends_on FROM task_deps d JOIN tasks t ON t.id=d.depends_on "
                    "WHERE d.task_id=%s AND t.status != 'done' ORDER BY d.depends_on",
                    (tid,),
                ),
                (
                    "SELECT COUNT(*) AS n FROM tasks WHERE status IN ('claimed','in_progress') "
                    "AND board=(SELECT board FROM tasks WHERE id=%s) AND lane=(SELECT lane FROM tasks WHERE id=%s)",
                    (tid, tid),
                ),
            )
            hit, result = _op_replay(curs, op_id, "claim")
            if hit:
                return result
            r = curs[n + 1].fetchone()
            if not r:
                raise ValueError(f"task {task_id} not found")
            authz.check_task(r, "claim", agent=agent)
            if r["status"] == "todo":
                blocked_by = [x["depends_on"] for x in curs[n + 3]]
                if blocked_by:
                    raise ValueError(
                        f"task #{r['id']} is blocked by "
                        + ", ".join(f"#{d}" for d in blocked_by)
                        + " (dependencies not done)"
                    )
                brow = curs[n + 2].fetchone()
                lim = (json.loads(brow["wip_limits"]) if brow and brow["wip_limits"] else {}).get(r["lane"])
                held = curs[n + 4].fetchone()["n"]
                if lim is not None and held >= lim:
                    # Explicit claim-by-id is still refused: the limit is an operator-level cap, not a queue policy.
                    raise ValueError(f"lane {r['lane']!r} is at WIP limit {lim} ({held} tasks claimed/in_progress)")
                lease = int(lease_secs) if lease_secs else LEASE_SECS_DEFAULT
                expires = None if _agent_role(agent) != WORKER else now + lease
                stmts = [
                    (
                        """UPDATE tasks SET status='claimed', assignee=%s, assignee_user_id=%s, updated_at=%s,
                             lease_expires_at=%s, lease_secs=%s, reaped_at=NULL WHERE id=%s""",
                        (agent, authz.stamp(), now, expires, lease, tid),
                    ),
                    _event_stmt(tid, agent, "claimed"),
                ]
            elif r["status"] in LEASED and _held_by(r, agent):
                # Reclaiming your own task: keep the status, just refresh the lease.
                lease = int(lease_secs) if lease_secs else (r["lease_secs"] or LEASE_SECS_DEFAULT)
                expires = None if _agent_role(agent) != WORKER else now + lease
                stmts = [
                    (
                        "UPDATE tasks SET assignee_user_id=%s, updated_at=%s, lease_expires_at=%s, lease_secs=%s, reaped_at=NULL WHERE id=%s",
                        (authz.stamp(), now, expires, lease, tid),
                    ),
                    _event_stmt(tid, agent, "reclaimed"),
                ]
            elif r["status"] in LEASED and not _held_by(r, agent) and _stale(r):
                if not force:
                    age = int(now - r["lease_expires_at"])
                    touched = int(now - r["updated_at"]) if r["updated_at"] else age
                    raise ValueError(
                        f"task {task_id} is {r['status']} by {r['assignee']}, but its lease expired "
                        f"{age}s ago (last touched {touched}s ago); pass force=true (MCP) / --force (CLI) "
                        "with a note to steal it"
                    )
                if not note_clean:
                    raise ValueError(
                        "force=true requires a note for the audit trail (like update --force): "
                        "say why this task is being stolen (e.g. the holder is gone)"
                    )
                lease = (
                    int(lease_secs)
                    if lease_secs
                    else (WAITING_LEASE_SECS_DEFAULT if r["status"] == "waiting_ci" else LEASE_SECS_DEFAULT)
                )
                expires = None if _agent_role(agent) != WORKER else now + lease
                stmts = [
                    (
                        """UPDATE tasks SET assignee=%s, assignee_user_id=%s, updated_at=%s, lease_expires_at=%s,
                             lease_secs=%s, reaped_at=NULL WHERE id=%s""",
                        (agent, authz.stamp(), now, expires, lease, tid),
                    ),
                    _event_stmt(
                        tid, agent, "stolen", f"from={r['assignee']}; status={r['status']}; note={note_clean}"[:500]
                    ),
                ]
                if note_hit:
                    stmts.append(_event_stmt(tid, agent, "redacted", "fields=note"))
            elif r["status"] == "backlog":
                raise ValueError(
                    f"task {task_id} is in the backlog (planned for later); only todo tasks can be claimed: "
                    "the orchestrator or owner moves it to todo first"
                )
            else:
                raise ValueError(
                    f"task {task_id} is {r['status']}"
                    + (f" by {r['assignee']}" if r["assignee"] else "")
                    + "; only todo tasks can be claimed"
                )
        else:
            b = boards.resolve(board)[0]
            if b == "*":
                raise ValueError("board '*' is only valid for listing; name a board to claim the next task")
            base, a = "SELECT t.* FROM tasks t WHERE t.status='todo' AND t.board=%s", [b]
            if lane:
                base += " AND t.lane=%s"
                a.append(lane)
            else:
                base += " AND t.lane != 'owner'"
            # Per-user scope: a claimable task is one the caller can see, not any member's.
            ss, sa = authz.task_scope(alias="t")
            base += ss
            a += sa
            base += _DEP_GUARD
            order = " ORDER BY t.priority, t.id LIMIT 1"
            curs = c.batch(
                *pre,
                (_BOARD_LOCK, (b,)),
                (base + _WIP_GUARD + order + " FOR UPDATE OF t SKIP LOCKED", a),
            )
            hit, result = _op_replay(curs, op_id, "claim")
            if hit:
                return result
            r = curs[-1].fetchone()
            if not r:
                # Nothing claimable: if saturated lanes still hold claimable todos, report the
                # limit rather than a silent "nothing to do".
                top_cur, lim_cur, held_cur = c.batch(
                    (base + order, a),
                    boards.wip_limits_stmt(b),
                    (
                        "SELECT lane, COUNT(*) AS n FROM tasks WHERE board=%s AND status IN ('claimed','in_progress') "
                        "GROUP BY lane",
                        (b,),
                    ),
                    last=not op_id,
                )
                top = top_cur.fetchone()
                limits = boards.parse_wip_limits(lim_cur)
                held = {x["lane"]: x["n"] for x in held_cur}
                if top is not None and limits.get(top["lane"]) is not None:
                    lim = limits[top["lane"]]
                    if held.get(top["lane"], 0) >= lim:
                        raise ValueError(
                            f"lane {top['lane']!r} is at WIP limit {lim} "
                            f"({held.get(top['lane'], 0)} tasks claimed/in_progress)"
                        )
                if op_id:
                    c.batch(*_store_op_stmts(op_id, None, "claim"), last=True)
                return None
            tid = r["id"]
            lease = int(lease_secs) if lease_secs else LEASE_SECS_DEFAULT
            expires = None if _agent_role(agent) != WORKER else now + lease
            stmts = [
                (
                    """UPDATE tasks SET status='claimed', assignee=%s, assignee_user_id=%s, updated_at=%s,
                         lease_expires_at=%s, lease_secs=%s, reaped_at=NULL WHERE id=%s""",
                    (agent, authz.stamp(), now, expires, lease, tid),
                ),
                _event_stmt(tid, agent, "claimed"),
            ]
        return _claim_finish(c, r, agent, stmts, repo, paths, op_id, worktree)


def update(
    task_id,
    agent,
    status=None,
    note=None,
    mr=None,
    report=None,
    assignee=None,
    title=None,
    description=None,
    priority=None,
    op_id=None,
    *,
    link=None,
    lane=None,
    force=False,
    repo=None,
    paths=None,
    type=None,
    worktree=None,
    blocker_kind=None,
    release=None,
    with_children=False,
    add_depends_on=None,
    remove_depends_on=None,
    parent_id=None,
    due_date=None,
):
    """Change a task. `add_depends_on` / `remove_depends_on` are task ids: an added one must be visible to the
    caller and must not close a circle. `parent_id` moves the task under another one (0 detaches it); the
    hierarchy rules apply to the resulting type and parent. `due_date` is YYYY-MM-DD ('' clears it). A replaced title or description is kept in an event."""
    authz.effective()  # fail closed before touching the database
    op_id = _scope_op(op_id)
    if worktree is not None:
        worktree = _worktree_clean(worktree)
    blocker_kind = _blocker_kind(blocker_kind)
    if due_date is not None:
        due_date = _iso_date(due_date, "due_date")
    add_ids = _deps.id_list(add_depends_on, "add_depends_on")
    drop_ids = _deps.id_list(remove_depends_on, "remove_depends_on")
    both = [i for i in add_ids if i in drop_ids]
    if both:
        raise ValueError(f"task #{both[0]} is in both add_depends_on and remove_depends_on")
    if release is not None:
        release = releases.assign_value(release)
    if parent_id is not None:
        parent_id = _norm_task_ids([parent_id])[0]
    if title is not None and not str(title).strip():
        raise ValueError("title must not be empty")
    note_only = (
        status is None
        and assignee is None
        and not add_ids
        and not drop_ids
        and parent_id is None
        and due_date is None
        and all(
            x is None
            for x in (mr, link, report, title, description, priority, lane, repo, paths, type, worktree, blocker_kind)
        )
        and release is None
    )
    ref_filter, ref_args = "", []
    if add_ids or parent_id:  # a new dependency or parent must be visible to the caller, as in add_task
        ref_filter, ref_args = authz.read_filter("board")
        scope_sql, scope_args = authz.task_scope()
        ref_filter += scope_sql
        ref_args = [*ref_args, *scope_args]
    with _session(write=True) as c:
        tid = int(task_id)
        pre = _op_stmts(op_id)
        if add_ids or drop_ids or parent_id is not None or type is not None:
            pre.append(_deps.GRAPH_LOCK)
        if add_ids:
            # The lock every claim on the task's board takes: a claim cannot pass the dependency check while the
            # new dependency is being written. Taken before the row lock, in the same order as claim.
            pre.append(("SELECT pg_advisory_xact_lock(hashtextextended(board, 0)) FROM tasks WHERE id=%s", (tid,)))
        n = len(pre)
        # Round trip 1: the row under lock plus what the checks below may need.
        stmts = [("SELECT * FROM tasks WHERE id=%s FOR UPDATE", (tid,))]
        if status == "done":
            stmts.append(("SELECT ref, state, pipeline_status, pipeline_detail FROM mr_state WHERE task_id=%s", (tid,)))
        if lane is not None:
            stmts.append(("SELECT lanes FROM boards WHERE name=(SELECT board FROM tasks WHERE id=%s)", (tid,)))
        if type is not None or parent_id is not None:
            # The type of the parent the task will have: the current one, or a new one the caller can see.
            stmts.append(
                (
                    "SELECT type FROM tasks WHERE id=COALESCE(%s::bigint, (SELECT parent_id FROM tasks WHERE id=%s)) "
                    f"AND (id=(SELECT parent_id FROM tasks WHERE id=%s) OR (TRUE{ref_filter}))",
                    (parent_id, tid, tid, *ref_args),
                )
            )
        if type is not None:
            stmts.append(("SELECT DISTINCT type FROM tasks WHERE parent_id=%s", (tid,)))
        if add_ids or drop_ids:
            stmts.append(("SELECT depends_on FROM task_deps WHERE task_id=%s", (tid,)))
        if add_ids:
            stmts.append((f"SELECT id FROM tasks WHERE id = ANY(%s::bigint[]){ref_filter}", (add_ids, *ref_args)))
            stmts.append(_deps.edges_stmt(add_ids))
        release_at = n + len(stmts)
        if release is not None:
            stmts += releases.assign_reads(tid, release)
        if mr or link:
            stmts.append(_repos.for_task_stmt(tid))  # always last: read as curs[-1]
        curs = c.batch(*pre, *stmts)
        hit, result = _op_replay(curs, op_id, "update")
        if hit:
            return result
        r = curs[n].fetchone()
        if not r:
            raise ValueError(f"task {task_id} not found")
        authz.check_task(r, "note" if note_only else "update", agent=agent, status=status)
        resulting_status = status if status is not None else r["status"]
        if blocker_kind and resulting_status != "blocked":
            raise ValueError("blocker_kind describes a blocked task; set it with status=blocked (or clear it)")
        if status == "blocked" and r["status"] != "blocked" and not blocker_kind and not force:
            raise ValueError(
                f"task {task_id}: blocking needs blocker_kind ({', '.join(BLOCKER_KINDS)}); "
                "pass force=true (MCP) / --force (CLI) when urgent"
            )
        if status == "human" and r["status"] != "human" and role_of(agent) != OWNER and not (note or "").strip():
            raise ValueError(f"task {task_id}: status human needs a note: say what the person has to decide or do")
        if blocker_kind is None and resulting_status != "blocked" and r["status"] == "blocked":
            blocker_kind = ""  # leaving blocked clears the reason
        nxt = n + 1
        mr_cur = lanes_cur = None
        if status == "done":
            mr_cur, nxt = curs[nxt], nxt + 1
        if lane is not None:
            lanes_cur, nxt = curs[nxt], nxt + 1
        if status is not None and status not in STATUSES:
            raise ValueError(f"bad status {status}; one of {STATUSES}")
        type_changed = type is not None and type != r["type"]
        parent_changed = parent_id is not None and parent_id != (r["parent_id"] or 0)
        if type is not None or parent_id is not None:
            parent = curs[nxt].fetchone()
            nxt += 1
            if parent_changed and parent_id:
                if parent_id == tid:
                    raise ValueError(f"task #{tid} cannot be its own parent")
                if not parent:
                    raise ValueError(f"task #{parent_id} not found")
            if type is not None or parent_changed:
                hierarchy.check_parent(type or r["type"], parent["type"] if parent else None)
        if type is not None:
            hierarchy.check_children(type, [x["type"] for x in curs[nxt]])
            nxt += 1

        if priority is not None:
            priority = _priority(priority)
        lane_changed = lane is not None and lane != r["lane"]
        repo_changed = repo is not None and repo != r["repo"]
        paths_changed = paths is not None and paths != json.loads(r["paths"] or "[]")
        other_fields = (
            any(x is not None for x in (mr, link, report, title, description, priority, worktree, blocker_kind))
            or lane_changed
            or type_changed
            or parent_changed
            or repo_changed
            or paths_changed
            or release is not None
            or due_date is not None
            or bool(add_ids or drop_ids)
        )
        check_update(
            dict(r), agent, status=status, assignee=assignee, lane=lane, other_fields=other_fields, role=_role(agent)
        )
        if lane_changed:
            board_lanes = boards.parse_lanes(lanes_cur)
            if lane not in board_lanes:
                raise ValueError(f"lane {lane!r} is not a lane of board {r['board']!r} ({', '.join(board_lanes)})")
        new_deps, dropped_deps = [], []
        if add_ids or drop_ids:
            current = {x["depends_on"] for x in curs[nxt]}
            absent = [i for i in drop_ids if i not in current]
            if absent:
                raise ValueError(f"task #{tid} does not depend on #{absent[0]}")
            dropped_deps = drop_ids
        if add_ids:
            visible = {x["id"] for x in curs[nxt + 1]}
            missing = [i for i in add_ids if i not in visible]
            if missing:
                raise ValueError(f"task #{missing[0]} not found")
            new_deps = [i for i in add_ids if i not in current]
            circle = _deps.find_circle(tid, new_deps, curs[nxt + 2])
            if circle:
                raise _deps.circle_error(c, circle, ref_filter, ref_args)

        blocking_mrs = []
        if status == "done" and r["status"] != "done":
            mr_map = {
                x["ref"]: {
                    "state": x["state"],
                    "pipeline_status": x["pipeline_status"],
                    "pipeline_detail": x["pipeline_detail"],
                }
                for x in mr_cur
            }
            for lk in _links.merged(r):
                if lk.get("kind") != "mr":
                    continue
                st = mr_map.get(lk["ref"], {})
                if st.get("state") == "opened" or st.get("pipeline_status") == "failed":
                    blocking_mrs.append(lk["ref"])
        if blocking_mrs and not force:
            parts = []
            for ref in blocking_mrs:
                st = mr_map.get(ref, {})
                why = st.get("pipeline_detail") or ("opened" if st.get("state") == "opened" else "pipeline failed")
                parts.append(f"{ref} ({why})")
            raise ValueError(
                f"task {task_id}: done blocked by MR(s) {', '.join(parts)}; "
                "pass force=true (MCP) / --force (CLI) with a --note reason to override"
            )
        if blocking_mrs and force and not note:
            raise ValueError("force=true requires a --note/note reason for the audit trail")

        note_clean, note_hit = redact(note) if note else (note, False)
        mr_clean, mr_hit = redact(mr) if mr else (mr, False)
        link_clean, link_hit = redact(link) if link else (link, False)
        report_clean, report_hit = redact(report) if report is not None else (report, False)
        title_clean, title_hit = redact(title) if title else (title, False)
        desc_clean, desc_hit = redact(description) if description else (description, False)
        worktree_clean, worktree_hit = redact(worktree) if worktree else (worktree, False)

        old_status = r["status"]
        new_status = status or old_status
        new_assignee = assignee if assignee is not None else r["assignee"]
        if new_status in UNHELD and old_status != new_status:
            new_assignee = ""  # releasing or parking a task frees it for anyone
        if new_status in LEASED and new_assignee == "":
            new_assignee = agent  # privileged hand-off: assign to self

        sets, a = ["updated_at=%s"], [_k._now()]
        if status:
            sets.append("status=%s")
            a.append(status)
        if new_assignee != r["assignee"]:
            sets.append("assignee=%s")
            a.append(new_assignee)
            # The holder is the user the server attributes the agent to (2026-10-22): the agent
            # name alone is ambiguous when two users run agents with the same name on a board.
            sets.append("assignee_user_id=%s")
            a.append(authz.stamp())

        # Lease rules: entering LEASED or changing assignee while LEASED grants a
        # fresh lease to a worker assignee (privileged assignees get none);
        # staying LEASED as the worker assignee extends it; leaving LEASED clears
        # it but keeps lease_secs for next time — *except* leaving waiting_ci,
        # which always resets lease_secs back down (see entering_waiting_ci
        # below for why it can't just be "kept").
        entering_waiting_ci = new_status == "waiting_ci" and old_status != "waiting_ci"
        leaving_waiting_ci = old_status == "waiting_ci" and new_status != "waiting_ci"
        if entering_waiting_ci:
            # Entering waiting_ci fresh always gets the long CI-polling default,
            # regardless of whatever shorter lease_secs the task had before.
            L = WAITING_LEASE_SECS_DEFAULT
        elif leaving_waiting_ci:
            # ...and leaving it always drops back to the normal default, so a
            # task that passed through waiting_ci doesn't keep a 2h lease for
            # ordinary work afterward (whether it lands in another LEASED
            # status now or later, via the "keeps lease_secs" path above).
            L = LEASE_SECS_DEFAULT
        else:
            L = r["lease_secs"] or LEASE_SECS_DEFAULT
        entering_leased_fresh = new_status in LEASED and (old_status not in LEASED or new_assignee != r["assignee"])
        # Same-assignee transitions that must persist lease_secs (not just
        # bump lease_expires_at), because L just changed for a reason other
        # than "reuse what was already stored" (see L above).
        persist_lease_secs = entering_waiting_ci or leaving_waiting_ci
        if entering_leased_fresh:
            if _agent_role(new_assignee) == WORKER:
                sets.append("lease_expires_at=%s")
                a.append(_k._now() + L)
                sets.append("lease_secs=%s")
                a.append(L)
            else:
                sets.append("lease_expires_at=NULL")
        elif new_status in LEASED and agent == new_assignee and _agent_role(agent) == WORKER:
            sets.append("lease_expires_at=%s")
            a.append(_k._now() + L)
            if persist_lease_secs:
                sets.append("lease_secs=%s")
                a.append(L)
        elif new_status not in LEASED and old_status in LEASED:
            sets.append("lease_expires_at=NULL")
            if leaving_waiting_ci:
                sets.append("lease_secs=%s")
                a.append(L)
        if old_status == "paused" and new_status != "paused":
            sets.append("paused_until=NULL")
        if old_status == "human" and new_status == "todo" and r["assignee"]:
            sets.append("resume_hint=%s")  # who asked: the best one to go on with the answer, as after a pause
            a.append(r["assignee"])

        mr_writes = []
        if mr_clean or link_clean:
            cur_links = _links.merged(r)
            n_old = len(cur_links)
            refs = {x.get("ref") for x in cur_links}
            if mr_clean:
                # "a!1,a!2" is two refs.
                for ref in (m.strip() for m in mr_clean.split(",")):
                    if ref and ref not in refs:
                        refs.add(ref)
                        cur_links.append(_links.parse(ref))
            if link_clean and link_clean not in refs:
                cur_links.append(_links.parse(link_clean))
            board_repos = curs[-1].fetchall()
            for lk in cur_links[n_old:]:
                mr_writes += _repos.attach_stmts(tid, lk, board_repos)
            sets.append("links=%s")
            a.append(json.dumps(cur_links, ensure_ascii=False))
        if report_clean is not None:
            sets.append("report=%s")
            a.append(report_clean)
        _validate_paths(paths)
        repo_clean, repo_hit = redact(repo) if repo else (repo, False)
        for col, val in (
            ("title", title_clean),
            ("description", desc_clean),
            ("priority", priority),
            ("lane", lane),
            ("repo", repo_clean),
            ("paths", json.dumps(paths) if paths is not None else None),
            ("type", type if type_changed else None),
            ("worktree", worktree_clean),
            ("blocker_kind", blocker_kind),
            ("due_date", due_date),
        ):
            if val is not None:
                sets.append(f"{col}=%s")
                a.append(val)
        if parent_changed:
            sets.append("parent_id=%s")
            a.append(parent_id or None)
        a.append(tid)
        writes = [(f"UPDATE tasks SET {', '.join(sets)} WHERE id=%s", a), *mr_writes]
        offer = []
        if release is not None:
            release_writes, offer = releases.assign_writes(
                curs[release_at : release_at + 3], tid, r["board"], release, with_children, agent
            )
            writes += release_writes
        if new_deps:
            writes.append(
                (
                    "INSERT INTO task_deps(task_id, depends_on) SELECT %s, x FROM unnest(%s::bigint[]) AS x",
                    (tid, new_deps),
                )
            )
        if dropped_deps:
            writes.append(
                ("DELETE FROM task_deps WHERE task_id=%s AND depends_on = ANY(%s::bigint[])", (tid, dropped_deps))
            )
        # The replaced text stays readable in the history. Written before the note/status event, so that one stays
        # the newest; scrubbed again, as the stored text may predate a secret pattern.
        for col, new in (("title", title_clean), ("description", desc_clean)):
            old = r[col] or ""
            if new is not None and new != old:
                writes.append(_event_stmt(tid, agent, col, redact(old)[0] if old else ""))
        if parent_changed:
            old, new = (f"#{i}" if i else "none" for i in (r["parent_id"], parent_id))
            writes.append(_event_stmt(tid, agent, "parent", f"{old} -> {new}"))
        # Its own event, before the primary one so a status or note stays newest: neither of those names the reason.
        if blocker_kind is not None and blocker_kind != r["blocker_kind"]:
            change = f"{r['blocker_kind'] or 'none'} -> {blocker_kind or 'none'}"
            writes.append(_event_stmt(tid, agent, "blocker_kind", change))
        if due_date is not None and due_date != r["due_date"]:
            writes.append(_event_stmt(tid, agent, "due_date", f"{r['due_date'] or 'none'} -> {due_date or 'none'}"))
        has_primary = any([status, note_clean, mr_clean, link_clean, report_clean is not None])
        if has_primary:
            # A bare lane move (nothing else changed) skips this: it would
            # otherwise fall through to a spurious empty "note" event on top
            # of the "lane" event below.
            kind = (
                f"status:{status}"
                if status
                else (
                    "mr" if mr_clean else ("link" if link_clean else ("report" if report_clean is not None else "note"))
                )
            )
            writes.append(
                _event_stmt(
                    tid,
                    agent,
                    kind,
                    note_clean or mr_clean or link_clean or (report_clean[:200] if report_clean else ""),
                )
            )
        if lane_changed:
            # Always its own event (not folded into `kind` above) so a lane
            # move is never silently dropped when combined with a status/note
            # change in the same call.
            writes.append(_event_stmt(tid, agent, "lane", f"{r['lane']} -> {lane}"))
        if type_changed:
            writes.append(_event_stmt(tid, agent, "type", f"{r['type']} -> {type}"))
        if new_deps or dropped_deps:
            msg = "; ".join(
                f"{what}=" + ",".join(f"#{i}" for i in ids)
                for what, ids in (("added", new_deps), ("removed", dropped_deps))
                if ids
            )
            writes.append(_event_stmt(tid, agent, "deps", msg))
        if blocking_mrs and force:
            writes.append(_event_stmt(tid, agent, "done_forced", f"reason={note_clean}; mrs={','.join(blocking_mrs)}"))
        redacted_fields = [
            f
            for f, h in (
                ("note", note_hit),
                ("mr", mr_hit),
                ("link", link_hit),
                ("report", report_hit),
                ("title", title_hit),
                ("description", desc_hit),
                ("repo", repo_hit),
                ("worktree", worktree_hit),
            )
            if h
        ]
        if redacted_fields:
            writes.append(_event_stmt(tid, agent, "redacted", f"fields={','.join(redacted_fields)}"))
        writes += _k._touch_stmts(agent, r["board"], tid)
        # Round trip 2: the writes and the response together.
        curs = c.batch(*writes, *_task_stmts(tid), last=not op_id)
        out = _task_from(curs[len(writes) :])
        if offer:
            out["release_offer"] = offer
        if op_id:
            c.batch(*_store_op_stmts(op_id, out, "update"), last=True)
        return out


def set_blocker_kind(task_ids, agent, blocker_kind):
    """Record why several blocked cards are blocked. Each card goes through update(), so authorization, role
    rules and the blocked-only check are those of a single write; a refused card is reported and does not stop
    the others. -> {"updated": [id], "failed": [{"id": id, "error": text}]}"""
    authz.effective()  # fail closed before looking at the arguments
    if blocker_kind not in BLOCKER_KINDS:
        raise ValueError(f"blocker_kind must be one of {', '.join(BLOCKER_KINDS)}")
    ids = _norm_task_ids(task_ids)
    if not ids:
        raise ValueError("no task ids given")
    if len(ids) > LIST_PAGE_MAX:
        raise ValueError(f"at most {LIST_PAGE_MAX} tasks per call")
    updated, failed = [], []
    for tid in ids:
        try:
            update(tid, agent, blocker_kind=blocker_kind)
        except ValueError as e:  # not found, hidden, not yours, not blocked
            failed.append({"id": tid, "error": str(e)})
        else:
            updated.append(tid)
    return {"updated": updated, "failed": failed}


def pause(task_id, agent, until, note=None, op_id=None):
    """Move a task to 'paused' (quota/429 backoff). Reaper returns it to todo at paused_until,
    keeping the previous assignee in resume_hint so MAIN can hand it back to the same agent."""
    authz.effective()  # fail closed before touching the database
    op_id = _scope_op(op_id)
    with _session(write=True) as c:
        tid = int(task_id)
        pre = _op_stmts(op_id)
        curs = c.batch(*pre, ("SELECT * FROM tasks WHERE id=%s FOR UPDATE", (tid,)))
        hit, result = _op_replay(curs, op_id, "pause")
        if hit:
            return result
        r = curs[-1].fetchone()
        if not r:
            raise ValueError(f"task {task_id} not found")
        authz.check_task(r, "pause", agent=agent)
        if r["status"] not in LEASED:
            raise ValueError(f"task {task_id}: can only pause a claimed/in_progress task (it is {r['status']})")
        if _role(agent) == WORKER and r["assignee"] != agent:
            raise ValueError(
                f"task {task_id}: {agent} is not the assignee ({r['assignee'] or 'unassigned'}); "
                "only the assignee, MAIN or OWNER can change it"
            )
        until_ts = _parse_until(until)
        now = _k._now()
        if until_ts <= now:
            raise ValueError("until must be in the future")
        if until_ts > now + 7 * 86400:
            raise ValueError("until must be within 7 days")
        note_clean, note_hit = redact(note) if note else (note, False)
        writes = [
            (
                """UPDATE tasks SET status='paused', paused_until=%s, resume_hint=%s,
                     lease_expires_at=NULL, updated_at=%s WHERE id=%s""",
                (until_ts, r["assignee"] or agent, now, tid),
            ),
            _event_stmt(tid, agent, "status:paused", note_clean or f"until={until}"),
        ]
        if note_hit:
            writes.append(_event_stmt(tid, agent, "redacted", "fields=note"))
        writes += _k._touch_stmts(agent, r["board"], tid, note_clean)
        curs = c.batch(*writes, *_task_stmts(tid), last=not op_id)
        out = _task_from(curs[len(writes) :])
        if op_id:
            c.batch(*_store_op_stmts(op_id, out, "pause"), last=True)
        return out

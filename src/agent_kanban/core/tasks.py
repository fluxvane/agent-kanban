"""Task creation, MR state, hydration (links, deps, epics in one pipeline) and the task read paths."""

from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards, hierarchy, releases
from agent_kanban.core import links as _links
from agent_kanban.core._base import (
    ACTIVE,
    BLOCKER_KINDS,
    CLOSED,
    DESCRIPTION_PREVIEW_CHARS,
    LEASE_SECS_DEFAULT,
    LIST_PAGE_MAX,
    OPEN,
    STATUSES,
    _agent_role,
    _event,
    _event_stmt,
    _iso_date,
    _like_esc,
    _norm_task_ids,
    _priority,
    _stale,
)
from agent_kanban.core.deps import GRAPH_LOCK
from agent_kanban.core.ops import _op_replay, _op_stmts, _scope_op, _store_op_stmts
from agent_kanban.core.reaper import _session
from agent_kanban.core.redact import redact
from agent_kanban.core.transitions import LEASED, WORKER

NEW_STATUSES = ("todo", "backlog", "human")
HANDED_OUT = ("claimed", "in_progress")


def check_new_status(status, *, handing_out=False):
    """The statuses an agent may create a task in (MCP, CLI, RPC; the web has the same rule without assignees):
    todo, backlog or human (work for a person from the start), or, for a caller that may hand the work out as it creates it (the CLI's `add --assignee W1
    --status in_progress`), claimed or in_progress: add_task asks for the assignee. Every other status is reached by update,
    which asks for what belongs to it (a blocker kind, a report, a merged MR). add_task itself stays open to
    in-process code such as the demo seed."""
    if status in NEW_STATUSES or (handing_out and status in HANDED_OUT):
        return
    handed = ", or claimed/in_progress with an assignee" if handing_out else ""
    raise ValueError(
        f"a task cannot be created as {status!r}: use todo or backlog{handed}, then move it with "
        "update; human when a person has to act"
    )


def add_task(
    title,
    description="",
    lane="worker",
    repo="",
    priority=2,
    created_by="MAIN",
    assignee="",
    status="todo",
    op_id=None,
    *,
    board=None,
    depends_on=None,
    parent_id=None,
    type=None,
    release=None,
    due_date=None,
):
    if status not in STATUSES:
        raise ValueError(f"bad status {status}")
    if status == "paused":
        raise ValueError("use pause (with until) to pause a task")
    if status in LEASED and not assignee:
        raise ValueError(f"status {status} requires an assignee")
    b = boards.resolve(board)[0]
    if b == "*":
        raise ValueError("board '*' is only valid for listing")
    dep_ids = _norm_task_ids(depends_on)
    if parent_id is not None:
        parent_id = _norm_task_ids([parent_id])[0]
    if release is not None:
        release = releases.assign_value(release)
    due_date = _iso_date("" if due_date is None else due_date, "due_date")
    created_board = authz.ensure_board_access(b, "write")
    op_id = _scope_op(op_id)
    ref_filter, ref_args0 = authz.read_filter("board")
    scope_sql, scope_args = authz.task_scope()
    ref_filter += scope_sql
    ref_args = [*ref_args0, *scope_args]
    with _session(write=True) as c:
        # Round trip 1: idempotency check, board bootstrap and every reference we must validate.
        refs = dep_ids + ([parent_id] if parent_id is not None else [])
        pre = _op_stmts(op_id)
        if parent_id is not None:
            pre.append(GRAPH_LOCK)  # a concurrent update() must not change the parent's type under this check
        curs = c.batch(
            *pre,
            boards.ensure_stmt(b),
            boards.lanes_stmt(b),
            (f"SELECT id, parent_id, type FROM tasks WHERE id = ANY(%s::bigint[]){ref_filter}", (refs, *ref_args)),
            *([releases.lookup_stmt(b, release)] if release else []),
        )
        hit, result = _op_replay(curs, op_id, "add")
        if hit:
            return result
        board_lanes, archived = boards.parse_lanes_state(curs[len(pre) + 1])
        if archived:
            raise ValueError(f"board {b!r} is archived: unarchive it before adding tasks")
        if lane not in board_lanes:
            raise ValueError(
                f"lane {lane!r} is not a lane of board {b!r} ({', '.join(board_lanes)}); "
                f"add it with: agent-kanban board add-lane {b} {lane}"
            )
        existing = {r["id"]: r["type"] for r in curs[len(pre) + 2]}
        missing = [d for d in refs if d not in existing]
        if missing:
            raise ValueError(f"task #{missing[0]} not found")
        task_type = hierarchy.resolve(type, existing[parent_id] if parent_id is not None else None)
        into = curs[len(pre) + 3].fetchone() if release else None
        if release and into is None:
            raise ValueError(f"release {release!r} not found on board {b!r}")
        title_clean, title_hit = redact(title)
        desc_clean, desc_hit = redact(description) if description else (description, False)
        repo_clean, repo_hit = redact(repo) if repo else (repo, False)
        t = _k._now()
        lease_expires_at = lease_secs_val = None
        if status in LEASED and assignee:
            lease_secs_val = LEASE_SECS_DEFAULT
            if _agent_role(assignee) == WORKER:
                lease_expires_at = t + LEASE_SECS_DEFAULT
        # Round trip 2: the id (everything else needs it).
        tid = c.execute(
            """INSERT INTO tasks(title,description,lane,repo,priority,status,assignee,created_by,
                           created_at,updated_at,lease_expires_at,lease_secs,board,parent_id,user_id,
                           assignee_user_id,type,due_date)
                           VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (
                title_clean,
                desc_clean,
                lane,
                repo_clean,
                _priority(priority),
                status,
                assignee,
                created_by,
                t,
                t,
                lease_expires_at,
                lease_secs_val,
                b,
                parent_id,
                authz.stamp(),
                # The holder is the user the server attributes the agent to (2026-10-22); the
                # agent name alone is ambiguous when two users share one on a board.
                authz.stamp() if assignee else None,
                task_type,
                due_date,
            ),
        ).fetchone()["id"]
        # Round trip 3: deps, events and the response in one pipeline.
        stmts = []
        if dep_ids:
            stmts.append(
                (
                    "INSERT INTO task_deps(task_id, depends_on) SELECT %s, x FROM unnest(%s::bigint[]) AS x "
                    "ON CONFLICT DO NOTHING",
                    (tid, dep_ids),
                )
            )
        stmts.append(_event_stmt(tid, created_by, "created", title_clean))
        if into:
            stmts.append(releases.member_stmt([tid], into["id"]))
            stmts.append(_event_stmt(tid, created_by, "release", f"added to {into['name']}"))
        if dep_ids:
            stmts.append(_event_stmt(tid, created_by, "deps", "depends_on=" + ",".join(f"#{d}" for d in dep_ids)))
        if title_hit or desc_hit or repo_hit:
            fields = ",".join(f for f, h in (("title", title_hit), ("description", desc_hit), ("repo", repo_hit)) if h)
            stmts.append(_event_stmt(tid, created_by, "redacted", f"fields={fields}"))
        curs = c.batch(*stmts, *_task_stmts(tid), last=not op_id)
        out = _task_from(curs[len(stmts) :])
        if op_id:
            c.batch(*_store_op_stmts(op_id, out, "add"), last=True)
        if created_board:
            authz.invalidate()
        return out


def _apply_mr_state(links, state_map):
    """Enrich `mr`-kind links in place with a {ref: {state, pipeline_status, pipeline_detail}}
    map (all '' when a ref isn't in it, e.g. mr-sync hasn't run yet). A `pr` link gets the fields only
    when its state is known (a GitHub repository linked to the board)."""
    for link in links:
        if link.get("kind") == "mr" or (link.get("kind") == "pr" and link["ref"] in (state_map or {})):
            found = (state_map or {}).get(link["ref"], {})
            link["state"] = found.get("state", "")
            link["pipeline_status"] = found.get("pipeline_status", "")
            link["pipeline_detail"] = found.get("pipeline_detail", "")
    return links


def set_mr_state(c, task_id, ref, state, pipeline_status, detail=""):
    """Upsert one MR's synced state; returns True iff it actually changed
    (new ref, or a different state/pipeline_status/detail than last time) so the
    caller only logs an event when there's real news. One round trip. An empty
    `detail` never erases a recorded one (a webhook sync knows no job detail)."""
    old, _ = c.batch(
        ("SELECT state, pipeline_status, pipeline_detail FROM mr_state WHERE task_id=%s AND ref=%s", (task_id, ref)),
        (
            """INSERT INTO mr_state(task_id, ref, state, pipeline_status, pipeline_detail, checked_at)
               VALUES(%s,%s,%s,%s,%s,%s)
               ON CONFLICT(task_id, ref) DO UPDATE SET state=excluded.state,
                 pipeline_status=excluded.pipeline_status, checked_at=excluded.checked_at,
                 pipeline_detail=CASE WHEN excluded.pipeline_detail != '' THEN excluded.pipeline_detail
                                      ELSE mr_state.pipeline_detail END""",
            (task_id, ref, state or "", pipeline_status or "", detail or "", _k._now()),
        ),
    )
    row = old.fetchone()
    return (
        row is None
        or row["state"] != state
        or row["pipeline_status"] != pipeline_status
        or (bool(detail) and row["pipeline_detail"] != detail)
    )


def mr_links_for_sync(board=None, closed_days=30):
    """MR links whose cached state can still change, without hydrating tasks: a merged/closed
    MR whose pipeline is no longer running is skipped (nothing left to learn), every other MR
    link of an open task is kept, and a closed task's is kept only within `closed_days` (its MR
    may merge later, and its state was never refreshed after the close).
    Returns [{"task_id", "ref", "url"}]. One query; board scope applies like any read."""
    with _session(write=False) as c:
        b = boards.resolve(board)[0]
        fsql, fa = _task_filter(b, None, None, None)
        cutoff = _k._now() - max(0, int(closed_days)) * 86400
        rows = c.execute(
            "SELECT tasks.id AS task_id, lk->>'ref' AS ref, lk->>'url' AS url"
            " FROM tasks CROSS JOIN LATERAL jsonb_array_elements(tasks.links::jsonb) lk"
            " LEFT JOIN mr_state ms ON ms.task_id=tasks.id AND ms.ref=lk->>'ref'"
            " WHERE lk->>'kind'='mr'"
            "   AND NOT (COALESCE(ms.state,'') IN ('merged','closed')"
            "     AND COALESCE(ms.pipeline_status,'') NOT IN ('running','pending'))"
            "   AND (tasks.status != ALL(%s::text[]) OR tasks.updated_at >= %s)" + fsql + " ORDER BY tasks.id",
            (list(CLOSED), cutoff, *fa),
        )
        return [dict(r) for r in rows]


def sync_mr_state(task_id, ref, state, pipeline_status, detail=""):
    """Public wrapper for `agent-kanban mr-sync`: upsert one MR's state and, if
    it actually changed, record a `mr_state` event (agent SYSTEM). Returns
    True iff it changed. SYSTEM only (mr-sync, webhooks)."""
    authz.require_system("sync_mr_state")
    with _session(write=True) as c:
        changed = set_mr_state(c, int(task_id), ref, state, pipeline_status, detail)
        if changed:
            msg = f"{ref}: state={state or '-'} pipeline={pipeline_status or '-'}"
            if detail:
                msg += f" ({detail})"
            _event(c, int(task_id), "SYSTEM", "mr_state", msg)
        return changed


def _hydrate_stmts(ids):
    """The statements that enrich a set of task rows (dependencies in both directions, unfinished
    dependencies, children, synced MR state, parent and grandparent). They depend only on the ids,
    so they run as one pipeline. Parse the cursors with _Hydration."""
    ids = [int(i) for i in ids]
    kid_filter, kid_args0 = authz.read_filter("board")  # an epic never shows children from boards you cannot read
    scope_sql, scope_args = authz.task_scope()
    kid_filter += scope_sql
    kid_args = [*kid_args0, *scope_args]
    return [
        (
            "SELECT task_id, depends_on FROM task_deps WHERE task_id = ANY(%s::bigint[]) ORDER BY task_id, depends_on",
            (ids,),
        ),
        (
            "SELECT task_id, depends_on FROM task_deps WHERE depends_on = ANY(%s::bigint[]) ORDER BY depends_on, task_id",
            (ids,),
        ),
        (
            "SELECT d.task_id, d.depends_on FROM task_deps d JOIN tasks t ON t.id=d.depends_on "
            "WHERE d.task_id = ANY(%s::bigint[]) AND t.status != 'done' ORDER BY d.task_id, d.depends_on",
            (ids,),
        ),
        (
            f"SELECT id, title, status, type, parent_id FROM tasks "
            f"WHERE parent_id = ANY(%s::bigint[]){kid_filter} ORDER BY id",
            (ids, *kid_args),
        ),
        (
            "SELECT task_id, ref, state, pipeline_status, pipeline_detail FROM mr_state WHERE task_id = ANY(%s::bigint[])",
            (ids,),
        ),
        _ancestor_stmt(ids, "p", "c.parent_id"),
        _ancestor_stmt(ids, "g", "p.parent_id", "JOIN tasks p ON p.id = c.parent_id"),
        (
            "SELECT rt.task_id, r.name FROM release_tasks rt JOIN releases r ON r.id = rt.release_id "
            "WHERE rt.task_id = ANY(%s::bigint[])",
            (ids,),
        ),
    ]


def _ancestor_stmt(ids, alias, parent_col, join=""):
    """Parent (alias p) or grandparent (alias g) of each task. Every joined ancestor passes the same read
    filters as the rows, so a hidden parent hides the grandparent behind it too."""
    sql, args = "", []
    for a in ("p", alias) if join else (alias,):
        rf, ra = authz.read_filter(f"{a}.board")
        ss, sa = authz.task_scope(alias=a)
        sql += rf + ss
        args += [*ra, *sa]
    return (
        f"SELECT c.id AS task_id, {alias}.id, {alias}.title, {alias}.type, {alias}.status FROM tasks c {join} "
        f"JOIN tasks {alias} ON {alias}.id = {parent_col} WHERE c.id = ANY(%s::bigint[]){sql}",
        (ids, *args),
    )


HYDRATE_STMTS = 8
TASK_DOCS_MAX = 20


def _docs_stmt(task_id):
    """The active docs linked to a task, its parent or its grandparent, plans first. A superseded doc is followed to
    the one that replaced it. An ancestor the caller may not see brings no docs, as it is not shown either."""
    parent, parent_args = _ancestor_stmt([task_id], "p", "c.parent_id")
    grand, grand_args = _ancestor_stmt([task_id], "g", "p.parent_id", "JOIN tasks p ON p.id = c.parent_id")
    readable, readable_args = authz.read_filter("d.board")
    return (
        "WITH RECURSIVE hit(doc_id) AS (SELECT dt.doc_id FROM doc_tasks dt WHERE dt.task_id IN "
        f"(SELECT %s::bigint UNION ALL SELECT v.id FROM ({parent}) v UNION ALL SELECT w.id FROM ({grand}) w) "
        "UNION SELECT d.superseded_by FROM docs d JOIN hit ON hit.doc_id = d.id WHERE d.superseded_by IS NOT NULL) "
        "SELECT d.board, d.slug, d.kind, d.title, d.updated_at FROM docs d JOIN hit ON hit.doc_id = d.id "
        f"WHERE d.status = 'active'{readable} ORDER BY (d.kind = 'plan') DESC, d.updated_at DESC, d.id DESC LIMIT %s",
        (int(task_id), *parent_args, *grand_args, *readable_args, TASK_DOCS_MAX),
    )


def _docs_from(cur):
    now = _k._now()
    return [
        {
            **{key: r[key] for key in ("board", "slug", "kind", "title")},
            "age_days": max(0, int((now - r["updated_at"]) // 86400)),
        }
        for r in cur
    ]


class _Hydration:
    """Parsed results of _hydrate_stmts(ids): fills task dicts with links (+MR state), stale,
    release, dependency and epic fields without a query per row."""

    def __init__(self, curs, ids):
        ids = [int(i) for i in ids]
        self.deps = {i: ([], [], []) for i in ids}  # depends_on, blocking, blocked_by
        for r in curs[0]:
            self.deps[r["task_id"]][0].append(r["depends_on"])
        for r in curs[1]:
            self.deps[r["depends_on"]][1].append(r["task_id"])
        for r in curs[2]:
            self.deps[r["task_id"]][2].append(r["depends_on"])
        self.kids = {i: [] for i in ids}
        for r in curs[3]:
            self.kids[r["parent_id"]].append(
                {"id": r["id"], "title": r["title"], "status": r["status"], "type": r["type"]}
            )
        self.mr = {}
        for r in curs[4]:
            self.mr.setdefault(r["task_id"], {})[r["ref"]] = {
                "state": r["state"],
                "pipeline_status": r["pipeline_status"],
                "pipeline_detail": r["pipeline_detail"],
            }
        self.releases = {r["task_id"]: r["name"] for r in curs[7]}
        # root first: grandparent, then parent
        self.ancestors = {i: [] for i in ids}
        for cur in (curs[6], curs[5]):
            for r in cur:
                self.ancestors[r["task_id"]].append(
                    {"id": r["id"], "title": r["title"], "type": r["type"], "status": r["status"]}
                )

    def apply(self, d, *, deps=True, children=False):
        d["links"] = _apply_mr_state(_links.merged(d), self.mr.get(d["id"]))
        d["mrs"] = _links.mrs_csv(d["links"])
        d["stale"] = _stale(d)
        d["release"] = self.releases.get(d["id"], "")
        if deps:
            d["depends_on"], d["blocking"], d["blocked_by"] = self.deps[d["id"]]
            kids = self.kids[d["id"]]
            if children:
                d["children"] = kids
            d["progress"] = _progress(kids)
            d["ancestors"] = self.ancestors[d["id"]]
        return d


def _task_stmts(task_id, events_limit=30, *, guard=False, docs=False):
    """The statements behind get_task (task row, hydration, recent events): all keyed by the
    id, so one round trip. Parse the cursors with _task_from. guard=True restricts the row to
    boards the caller can read (the write paths already passed their own gate). docs=True adds the linked
    docs: for the answers an agent starts work from (get, claim), not for every write."""
    tid = int(task_id)
    # clamp so a bad value can't dump every event
    limit = max(1, min(int(events_limit), 1000))
    row_filter, row_args0 = authz.read_filter("board") if guard else ("", [])
    if guard:
        scope_sql, scope_args = authz.task_scope()
        row_filter += scope_sql
        row_args = [*row_args0, *scope_args]
    else:
        row_args = []
    return [
        (f"SELECT * FROM tasks WHERE id=%s{row_filter}", (tid, *row_args)),
        *_hydrate_stmts([tid]),
        ("SELECT agent,kind,message,ts FROM events WHERE task_id=%s ORDER BY id DESC LIMIT %s", (tid, limit)),
        *([_docs_stmt(tid)] if docs else []),
    ]


TASK_STMTS = 2 + HYDRATE_STMTS  # without docs


def _task_from(curs, *, docs=False):
    row = curs[0].fetchone()
    if not row:
        return None
    t = dict(row)
    _Hydration(curs[1 : 1 + HYDRATE_STMTS], [t["id"]]).apply(t, children=True)
    t["events"] = [dict(e) for e in curs[1 + HYDRATE_STMTS]]
    if docs:
        t["docs"] = _docs_from(curs[TASK_STMTS])
    return t


def _get_task(c, task_id, events_limit=30, *, last=False):
    return _task_from(c.batch(*_task_stmts(task_id, events_limit, guard=True, docs=True), last=last), docs=True)


def _progress(children):
    """Epic progress: 'done' children count done; 'cancelled' count toward
    total but not done."""
    if not children:
        return None
    return {"done": sum(1 for ch in children if ch["status"] == "done"), "total": len(children)}


def task_board(task_id):
    """Board of a task, live or archived, or None. Not an ACL check: callers apply authz to the result."""
    with _session(write=False) as c:
        row = c.execute(
            "SELECT board FROM tasks WHERE id=%s UNION ALL SELECT board FROM task_archive WHERE task_id=%s LIMIT 1",
            (int(task_id), int(task_id)),
            last=True,
        ).fetchone()
        return row["board"] if row else None


def get_task(task_id, events_limit=30):
    with _session(write=False) as c:
        return _get_task(c, task_id, events_limit, last=True)


def read_task(task_id, events_limit=30):
    """get_task for a reader: a task gc moved to the archive is answered from there, marked `archived: True`.
    Callers that act on the result use get_task, which only knows live tasks. A live task costs one round
    trip; the archive is asked only when there is none."""
    t = _k.get_task(task_id, events_limit)
    if t is None:
        from agent_kanban.core import history  # history imports the core package

        t = history.archived_task(task_id, events_limit)
    return t


# How much of the newest event's message a compact summary carries: it rides along in every claim/update reply.
COMPACT_NOTE_CHARS = 500


def _compact_event(event, task_id):
    """`event` with a long message cut (a copy: the caller's task stays complete)."""
    text = event.get("message") or ""
    cut = (
        f"{text[:COMPACT_NOTE_CHARS]}… [cut, {len(text)} characters; all of it: kanban_get id={task_id} "
        f"or `agent-kanban show {task_id} --full`]"
    )
    return {**event, "message": cut} if len(cut) < len(text) else event


def compact(task):
    """Narrow view for CLI/MCP callers that don't need full event history:
    id/status/lane/title/stale plus assignee/mrs (when set) and the single most recent
    event, its message cut to COMPACT_NOTE_CHARS. An archived task keeps its `archived` mark.
    `task` is the dict shape returned by get_task/add_task/claim/update (with an
    `events` list ordered newest-first); None passes through unchanged.

    A `redacted` marker event (see redact()) is always the newest event right
    after the action it scrubbed, so it's skipped here: surfacing it as
    last_event would hide the actual status/note/mr/etc. that just happened.
    A `description` event carries the whole replaced text: history, not news, so it is skipped too."""
    if task is None:
        return None
    events = task.get("events") or []
    last = next((e for e in events if e.get("kind") not in ("redacted", "description")), events[0] if events else None)
    out = {
        "id": task["id"],
        "status": task["status"],
        "lane": task["lane"],
        "title": task["title"],
        "stale": task.get("stale", False),
    }
    if task.get("archived"):
        out["archived"] = True
    # Empty fields cost tokens in every response; only the full shape keeps them.
    for f in ("assignee", "mrs", "worktree", "blocker_kind", "due_date", "docs", "release", "release_offer"):
        if task.get(f):
            out[f] = task[f]
    # A leased task shows until when it is held, so a second agent can see a live holder (and how
    # soon the lease lapses) without opening the card.
    if task.get("lease_expires_at") is not None:
        out["lease_expires_at"] = task["lease_expires_at"]
    if last:
        out["last_event"] = _compact_event(last, task["id"])
    if task.get("overlap_warning"):
        out["overlap_warning"] = task["overlap_warning"]
    return out


def compact_list_item(task):
    """Narrow view of one row from list_tasks() for kanban_list/CLI `list
    --json`: id/status/priority/lane/title/updated_at plus assignee/mrs/repo when
    non-empty — enough to triage without every description/report/links/lease field.
    Two keys appear only when they carry information (plain tasks pay nothing):
    `blocked_by` (ids of unfinished dependencies) and `progress` ([done, total]
    for a parent with children), so a caller sees "blocked" / "parent" without
    a kanban_get per task. The type and the parents stay in kanban_get (token budget)."""
    out = {
        "id": task["id"],
        "status": task["status"],
        "priority": task["priority"],
        "lane": task["lane"],
        "assignee": task["assignee"],
        "title": task["title"],
        "mrs": task["mrs"],
        "repo": task["repo"],
        "updated_at": task["updated_at"],
    }
    # Empty fields cost tokens on every row; they stay only in the full shape.
    for f in ("assignee", "mrs", "repo"):
        if not task.get(f):
            del out[f]
    if task.get("blocked_by"):
        out["blocked_by"] = task["blocked_by"]
    if task.get("progress"):
        out["progress"] = [task["progress"]["done"], task["progress"]["total"]]
    if task.get("worktree"):
        out["worktree"] = task["worktree"]
    if task.get("blocker_kind"):
        out["blocker_kind"] = task["blocker_kind"]
    if task.get("due_date"):
        out["due_date"] = task["due_date"]
    if task.get("release"):
        out["release"] = task["release"]
    if task.get("lease_expires_at") is not None:
        out["lease_expires_at"] = task["lease_expires_at"]
    return out


# Every key a compact list item can carry, in wire order, with the cell a table row gets when the row
# lacks it. Empty assignee/mrs/repo are dropped from JSON items, so a table column exists only when
# some returned row carries a value.
_COMPACT_ORDER = [
    "id",
    "status",
    "priority",
    "lane",
    "assignee",
    "title",
    "mrs",
    "repo",
    "worktree",
    "lease_expires_at",
    "blocker_kind",
    "due_date",
    "release",
    "updated_at",
    "blocked_by",
    "progress",
]
_TABLE_OPTIONAL = {
    "assignee": "",
    "mrs": "",
    "repo": "",
    "worktree": "",
    "lease_expires_at": "",
    "blocker_kind": "",
    "due_date": "",
    "release": "",
    "blocked_by": [],
    "progress": None,
}


def list_table(items, full=False, fields=None):
    """{"columns":[...],"rows":[[...]]}: list items without repeating every key per row.
    Compact items share the base columns in their canonical order; an optional column
    (assignee, mrs, repo, blocked_by, progress) is added only when some row has it, so
    tables without them cost nothing extra. Full items already share one key set.
    `fields` (what the items were projected to) makes those the columns, in the same order, whether or not
    a row has them; a null cell is a field this list shape does not carry (`description` in a compact list).
    Timestamps are left as they are."""
    present = dict.fromkeys(key for t in items for key in t)
    usual = list(present) if full else _COMPACT_ORDER
    if fields is not None:
        fields = _field_names(fields)
        cols = [c for c in usual if c in fields] + [f for f in fields if f not in usual]
    elif full:
        cols = usual
    else:
        cols = [c for c in usual if c in present or not (items or c in _TABLE_OPTIONAL)]
    return {"columns": cols, "rows": [[t[c] if c in t else _TABLE_OPTIONAL.get(c) for c in cols] for t in items]}


def last_event_id():
    """Highest events.id (0 when empty): the cursor for list_tasks(since=...). Global on purpose: a bare
    counter reveals no content, and list_tasks(since=...) only returns tasks the caller can read."""
    authz.effective()
    with _session(write=False) as c:
        return c.execute("SELECT COALESCE(MAX(id), 0) AS n FROM events", last=True).fetchone()["n"]


def _task_filter(b, lane, assignee, q, blocker_kind=None, release=None):
    """SQL fragment (leading ' AND ...') + args for the scope/board/lane/assignee/q/release filters.
    q matches case-insensitively (ILIKE). Scope first (per-user data
    scope, SYSTEM unfiltered), then the plain board filters."""
    rf, ra = authz.read_filter("board")
    ss, sa = authz.task_scope()
    sql, a = rf + ss, [*ra, *sa]
    if b != "*":
        sql += " AND board=%s"
        a.append(b)
    if lane:
        sql += " AND lane=%s"
        a.append(lane)
    if assignee:
        sql += " AND assignee=%s"
        a.append(assignee)
    if q:
        sql += " AND (title ILIKE %s ESCAPE '\\' OR description ILIKE %s ESCAPE '\\')"
        a += [f"%{_like_esc(q)}%", f"%{_like_esc(q)}%"]
    if blocker_kind:
        sql += " AND blocker_kind=%s"
        a.append(blocker_kind)
    if release:
        sql += (
            " AND EXISTS (SELECT 1 FROM release_tasks rt JOIN releases rl ON rl.id = rt.release_id "
            "WHERE rt.task_id = tasks.id AND rl.board = tasks.board AND lower(rl.name) = lower(%s))"
        )
        a.append(" ".join(release.split()))
    return sql, a


def _hydrate(c, rows):
    """Add links (+MR state), stale, dependency and epic-progress fields to task dicts in place.
    Last statement of a session: it commits."""
    if not rows:
        c.commit()
        return
    ids = [d["id"] for d in rows]
    hyd = _Hydration(c.batch(*_hydrate_stmts(ids), last=True), ids)
    for d in rows:
        hyd.apply(d)


def worktree_bindings(board=None):
    """Every task carrying a bound worktree path: [{id, title, status, assignee, lane, board, worktree}].

    The list a cleanup consults before removing a directory, so it cannot delete a live agent's
    worktree by mistake. Board-readable scope (not per-user): a binding is meant to be seen by
    whoever might sweep it."""
    with _session(write=False) as c:
        rf, ra = authz.read_filter("board")
        sql = f"SELECT id, title, status, assignee, lane, board, worktree FROM tasks WHERE worktree != ''{rf}"
        a = list(ra)
        b = boards.resolve(board)[0]
        if b != "*":
            sql += " AND board=%s"
            a.append(b)
        sql += " ORDER BY id"
        return [dict(r) for r in c.execute(sql, a)]


# The fields a list caller may project to (`fields=`): the compact keys plus the full-shape ones worth
# asking for in bulk. Anything else is refused rather than silently dropped.
LIST_FIELDS = frozenset(
    {
        "id",
        "title",
        "description",
        "description_preview",
        "status",
        "lane",
        "repo",
        "priority",
        "assignee",
        "board",
        "type",
        "parent_id",
        "created_by",
        "created_at",
        "updated_at",
        "lease_expires_at",
        "lease_secs",
        "reaped_at",
        "user_id",
        "assignee_user_id",
        "blocker_kind",
        "due_date",
        "release",
        "worktree",
        "paused_until",
        "resume_hint",
        "report",
        "links",
        "mrs",
        "paths",
        "stale",
        "blocked_by",
        "blocking",
        "depends_on",
        "progress",
        "children",
        "ancestors",
    }
)


def _page(limit, offset):
    """Validate a list page: limit None (all) or 0..LIST_PAGE_MAX, offset >= 0."""
    if isinstance(offset, bool) or not isinstance(offset, int) or 0 > offset:
        raise ValueError("offset must be a non-negative integer")
    if limit is None:
        return None, offset
    if isinstance(limit, bool) or not isinstance(limit, int) or 0 > limit:
        raise ValueError("limit must be a non-negative integer")
    if limit > LIST_PAGE_MAX:
        raise ValueError(f"limit must be at most {LIST_PAGE_MAX}")
    return limit, offset


def _field_names(fields):
    """The names of a projection, each once, in the caller's order."""
    return list(dict.fromkeys(f.strip() for f in fields if f and f.strip()))


def project_fields(items, fields):
    """Keep only `fields` in each item (a caller's projection); refuses unknown field names."""
    fields = _field_names(fields)
    unknown = [f for f in fields if f not in LIST_FIELDS]
    if unknown:
        raise ValueError(f"unknown field(s) {', '.join(unknown)}; fields: {', '.join(sorted(LIST_FIELDS))}")
    return [{k: v for k, v in item.items() if k in fields} for item in items]


def preview_descriptions(items):
    """Swap each item's description for a preview (the bulk-list shape): full text ships only for a
    single card (show/get). Items without a description are untouched."""
    for t in items:
        if "description" in t:
            t["description_preview"] = (t.pop("description") or "")[:DESCRIPTION_PREVIEW_CHARS]
    return items


_SINCE_SQL = " AND id IN (SELECT task_id FROM events WHERE id > %s)"  # tasks with an event newer than the cursor


def list_tasks(
    status=None,
    lane=None,
    assignee=None,
    include_closed=False,
    *,
    board=None,
    q=None,
    since=None,
    blocker_kind=None,
    limit=None,
    offset=0,
    include_backlog=False,
    release=None,
):
    """With no `status`, the active tasks (open, minus the backlog); include_backlog adds the backlog,
    include_closed lifts the status filter altogether. status="backlog" lists the backlog alone.
    since: an events.id cursor; keeps only tasks with an event newer than it. Read the cursor
    (last_event_id) *before* calling, so a change landing in between is seen again, never lost.
    limit/offset page the (priority, id)-ordered result; limit=None means no cap."""
    limit, offset = _page(limit, offset)
    with _session(write=False) as c:
        b = boards.resolve(board)[0]
        sql, a = "SELECT * FROM tasks WHERE true", []
        if status:
            sql += " AND status=%s"
            a.append(status)
        elif not include_closed:
            sql += " AND status = ANY(%s::text[])"
            a.append(list(OPEN if include_backlog else ACTIVE))
        if blocker_kind and blocker_kind not in BLOCKER_KINDS:
            raise ValueError(f"blocker_kind must be one of {', '.join(BLOCKER_KINDS)}")
        fsql, fa = _task_filter(b, lane, assignee, q, blocker_kind, release)
        sql += fsql
        a += fa
        if since is not None:
            sql += _SINCE_SQL
            a.append(int(since))
        sql += " ORDER BY priority, id"
        if limit is not None:
            sql += " LIMIT %s OFFSET %s"
            a += [limit, offset]
        elif offset:
            sql += " OFFSET %s"
            a.append(offset)
        rows = [dict(r) for r in c.execute(sql, a)]
        _hydrate(c, rows)
        return rows


def count_tasks(
    status=None,
    lane=None,
    assignee=None,
    include_closed=False,
    *,
    board=None,
    q=None,
    blocker_kind=None,
    release=None,
    since=None,
):
    """How many tasks match list_tasks' filters (the paging total). Same scope and filters, `since` included."""
    if blocker_kind and blocker_kind not in BLOCKER_KINDS:
        raise ValueError(f"blocker_kind must be one of {', '.join(BLOCKER_KINDS)}")
    with _session(write=False) as c:
        b = boards.resolve(board)[0]
        sql, a = "SELECT COUNT(*) AS n FROM tasks WHERE true", []
        if status:
            sql += " AND status=%s"
            a.append(status)
        elif not include_closed:
            sql += " AND status = ANY(%s::text[])"
            a.append(list(ACTIVE))
        fsql, fa = _task_filter(b, lane, assignee, q, blocker_kind, release)
        sql, a = sql + fsql, a + fa
        if since is not None:
            sql += _SINCE_SQL
            a.append(int(since))
        return c.execute(sql, a).fetchone()["n"]

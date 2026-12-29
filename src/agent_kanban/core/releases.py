"""Releases: the roadmap of a board. A release has a name, a target date (may be empty), a status, a short goal and
may point at a doc of the board. A card is in at most one release (`release_tasks`, keyed by the card).

Like a doc, a release is shared by the whole board; only its cards follow the per-user task scope, so counts and
lists hold what the caller may see. `release_tasks` has no foreign key to tasks: gc moves closed cards to
task_archive, and they keep counting.
"""

from datetime import date

from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards
from agent_kanban.core._base import CLOSED, _event_stmt, _iso_date, _norm_task_ids
from agent_kanban.core.ops import _op_replay, _op_stmts, _scope_op, _store_op_stmts
from agent_kanban.core.reaper import _session
from agent_kanban.core.redact import redact

RELEASE_STATUSES = ("planned", "active", "released", "cancelled")
NAME_MAX = 80
GOAL_MAX = 500
NO_RELEASE = "none"  # not a release name: the web board filters on it for "No release"
_CLOSED_SQL = "('done','cancelled')"
_OPEN_LISTED = 20  # open cards named when releasing is refused
_META = (
    "r.id, r.board, r.name, r.start_date, r.target_date, r.status, r.goal, d.slug AS doc, r.created_at, r.updated_at, "
    "r.updated_by"
)
_FROM = "FROM releases r LEFT JOIN docs d ON d.id = r.doc_id"
_BY_NAME = "r.board=%s AND lower(r.name)=lower(%s)"


# ---- validation --------------------------------------------------------------------------------


def _name(value):
    if not isinstance(value, str):
        raise ValueError("release must be a name (a string)")
    name = " ".join(value.split())
    if not name or len(name) > NAME_MAX or name.lower() == NO_RELEASE or redact(name)[1]:
        raise ValueError(f"a release name is 1-{NAME_MAX} characters, not {NO_RELEASE!r}, and holds no secret")
    return name


def _board(board):
    name = boards.resolve(board)[0]
    if name == "*":
        raise ValueError("a release belongs to one board: name it instead of '*'")
    return name


def _missing(release, board):
    return ValueError(f"release {release!r} not found on board {board!r}")


# ---- reads -------------------------------------------------------------------------------------


def _cards_stmt(where, args):
    """The cards, live and archived, the caller may see in the releases matching `where` (on alias `r`)."""
    scope, scope_args = authz.task_scope()
    old_scope, old_args = authz.archive_scope()
    joined = "FROM release_tasks rt JOIN releases r ON r.id = rt.release_id"
    old = "payload::jsonb #>> '{task,"
    return (
        "SELECT rt.release_id, tasks.id, tasks.title, tasks.status, tasks.type, tasks.priority, tasks.assignee, "
        f"tasks.blocker_kind, tasks.due_date {joined} JOIN tasks ON tasks.id = rt.task_id WHERE {where}{scope} "
        f"UNION ALL SELECT rt.release_id, a.task_id, {old}title}}', {old}status}}', COALESCE({old}type}}', 'task'), "
        f"({old}priority}}')::int, COALESCE({old}assignee}}', ''), COALESCE({old}blocker_kind}}', ''), "
        f"COALESCE({old}due_date}}', '') "
        f"{joined} JOIN task_archive a ON a.task_id = rt.task_id WHERE {where}{old_scope} "
        "ORDER BY priority, id",
        [*args, *scope_args, *args, *old_args],
    )


def _summary(row, cards):
    """A release without its cards: what `release list` and the roadmap show. Days are counted on the calendar of
    the machine running core; a release is late when its date passed and cards are still open."""
    open_cards = [c for c in cards if c["status"] not in CLOSED]
    days = None
    if row["target_date"]:
        days = (date.fromisoformat(row["target_date"]) - date.fromtimestamp(_k._now())).days
    out = {key: row[key] for key in ("board", "name", "status", "target_date", "goal", "doc", "updated_at")}
    if row["start_date"]:
        out["start_date"] = row["start_date"]
    out.update(
        days_left=days,
        late=days is not None and days < 0 and bool(open_cards) and row["status"] not in ("released", "cancelled"),
        progress={"done": sum(c["status"] == "done" for c in cards), "total": len(cards)},
        open=len(open_cards),
        blocked=sum(c["status"] == "blocked" for c in open_cards),
        decisions=sum(c["status"] == "blocked" and c["blocker_kind"] == "decision" for c in open_cards),
    )
    return out


def list_releases(board=None, status=None):
    """{releases: [...]}: by target date, those without a date last. Cancelled ones only when `status` asks for them
    ('cancelled', or 'all'). board '*' = every board the caller can read."""
    board = boards.resolve(board)[0]
    if status not in (None, "all", *RELEASE_STATUSES):
        raise ValueError(f"status must be one of {', '.join(RELEASE_STATUSES)} or all")
    if board == "*":
        readable, args = authz.read_filter("r.board")
        where, args = "true" + readable, list(args)
    else:
        authz.require(board, "read")
        where, args = "r.board=%s", [board]
    if status is None:
        where += " AND r.status != 'cancelled'"
    elif status != "all":
        where, args = where + " AND r.status=%s", [*args, status]
    with _session(write=False) as c:
        rows, cards = c.batch(
            (
                f"SELECT {_META} {_FROM} WHERE {where} "
                "ORDER BY (r.target_date = ''), r.target_date, lower(r.name), r.board",
                args,
            ),
            _cards_stmt(where, args),
            last=True,
        )
        by_release = {}
        for card in cards:
            by_release.setdefault(card["release_id"], []).append(card)
        return {"releases": [_summary(r, by_release.get(r["id"], [])) for r in rows]}


def get_release(release, board=None):
    """One release with its counts per status and every card. A blocked card has `blocker_kind`; `waits_for` lists the
    unfinished dependencies of an open card that are not part of this release."""
    board, release = _board(board), _name(release)
    authz.require(board, "read")
    scope, scope_args = authz.task_scope()
    # A dependency the caller cannot see counts as outside the release wherever it is: saying otherwise would tell
    # its membership.
    other_scope, other_args = authz.task_scope(alias="other")
    with _session(write=False) as c:
        row_cur, card_cur, wait_cur = c.batch(
            (f"SELECT {_META} {_FROM} WHERE {_BY_NAME}", (board, release)),
            _cards_stmt(_BY_NAME, [board, release]),
            (
                "SELECT dep.task_id, dep.depends_on FROM release_tasks rt JOIN releases r ON r.id = rt.release_id "
                "JOIN tasks ON tasks.id = rt.task_id JOIN task_deps dep ON dep.task_id = tasks.id "
                f"JOIN tasks other ON other.id = dep.depends_on WHERE {_BY_NAME} "
                f"AND tasks.status NOT IN {_CLOSED_SQL} AND other.status != 'done' AND NOT EXISTS "
                f"(SELECT 1 FROM release_tasks o WHERE o.task_id = dep.depends_on AND o.release_id = r.id{other_scope})"
                f"{scope} ORDER BY dep.task_id, dep.depends_on",
                (board, release, *other_args, *scope_args),
            ),
            last=True,
        )
        row, cards = row_cur.fetchone(), card_cur.fetchall()
        waits = {}
        for w in wait_cur:
            waits.setdefault(w["task_id"], []).append(w["depends_on"])
    if row is None:
        raise _missing(release, board)
    out, counts = _summary(row, cards), {}
    out["cards"] = []
    for card in cards:
        counts[card["status"]] = counts.get(card["status"], 0) + 1
        item = {key: card[key] for key in ("id", "title", "status", "type", "priority")}
        item.update({key: card[key] for key in ("assignee", "blocker_kind", "due_date") if card[key]})
        if card["id"] in waits:
            item["waits_for"] = waits[card["id"]]
        out["cards"].append(item)
    out["counts"] = counts
    return out


# ---- membership --------------------------------------------------------------------------------


def lookup_stmt(board, release):
    """The release row a new card goes into; the share lock holds it against a concurrent `released`."""
    return (f"SELECT r.id, r.name FROM releases r WHERE {_BY_NAME} FOR SHARE", (board, release))


def _leave_stmt(task_ids, release_id):
    return (
        "DELETE FROM release_tasks WHERE task_id = ANY(%s::bigint[]) AND release_id=%s RETURNING task_id",
        (task_ids, release_id),
    )


def _adopt_stmt(task_ids, release_id, release_name, agent):
    """Put an epic's open children into the release, leaving any that joined one since they were picked, and record
    it on the ones that did join. Returns their ids."""
    return (
        "WITH joined AS (INSERT INTO release_tasks(task_id, release_id) SELECT unnest(%s::bigint[]), %s "
        "ON CONFLICT (task_id) DO NOTHING RETURNING task_id) "
        "INSERT INTO events(task_id, agent, kind, message, ts, user_id) "
        "SELECT task_id, %s, 'release', %s, %s, %s FROM joined RETURNING task_id",
        (task_ids, release_id, agent, f"added to {release_name}", _k._now(), authz.stamp()),
    )


def member_stmt(task_ids, release_id):
    """Put cards into a release, taking them out of any other one."""
    return (
        "INSERT INTO release_tasks(task_id, release_id) SELECT unnest(%s::bigint[]), %s "
        "ON CONFLICT (task_id) DO UPDATE SET release_id = excluded.release_id",
        (task_ids, release_id),
    )


def _children_stmt(parents, board_sql, board_args):
    """Open cards under the epics among `parents` that are in no release yet: what adding an epic offers to add. A card
    already planned elsewhere is left where it is, and so is one of another board."""
    scope, scope_args = authz.task_scope()
    return (
        "SELECT id, parent_id FROM tasks WHERE parent_id IN "
        "(SELECT id FROM tasks WHERE id = ANY(%s::bigint[]) AND type='epic') "
        f"AND board={board_sql} AND status NOT IN {_CLOSED_SQL} "
        f"AND NOT EXISTS (SELECT 1 FROM release_tasks rt WHERE rt.task_id = tasks.id){scope} ORDER BY id",
        (parents, *board_args, *scope_args),
    )


def assign_value(release):
    """The `release` argument of a task write: a normalized name, or '' to take the card out."""
    if not isinstance(release, str):
        raise ValueError("release must be a string (empty = no release)")
    return _name(release) if release.strip() else ""


def assign_reads(task_id, release):
    """The statements core.update needs before it can move one card; feed their cursors to assign_writes."""
    tid = int(task_id)
    board_of = "(SELECT board FROM tasks WHERE id=%s)"
    return [
        (
            f"SELECT r.id, r.name FROM releases r WHERE r.board={board_of} AND lower(r.name)=lower(%s) FOR SHARE",
            (tid, release),
        ),
        (
            "SELECT rt.release_id, r.name FROM release_tasks rt JOIN releases r ON r.id = rt.release_id "
            "WHERE rt.task_id=%s",
            (tid,),
        ),
        _children_stmt([tid], board_of, [tid]),
    ]


def _joined_events(cards, before, target, agent):
    """One event per card that changed release; `before` maps a card to the release it was in."""
    return [
        _event_stmt(
            t,
            agent,
            "release",
            f"moved from {before[t]['name']} to {target}" if t in before else f"added to {target}",
        )
        for t in cards
    ]


def assign_writes(curs, task_id, board, release, with_children, agent):
    """(statements, offer): move the card into `release` ('' takes it out). With an epic, `offer` lists the open
    children that are in no release; `with_children` adds them instead."""
    tid = int(task_id)
    target, current, kids = curs[0].fetchone(), curs[1].fetchone(), [r["id"] for r in curs[2]]
    if not release:
        if current is None:
            return [], []
        out = _event_stmt(tid, agent, "release", f"removed from {current['name']}")
        return [("DELETE FROM release_tasks WHERE task_id=%s", (tid,)), out], []
    if target is None:
        raise _missing(release, board)
    joined = [] if current and current["release_id"] == target["id"] else [tid]
    before = {tid: current} if current else {}
    writes = []
    if joined:
        writes = [member_stmt(joined, target["id"]), *_joined_events(joined, before, target["name"], agent)]
    if with_children and kids:
        writes.append(_adopt_stmt(kids, target["id"], target["name"], agent))
    return writes, [] if with_children else kids


# ---- writes ------------------------------------------------------------------------------------


def _open_cards_error(release, cards):
    named = ", ".join(
        f"#{c['id']} ({c['status']}{': ' + c['blocker_kind'] if c['blocker_kind'] else ''})"
        for c in cards[:_OPEN_LISTED]
    )
    more = f" and {len(cards) - _OPEN_LISTED} more" if len(cards) > _OPEN_LISTED else ""
    return ValueError(
        f"release {release!r} still has {len(cards)} open card(s): {named}{more}; "
        "pass force=true (MCP) / --force (CLI) to release it anyway"
    )


def write_release(
    release,
    agent,
    board=None,
    op_id=None,
    *,
    create=False,
    name=None,
    target_date=None,
    status=None,
    goal=None,
    doc=None,
    tasks=None,
    remove_tasks=None,
    with_children=False,
    force=False,
    start_date=None,
):
    """Create (`create`) or change a release, found by its name on the board. `name` renames it; '' clears
    `start_date`, `target_date`, `goal` or `doc` (the slug of a doc of the board). `tasks` moves cards of the board in,
    `remove_tasks` takes them out; with an epic among `tasks`, `release_offer` in the result lists its open children
    that are in no release, and `with_children` adds them. Marking it released while cards are open needs `force`."""
    release, board = _name(release), _board(board)
    if not isinstance(agent, str) or not agent.strip() or len(agent) > 100:
        raise ValueError("agent is required (at most 100 characters)")
    agent = redact(agent)[0]
    new_name = None if name is None else _name(name)
    if create and new_name is not None:
        raise ValueError("`name` renames a release: not with create")
    if target_date is not None:
        _iso_date(target_date, "target_date")
    if start_date is not None:
        _iso_date(start_date, "start_date")
    if status is not None and status not in RELEASE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(RELEASE_STATUSES)}")
    if goal is not None:
        if not isinstance(goal, str) or len(goal) > GOAL_MAX:
            raise ValueError(f"goal must be a string of at most {GOAL_MAX} characters")
        goal = redact(goal.strip())[0]
    if doc is not None and not isinstance(doc, str):
        raise ValueError("doc must be the slug of a doc")
    link, unlink = _norm_task_ids(tasks), _norm_task_ids(remove_tasks)
    if both := set(link) & set(unlink):
        raise ValueError(f"task {min(both)} is both added and removed")
    if (
        not create
        and not (link or unlink)
        and all(v is None for v in (new_name, start_date, target_date, status, goal, doc))
    ):
        raise ValueError("nothing to change")

    op_id = _scope_op(op_id)
    new_board = False
    if create:
        new_board = authz.ensure_board_access(board, "write")
    else:
        authz.require(board, "write")
    scope, scope_args = authz.task_scope()
    old_scope, old_args = authz.archive_scope()
    ids = link + unlink
    now, user = _k._now(), authz.stamp()
    with _session(write=True) as c:
        prefix = _op_stmts(op_id)
        setup = [boards.ensure_stmt(board), boards.lanes_stmt(board)] if create else []
        curs = c.batch(
            *prefix,
            *setup,
            ("SELECT * FROM releases WHERE board=%s AND lower(name)=lower(%s) FOR UPDATE", (board, release)),
            ("SELECT id FROM releases WHERE board=%s AND lower(name)=lower(%s)", (board, new_name)),
            ("SELECT id FROM docs WHERE board=%s AND slug=%s", (board, doc)),
            (
                f"SELECT id, TRUE AS live FROM tasks WHERE id = ANY(%s::bigint[]) AND board=%s{scope} UNION ALL "
                f"SELECT task_id, FALSE FROM task_archive WHERE task_id = ANY(%s::bigint[]) AND board=%s{old_scope}",
                (ids, board, *scope_args, ids, board, *old_args),
            ),
            _children_stmt(link, "%s", [board]),
        )
        hit, result = _op_replay(curs, op_id, "write_release")
        if hit:
            return result
        curs = curs[len(prefix) :]
        if create:
            if boards.parse_lanes_state(curs[1])[1]:
                raise ValueError(f"board {board!r} is archived: unarchive it to add releases")
            curs = curs[2:]
        row, clash, doc_row = (cur.fetchone() for cur in curs[:3])
        live = {r["id"]: r["live"] for r in curs[3]}
        if create and row is not None:
            raise ValueError(f"release {row['name']!r} already exists on board {board!r}")
        if not create and row is None:
            raise _missing(release, board)
        if clash is not None and clash["id"] != row["id"]:
            raise ValueError(f"release {new_name!r} already exists on board {board!r}")
        if doc and doc_row is None:
            raise ValueError(f"doc {doc!r} not found on board {board!r}")
        if lost := set(ids) - set(live):
            raise ValueError(f"task {min(lost)} not found on board {board!r}")
        children = [r for r in curs[4] if r["id"] not in ids]
        kids = [r["id"] for r in children]

        old_status = row["status"] if row else None
        final_status = status or old_status or "planned"
        first = (row["start_date"] if row else "") if start_date is None else start_date
        target = (row["target_date"] if row else "") if target_date is None else target_date
        if first and target and first > target:
            raise ValueError(f"start_date {first} is after target_date {target}")
        if row is None:
            final_name = release
            made = c.execute(
                "INSERT INTO releases(board, name, start_date, target_date, status, goal, doc_id, created_at, updated_at, "
                "updated_by, user_id) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (board, lower(name)) DO NOTHING RETURNING id",
                (
                    board,
                    release,
                    first,
                    target,
                    final_status,
                    goal or "",
                    doc_row["id"] if doc_row else None,
                    now,
                    now,
                    agent,
                    user,
                ),
            ).fetchone()
            if made is None:  # somebody created it between the read and the insert
                raise ValueError(f"release {release!r} was just created by somebody else")
            rid, writes = made["id"], []
        else:
            rid, final_name = row["id"], new_name or row["name"]
            writes = [
                (
                    "UPDATE releases SET name=%s, start_date=%s, target_date=%s, status=%s, goal=%s, doc_id=%s, updated_at=%s, "
                    "updated_by=%s, user_id=%s WHERE id=%s",
                    (
                        final_name,
                        first,
                        target,
                        final_status,
                        row["goal"] if goal is None else goal,
                        row["doc_id"] if doc is None else doc_row["id"] if doc_row else None,
                        now,
                        agent,
                        user,
                        rid,
                    ),
                )
            ]
        before = {
            r["task_id"]: r
            for r in c.execute(
                "SELECT rt.task_id, rt.release_id, r.name FROM release_tasks rt "
                "JOIN releases r ON r.id = rt.release_id WHERE rt.task_id = ANY(%s::bigint[])",
                (link + unlink,),
            )
        }
        joined = [t for t in link if t not in before or before[t]["release_id"] != rid]
        left = [t for t in unlink if t in before and before[t]["release_id"] == rid]
        # an archived card has no timeline any more, so only live ones get an event
        if joined:
            writes.append(member_stmt(joined, rid))
            writes += _joined_events([t for t in joined if live.get(t, True)], before, final_name, agent)
        if with_children and kids:
            joined = joined + sorted(r["task_id"] for r in c.execute(*_adopt_stmt(kids, rid, final_name, agent)))
        if row is not None and final_name != row["name"]:
            # task polling follows card events: without one, a poller keeps the old name
            writes.append(
                (
                    "INSERT INTO events(task_id, agent, kind, message, ts, user_id) "
                    "SELECT rt.task_id, %s, 'release', %s, %s, %s FROM release_tasks rt "
                    "JOIN tasks ON tasks.id = rt.task_id WHERE rt.release_id=%s",
                    (agent, f"renamed {row['name']} to {final_name}", now, user, rid),
                )
            )
        if left:
            # Only what is still in this release: another writer may have moved a card since it was read.
            gone = {r["task_id"] for r in c.execute(*_leave_stmt(left, rid))}
            left = [t for t in left if t in gone]
            writes += [_event_stmt(t, agent, "release", f"removed from {final_name}") for t in left if live[t]]
        cards = c.batch(*writes, _cards_stmt("r.id=%s", [rid]))[-1]
        if final_status == "released" and old_status != "released" and not force:
            still_open = [card for card in cards if card["status"] not in CLOSED]
            if still_open:
                raise _open_cards_error(final_name, still_open)  # the session rolls everything back
        out = {
            "board": board,
            "release": final_name,
            "status": final_status,
            "created": row is None,
            "added": joined,
            "removed": left,
        }
        if kids and not with_children:
            out["release_offer"] = kids
            # the epics offering them: confirming with these and with_children adds only cards still in no release
            out["release_offer_of"] = sorted({r["parent_id"] for r in children})
        if op_id:
            c.batch(*_store_op_stmts(op_id, out, "write_release"), last=True)
    if new_board:
        authz.invalidate()
    return out

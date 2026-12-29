"""Agent presence (heartbeats into `presence`), timeline-only events, and the agents listing."""

import re

from agent_kanban import config
from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards
from agent_kanban.core._base import ACTIVE, LEASE_SECS_DEFAULT, STALE_SECS, _agent_role, _event_stmt
from agent_kanban.core.reaper import _session
from agent_kanban.core.redact import redact
from agent_kanban.core.transitions import LEASED, WORKER

# The conflict target is the per-user key (2026-10-22): two users may run agents with the same
# name on one board, and each keeps its own row (with the auth off there is no user, so it folds
# to 0 and the old one-row-per-name shape stays).
_TOUCH_CONFLICT = """ ON CONFLICT(board, name, COALESCE(user_id, 0)) DO UPDATE SET role=excluded.role,
                   last_seen=excluded.last_seen,
                   task_id=COALESCE(excluded.task_id, presence.task_id),
                   note=COALESCE(%s, presence.note), user_id=COALESCE(excluded.user_id, presence.user_id)"""


_TOUCH_SQL = (
    "INSERT INTO presence(board,name,role,last_seen,task_id,note,user_id) VALUES(%s,%s,%s,%s,%s,COALESCE(%s,''),%s)"
    + _TOUCH_CONFLICT
)


def _touch_stmts(agent, board, task_id=None, note=None, *, board_from_task=False):
    """[presence upsert] for `agent`, or [] when there is no agent (statements, not a call, so
    callers can fold it into a batch). board_from_task=True takes the board from the task row
    (falling back to `board`), saving the lookup round trip."""
    if not agent:
        return []
    uid = authz.stamp()
    if board_from_task and task_id:
        sql = _TOUCH_SQL.replace("VALUES(%s,%s,", "VALUES(COALESCE((SELECT board FROM tasks WHERE id=%s), %s),%s,", 1)
        return [(sql, (task_id, board, agent, _agent_role(agent), _k._now(), task_id, note, uid, note))]
    return [(_TOUCH_SQL, (board, agent, _agent_role(agent), _k._now(), task_id, note, uid, note))]


def _touch_agent(c, agent, board, task_id=None, note=None):
    for stmt in _k._touch_stmts(agent, board, task_id, note):
        c.execute(*stmt)


# kanban_agents/CLI `agents`: an agent idle past this with no open task is
# hidden by default (--all/all=true shows them).
IDLE_SECS = config.setting("defaults", "idle_secs", 24 * 3600, env="KANBAN_IDLE_SECS")


def agent_is_idle(a):
    return a["age_secs"] > IDLE_SECS and not a.get("open_task_ids")


def compact_agent(a):
    """Narrow view of one agents() row for kanban_agents/CLI `agents --json`:
    name/role/last_seen/stale plus open_task_ids when the agent holds any (an empty
    list is dropped: it costs tokens on every row and means "nothing open")."""
    out = {
        "name": a["name"],
        "role": a["role"],
        "last_seen": a["last_seen"],
        "stale": a["stale"],
    }
    if a.get("open_task_ids"):
        out["open_task_ids"] = a["open_task_ids"]
    return out


def _task_probe(task_id):
    """Row to feed authz.check_task after a guarded write that matched nothing (or to explain why)."""
    return ("SELECT id, board, lane, assignee, user_id FROM tasks WHERE id=%s", (task_id,))


def heartbeat(agent, task_id=None, note=None):
    """One round trip: lease extension, presence upsert and events in a single pipeline. Under
    authorization every write carries a SQL guard (writable board, owner-lane rule) and a probe
    row in the same pipeline decides the error afterwards, so the round trip count is unchanged."""
    authz.effective()  # fail closed before touching the database
    guard, gargs = authz.write_guard("t")
    note_clean, hit = redact(note) if note else (note, False)
    tid = int(task_id) if task_id else None
    now = _k._now()
    default_board = boards.resolve(optional=tid is not None)[0]
    default_board = "default" if default_board == "*" else default_board
    if guard and not tid:
        authz.require(default_board, "write")  # presence-only heartbeat lands on the default board
    with _session(write=True) as c:
        stmts = []
        if tid and agent and _agent_role(agent) == WORKER:
            stmts.append(
                (
                    "UPDATE tasks t SET lease_expires_at=%s + COALESCE(NULLIF(lease_secs, 0), %s) "
                    f"WHERE t.id=%s AND t.assignee=%s AND t.status = ANY(%s::text[])"
                    " AND (t.assignee_user_id IS NULL OR t.assignee_user_id = %s::bigint)"
                    f"{guard}",
                    (now, LEASE_SECS_DEFAULT, tid, agent, list(LEASED), authz.stamp(), *gargs),
                )
            )
        if guard and tid:
            if agent:
                stmts.append(
                    (
                        "INSERT INTO presence(board,name,role,last_seen,task_id,note,user_id) "
                        "SELECT t.board,%s,%s,%s,%s,COALESCE(%s,''),%s::bigint FROM tasks t "
                        f"WHERE t.id=%s{guard}" + _TOUCH_CONFLICT,
                        (agent, _agent_role(agent), now, tid, note_clean, authz.stamp(), tid, *gargs, note_clean),
                    )
                )
        else:
            stmts += _k._touch_stmts(agent, default_board, tid, note_clean, board_from_task=True)

        def guarded_event(kind, message):
            if not guard:
                return _event_stmt(tid, agent, kind, message)
            return (
                "INSERT INTO events(task_id,agent,kind,message,ts,user_id) SELECT %s,%s,%s,%s,%s,%s::bigint FROM tasks t "
                f"WHERE t.id=%s{guard}",
                (tid, agent, kind, message, _k._now(), authz.stamp(), tid, *gargs),
            )

        if tid and note_clean:
            stmts.append(guarded_event("heartbeat", note_clean))
        if hit and tid:
            stmts.append(guarded_event("redacted", "fields=note"))
        if not (guard and tid):
            # The task must exist even with the auth off: the probe rides in the same pipeline, so
            # it costs no round trip, and a heartbeat for a task that is gone says so.
            if tid:
                probe = c.batch(*stmts, _task_probe(tid), last=True)[-1].fetchone()
                if probe is None:
                    raise ValueError(f"task {tid} not found")
            elif stmts:
                c.batch(*stmts, last=True)
            return {"ok": True, "agent": agent, "ts": now}
        probe = c.batch(*stmts, _task_probe(tid), last=True)[-1].fetchone()
        if probe is None:
            raise ValueError(f"task {tid} not found")
        authz.check_task(probe, "event", agent=agent)
        return {"ok": True, "agent": agent, "ts": now}


_EVENT_KIND_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")


def _event_kind(kind):
    """A kind is an identifier, not text: anything else, a secret included, is refused without repeating it."""
    if not isinstance(kind, str) or not _EVENT_KIND_RE.fullmatch(kind) or redact(kind)[1]:
        raise ValueError(
            "event kind must be a short name (a-z, 0-9 and _, up to 40 characters); put text in the message"
        )
    return kind


def add_event(task_id, agent, kind, message=""):
    """Append an event to a task's timeline without touching its status, lease or
    the agent's presence (e.g. a hook noting that a session ended)."""
    authz.effective()  # fail closed before touching the database
    kind = _event_kind(kind)
    guard, gargs = authz.write_guard("t")
    with _session(write=True) as c:
        tid = int(task_id)
        clean, hit = redact(message) if message else (message, False)
        exists = f"SELECT %s,%s,%s,%s,%s,%s::bigint WHERE EXISTS (SELECT 1 FROM tasks t WHERE t.id=%s{guard})"
        uid = authz.stamp()
        stmts = [
            (
                "INSERT INTO events(task_id,agent,kind,message,ts,user_id) " + exists,
                (tid, agent, kind, clean or "", _k._now(), uid, tid, *gargs),
            )
        ]
        if hit:
            stmts.append(
                (
                    "INSERT INTO events(task_id,agent,kind,message,ts,user_id) " + exists,
                    (tid, agent, "redacted", "fields=message", _k._now(), uid, tid, *gargs),
                )
            )
        first = c.batch(*stmts, last=True)[0]
        if first.rowcount == 0:
            if guard:  # nothing matched: say why (hidden task = same text as a missing one)
                row = c.execute(*_task_probe(tid), last=True).fetchone()
                if row is not None:
                    authz.check_task(row, "event", agent=agent)
            raise ValueError(f"task {task_id} not found")
        return {"ok": True}


def agents(board=None):
    """Presence rows (one per (board, name)) with age/stale/open task ids. One round trip."""
    with _session(write=False) as c:
        b = boards.resolve(board)[0]
        now = _k._now()
        # Per-user scope (2026-10-21): presence rows are stamped with user_id — a signed-in user
        # sees only their own agents' presence; open-task ids follow the task scope.
        rf0, ra0 = authz.read_filter("board")
        sP, saP = authz.presence_scope()
        rfP, raP = rf0 + sP, [*ra0, *saP]
        sT, saT = authz.task_scope()
        rfT, raT = rf0 + sT, [*ra0, *saT]
        pres_sql, pres_args = (
            (
                "SELECT p.*, (SELECT u.email FROM users u WHERE u.id = p.user_id) AS user_email "
                f"FROM presence p WHERE true{rfP}"
            ),
            list(raP),
        )
        if b != "*":
            pres_sql, pres_args = pres_sql + " AND board=%s", [*raP, b]
        pres_cur, open_cur = c.batch(
            (pres_sql, pres_args),
            # every agent's open task ids in one query
            (
                f"SELECT id, board, assignee FROM tasks WHERE assignee != '' AND status = ANY(%s::text[]){rfT}"
                " ORDER BY id",
                (list(ACTIVE), *raT),
            ),
            last=True,
        )
        open_by = {}  # (board, assignee) -> [task ids]
        for r in open_cur:
            open_by.setdefault((r["board"], r["assignee"]), []).append(r["id"])
        out = []
        for r in pres_cur:
            d = dict(r)
            d["age_secs"] = int(now - (d["last_seen"] or 0))
            d["stale"] = d["age_secs"] > STALE_SECS
            d["open_task_ids"] = open_by.get((d["board"], d["name"]), [])
            # whose agent it is: two users may run agents with the same name on one board
            d["user"] = d.pop("user_email", None) or ""
            out.append(d)
        out.sort(key=lambda d: d["last_seen"] or 0, reverse=True)
        return out

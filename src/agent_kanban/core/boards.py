"""Board resolution and management. A board is one project's task space.

Resolution order: explicit arg > KANBAN_BOARD env > .agent-kanban.toml walking
up from cwd > git common dir (worktrees fold back to the main repo) > "default".
"""

import contextvars
import json
import os
import re
import stat
import subprocess
import tomllib
from contextlib import contextmanager

from agent_kanban import core as _k  # the _now seam, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core.redact import redact
from agent_kanban.core.transitions import PRIVILEGED, role_of

BOARD_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
LANE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
DEFAULT_LANES = ["worker", "owner"]

_RESOLVE_CACHE = {}  # cwd -> (source stamp, (board, source))
_REQUEST = contextvars.ContextVar("kanban_request_board", default=None)  # (board|None, source, missing-msg)


def _reset_cache():
    """Test hook: forget cached resolve() results."""
    _RESOLVE_CACHE.clear()


def slugify(s):
    s = re.sub(r"[^a-z0-9._-]+", "-", (s or "").lower()).strip("-")[:64].strip("-")
    return s or "default"


def _check_name(name, source):
    if not isinstance(name, str) or not BOARD_RE.match(name):
        raise ValueError(f"invalid board name {name!r} from {source}")
    return name


def _toml_board(cwd):
    """Walk cwd -> / looking for .agent-kanban.toml with a `board` key."""
    d = os.path.abspath(cwd)
    while True:
        p = os.path.join(d, ".agent-kanban.toml")
        if os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    data = tomllib.load(f)
            except tomllib.TOMLDecodeError as e:
                raise ValueError(f"invalid config {p}: {e}")
            b = data.get("board")
            if b:
                return b, f"toml:{p}"
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


def _source_stamp(cwd):
    """A fingerprint of what resolve() reads off the disk: every .agent-kanban.toml above `cwd` and
    the git marker. A change means the cached board name may be stale, so it is part of the key."""
    tomls = []
    git = None
    d = os.path.abspath(cwd)
    while True:
        p = os.path.join(d, ".agent-kanban.toml")
        try:
            st = os.stat(p)
        except OSError:
            pass
        else:
            tomls.append((p, st.st_mtime_ns, st.st_size))
        if git is None:
            g = os.path.join(d, ".git")
            try:
                st = os.stat(g)
            except OSError:
                pass
            else:
                # A worktree's .git is a file pointing at the main repo, so its content matters.
                git = (g, st.st_mtime_ns) if stat.S_ISREG(st.st_mode) else (g, None)
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return (tuple(tomls), git)


def _git_board(cwd):
    try:
        r = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    p = r.stdout.strip()
    if not p:
        return None
    if os.path.basename(p) == ".git":
        name = slugify(os.path.basename(os.path.dirname(p)))
    else:
        name = slugify(os.path.basename(p).removesuffix(".git"))
    return name, f"git:{p}"


@contextmanager
def request_board(board=None, source="request", missing="no board given"):
    """Server side of a remote call: inside this block resolve() never looks at the server's own
    env/cwd/git (that would be the pod's, not the caller's). A caller that names no board gets `board`
    (the one its client resolved) or, when that is None, the `missing` error."""
    if board is not None and board != "*":
        _check_name(board, source)
    token = _REQUEST.set((board, source, missing))
    try:
        yield
    finally:
        _REQUEST.reset(token)


def resolve(explicit=None, cwd=None, *, optional=False):
    """Return (board, source). '*' is passed through verbatim — only valid for
    list-style callers, which decide what to do with it. `optional`: the caller can do without a
    default board (it only wants one as a fallback); inside request_board() with no board that yields
    ("default", "default") instead of an error."""
    if not explicit:
        req = _REQUEST.get()
        if req is not None:
            if req[0]:
                return req[0], req[1]
            if optional:
                return "default", "default"
            raise ValueError(req[2])
    cwd = cwd or os.getcwd()
    if explicit:
        return (explicit, "arg") if explicit == "*" else (_check_name(explicit, "arg"), "arg")
    env = os.environ.get("KANBAN_BOARD")
    if env:
        return (env, "env") if env == "*" else (_check_name(env, "env"), "env")
    # The board can come from the filesystem - a .agent-kanban.toml or the git repo - and both can
    # change while the process runs, so the cache is keyed on a stamp of the files that decide it.
    stamp = _source_stamp(cwd)
    hit = _RESOLVE_CACHE.get(cwd)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    found = _toml_board(cwd)
    if found:
        out = (_check_name(found[0], found[1]), found[1])
    else:
        found = _git_board(cwd)
        out = found if found else ("default", "default")
    _RESOLVE_CACHE[cwd] = (stamp, out)
    return out


def _session(write):
    """Lazy import to avoid the core <-> boards import cycle."""
    from agent_kanban import core

    return core._session(write)


def ensure_stmt(name, description="", returning=False):
    """Statement that creates the board with default lanes if it does not exist yet. A board created
    on behalf of a user records `owner_user_id` and makes the creator (plus every `[auth]
    bootstrap_admins` user that already exists) an admin member, in the same statement. One the operator
    creates (SYSTEM: the CLI on the server, or no auth) belongs to the `[auth] owners` who signed in before.
    `returning=True` makes the statement yield one row (the name) only when it created the board."""
    creator, admin_emails = authz.board_creation_stamp()
    insert = (
        "INSERT INTO boards(name, lanes, created_at, owner_user_id, description) VALUES(%s,%s,%s,%s,%s) "
        "ON CONFLICT (name) DO NOTHING"
    )
    args = (name, json.dumps(DEFAULT_LANES), _k._now(), creator, description)
    members = (
        "INSERT INTO board_members(board, user_id, role) SELECT ins.name, u.id, 'admin' FROM ins "
        "JOIN users u ON u.id = %s::bigint OR lower(u.email) = ANY(%s::text[]) OR (%s AND u.is_owner) "
        "ON CONFLICT (board, user_id) DO NOTHING"
    )
    if returning:
        return (
            f"WITH ins AS ({insert} RETURNING name), m AS ({members}) SELECT name FROM ins",
            (*args, creator, admin_emails, creator is None),
        )
    return (f"WITH ins AS ({insert} RETURNING name) {members}", (*args, creator, admin_emails, creator is None))


def ensure_board(c, name):
    c.execute(*ensure_stmt(name))


def lanes_stmt(name):
    return ("SELECT lanes, archived_at FROM boards WHERE name=%s", (name,))


def parse_lanes(cur):
    return parse_lanes_state(cur)[0]


def parse_lanes_state(cur):
    """(lanes, archived) from a `lanes_stmt` cursor; a board that does not exist yet has the defaults."""
    r = cur.fetchone()
    if not r:
        return list(DEFAULT_LANES), False
    return json.loads(r["lanes"]), r.get("archived_at") is not None


def lanes(c, name):
    return parse_lanes(c.execute(*lanes_stmt(name)))


def add_lane(board, lane):
    _check_name(board, "arg")
    if not LANE_RE.match(lane or ""):
        raise ValueError(f"invalid lane name {lane!r}")
    created = authz.ensure_board_access(board, "admin")
    with _session(write=True) as c:
        # One row lock for the read-modify-write: concurrent add-lane calls must not lose a lane.
        _, cur_cur = c.batch(ensure_stmt(board), ("SELECT lanes FROM boards WHERE name=%s FOR UPDATE", (board,)))
        cur = parse_lanes(cur_cur)
        if lane not in cur:
            cur.append(lane)
            c.execute("UPDATE boards SET lanes=%s WHERE name=%s", (json.dumps(cur), board), last=True)
    if created:
        authz.invalidate()
    return {"board": board, "lanes": cur}


def wip_limits_stmt(board):
    return ("SELECT wip_limits FROM boards WHERE name=%s", (board,))


def parse_wip_limits(cur):
    r = cur.fetchone()
    return json.loads(r["wip_limits"]) if r and r["wip_limits"] else {}


def _wip_limits(c, board):
    return parse_wip_limits(c.execute(*wip_limits_stmt(board)))


def set_wip(board, lane, limit):
    """Set (or clear, limit=None) the WIP limit for one lane of a board."""
    _check_name(board, "arg")
    if not LANE_RE.match(lane or ""):
        raise ValueError(f"invalid lane name {lane!r}")
    if limit is not None and (not isinstance(limit, int) or limit < 0):
        raise ValueError(f"wip limit must be a non-negative integer, got {limit!r}")
    created = authz.ensure_board_access(board, "admin")
    with _session(write=True) as c:
        _, cur_cur = c.batch(ensure_stmt(board), ("SELECT wip_limits FROM boards WHERE name=%s FOR UPDATE", (board,)))
        cur = parse_wip_limits(cur_cur)
        if limit is None:
            cur.pop(lane, None)
        else:
            cur[lane] = limit
        c.execute("UPDATE boards SET wip_limits=%s WHERE name=%s", (json.dumps(cur), board), last=True)
    if created:
        authz.invalidate()
    return {"board": board, "wip_limits": cur}


def list_wip(board):
    _check_name(board, "arg")
    created = authz.ensure_board_access(board, "read")
    with _session(write=True) as c:
        _, cur_cur = c.batch(ensure_stmt(board), wip_limits_stmt(board), last=True)
        out = {"board": board, "wip_limits": parse_wip_limits(cur_cur)}
    if created:
        authz.invalidate()
    return out


def _rename_stored_ops(c, old, new):
    """Point the stored results of idempotent calls at the new board name: a replay of a call made
    before the rename is checked against the board its result names, and the old name is gone."""
    rows = c.execute(
        "SELECT op_id, result FROM ops WHERE result IS NOT NULL AND position(%s in result) > 0", (old,)
    ).fetchall()
    updates = []
    for row in rows:
        try:
            res = json.loads(row["result"])
        except (TypeError, ValueError):
            continue
        if isinstance(res, dict) and res.get("board") == old:
            res["board"] = new
            updates.append(
                (
                    "UPDATE ops SET result=%s WHERE op_id=%s",
                    (json.dumps(res, ensure_ascii=False, default=str), row["op_id"]),
                )
            )
    if updates:
        c.batch(*updates)


def rename_board(old, new, agent):
    """Rename a board, updating tasks/presence/boards atomically. Task ids are
    unchanged. Privileged roles only; under authorization: a board admin (never an API token)."""
    if authz.effective().kind == "system":
        if role_of(agent) not in PRIVILEGED:
            raise ValueError(f"only a privileged role can rename a board (agent {agent!r} is {role_of(agent)})")
    else:
        authz.require(old, "admin")
    _check_name(new, "arg")
    with _session(write=True) as c:
        old_cur, new_cur = c.batch(
            ("SELECT 1 FROM boards WHERE name=%s", (old,)), ("SELECT 1 FROM boards WHERE name=%s", (new,))
        )
        if not old_cur.fetchone():
            raise ValueError(f"board {old!r} does not exist")
        if new_cur.fetchone():
            raise ValueError(f"board {new!r} already exists")
        c.batch(
            ("UPDATE tasks SET board=%s WHERE board=%s", (new, old)),
            ("UPDATE presence SET board=%s WHERE board=%s", (new, old)),
            ("UPDATE board_members SET board=%s WHERE board=%s", (new, old)),
            ("UPDATE task_archive SET board=%s WHERE board=%s", (new, old)),
            ("UPDATE boards SET name=%s WHERE name=%s", (new, old)),
        )
        _rename_stored_ops(c, old, new)
        _RESOLVE_CACHE.clear()  # cached resolve() results may still name the old board
        authz.invalidate()
        return {"ok": True, "board": new}


def list_boards(include_archived=False):
    """Boards the caller may see, with lane/WIP config, description and per-status counts. Archived boards
    are left out unless `include_archived`."""
    where, args = authz.read_filter("name")
    cwhere, cargs = authz.read_filter("board")
    live = "" if include_archived else " AND archived_at IS NULL"
    with _session(write=False) as c:
        board_cur, count_cur = c.batch(
            (
                f"SELECT name, lanes, wip_limits, description, archived_at FROM boards WHERE true{where}{live} "
                'ORDER BY name COLLATE "C"',
                args,
            ),
            (f"SELECT board, status, COUNT(*) AS n FROM tasks WHERE true{cwhere} GROUP BY board, status", cargs),
            last=True,
        )
        counts = {}
        for row in count_cur:
            counts.setdefault(row["board"], {})[row["status"]] = row["n"]
        return [
            {
                "name": r["name"],
                "lanes": json.loads(r["lanes"]),
                "wip_limits": json.loads(r["wip_limits"] or "{}"),
                "counts": counts.get(r["name"], {}),
                "description": r["description"],
                "archived": r["archived_at"] is not None,
            }
            for r in board_cur
        ]


# --- board management: create / details / edit / archive / delete (admin; a hidden board is a missing one) ---

DESCRIPTION_MAX = 2000
_TABLE_LABEL = {
    "tasks": "task(s)",
    "task_archive": "archived task(s)",
    "presence": "agent presence row(s)",
    "docs": "doc(s)",
}
# Rows that go away with the board itself. Releases hold no work of their own: their cards are tasks, which block
# the delete on their own.
_OWNED_TABLES = ("boards", "board_members", "board_repos", "releases")
FORGET_UNLINKED_REPOS = "DELETE FROM repos r WHERE NOT EXISTS (SELECT 1 FROM board_repos br WHERE br.repo_id = r.id)"


def _not_found(name):
    return authz.PermissionDenied(f"board {name!r} not found", hidden=True)


def _valid_name(name):
    return isinstance(name, str) and BOARD_RE.match(name) is not None


def _description(value):
    if not isinstance(value, str):
        raise ValueError("description must be a string")
    value = redact(value.strip())[0]
    if len(value) > DESCRIPTION_MAX:
        raise ValueError(f"description is too long ({len(value)} > {DESCRIPTION_MAX} characters)")
    return value


def require_existing(name, action="read"):
    """Authorize `action` on board `name` and make sure it exists. A board the caller cannot see, an
    invalid name and an unknown board all raise the same hidden 'not found'."""
    if not _valid_name(name):
        authz.effective()  # an unauthenticated caller still gets AuthRequired, not 'not found'
        raise _not_found(name)
    authz.require(name, action)
    with _session(write=False) as c:
        row = c.execute("SELECT 1 FROM boards WHERE name=%s", (name,), last=True).fetchone()
    if row is None:
        raise _not_found(name)


def board_details(name):
    """Everything the board page shows: config, owner, stats, live agents and last activity."""
    require_existing(name, "read")
    from agent_kanban import core

    now = core._now()
    with _session(write=False) as c:
        row_cur, task_cur, members_cur, live_cur = c.batch(
            (
                "SELECT b.name, b.description, b.lanes, b.wip_limits, b.created_at, b.owner_user_id, "
                "b.archived_at, u.email AS owner_email FROM boards b LEFT JOIN users u ON u.id = b.owner_user_id "
                "WHERE b.name=%s",
                (name,),
            ),
            (
                "SELECT status, lane, COUNT(*) AS n, MAX(updated_at) AS last FROM tasks WHERE board=%s "
                "GROUP BY status, lane",
                (name,),
            ),
            ("SELECT COUNT(*) AS n FROM board_members WHERE board=%s", (name,)),
            ("SELECT COUNT(*) AS n FROM presence WHERE board=%s AND last_seen > %s", (name, now - core.STALE_SECS)),
            last=True,
        )
        row = row_cur.fetchone()
        if row is None:
            raise _not_found(name)
        lane_list = json.loads(row["lanes"])
        counts, lane_counts, last = {}, dict.fromkeys(lane_list, 0), None
        for r in task_cur:
            counts[r["status"]] = counts.get(r["status"], 0) + r["n"]
            lane_counts[r["lane"]] = lane_counts.get(r["lane"], 0) + r["n"]
            if r["last"] is not None and (last is None or r["last"] > last):
                last = r["last"]
        return {
            "name": row["name"],
            "description": row["description"],
            "lanes": lane_list,
            "wip_limits": json.loads(row["wip_limits"] or "{}"),
            "created_at": row["created_at"],
            "owner": None
            if row["owner_user_id"] is None
            else {"id": row["owner_user_id"], "email": row["owner_email"]},
            "archived": row["archived_at"] is not None,
            "archived_at": row["archived_at"],
            "counts": counts,
            "members_count": members_cur.fetchone()["n"],
            "my_role": authz.board_role(name),
            "agents_live": live_cur.fetchone()["n"],
            "last_activity": last,
            "lane_counts": lane_counts,
        }


def create_board(name, description=""):
    """Create an empty board with the default lanes. The creator becomes its owner and an admin member."""
    _check_name(name, "arg")
    description = _description(description)
    p = authz.effective()
    if p.kind != "system" and not authz.can_create_boards(p):
        raise authz.PermissionDenied("you cannot create boards")
    with _session(write=True) as c:
        created = c.execute(*ensure_stmt(name, description, returning=True)).fetchone()
    if created is None:
        authz.require(name, "read")  # a board the caller cannot see answers 'not found', not 'exists'
        raise ValueError(f"board {name!r} already exists")
    authz.invalidate()  # the creator's membership is new
    return board_details(name)


def _lane_list(value, key):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise ValueError(f"{key} must be a list of lane names")
    for lane in value:
        if not LANE_RE.match(lane):
            raise ValueError(f"invalid lane name {lane!r}")
    return value


def _wip_map(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("wip_limits must be an object {lane: limit|null}")
    for lane, limit in value.items():
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise ValueError(f"wip limit must be a non-negative integer or null, got {limit!r} for lane {lane!r}")
    return value


def update_board(name, description=None, wip_limits=None, add_lanes=None, remove_lanes=None):
    """Edit a board in one transaction (admin). `description` replaces the text; `wip_limits` is
    {lane: int|None} (None clears); lanes are added after the existing ones. A lane can only be removed when no
    task, open or closed, uses it and it is not the last one. Nothing is written when any part is refused."""
    require_existing(name, "admin")
    new_description = None if description is None else _description(description)
    adds, removes = _lane_list(add_lanes, "add_lanes"), _lane_list(remove_lanes, "remove_lanes")
    limits = _wip_map(wip_limits)
    if set(adds) & set(removes):
        raise ValueError(f"lane {sorted(set(adds) & set(removes))[0]!r} is both added and removed")
    with _session(write=True) as c:
        row = c.execute(
            "SELECT lanes, wip_limits, description FROM boards WHERE name=%s FOR UPDATE", (name,)
        ).fetchone()
        if row is None:
            raise _not_found(name)
        lane_list, wip = json.loads(row["lanes"]), json.loads(row["wip_limits"] or "{}")
        for lane in removes:
            if lane not in lane_list:
                raise ValueError(f"{lane!r} is not a lane of board {name!r}")
        if removes and len(set(lane_list) - set(removes)) + len(set(adds) - set(lane_list)) == 0:
            raise ValueError(f"cannot remove the last lane of board {name!r}")
        if removes:
            used = {
                r["lane"]: r["n"]
                for r in c.execute(
                    "SELECT lane, COUNT(*) AS n FROM tasks WHERE board=%s AND lane = ANY(%s::text[]) GROUP BY lane",
                    (name, removes),
                ).fetchall()
            }
            for lane in removes:
                if used.get(lane):
                    raise ValueError(
                        f"lane {lane!r} still has {used[lane]} task(s) (open or closed): move or delete them first"
                    )
        lane_list = [x for x in lane_list if x not in removes] + [x for x in dict.fromkeys(adds) if x not in lane_list]
        wip = {lane: n for lane, n in wip.items() if lane in lane_list}
        for lane, limit in limits.items():
            if lane not in lane_list:
                raise ValueError(f"{lane!r} is not a lane of board {name!r}")
            if limit is None:
                wip.pop(lane, None)
            else:
                wip[lane] = limit
        c.execute(
            "UPDATE boards SET description=%s, lanes=%s, wip_limits=%s WHERE name=%s",
            (
                row["description"] if new_description is None else new_description,
                json.dumps(lane_list),
                json.dumps(wip),
                name,
            ),
            last=True,
        )
    return board_details(name)


def archive_board(name, archived=True):
    """Hide a board from the default lists and refuse new tasks on it (or undo that). Admin only; never `default`."""
    if not isinstance(archived, bool):
        raise ValueError("archived must be true or false")
    require_existing(name, "admin")
    if archived and name == "default":
        raise ValueError("the default board cannot be archived")
    with _session(write=True) as c:
        c.execute(
            "UPDATE boards SET archived_at = CASE WHEN %s THEN COALESCE(archived_at, %s) ELSE NULL END WHERE name=%s",
            (archived, _k._now(), name),
            last=True,
        )
    return board_details(name)


def _dependants(c, name):
    """{table: row count} for every table other than the board's own rows that holds rows keyed by `board`
    (found in the catalog, so a table added later is covered too)."""
    tables = [
        r["table_name"]
        for r in c.execute(
            "SELECT table_name FROM information_schema.columns WHERE table_schema=current_schema() "
            "AND column_name='board' AND table_name <> ALL(%s::text[]) ORDER BY table_name",
            (list(_OWNED_TABLES),),
        ).fetchall()
    ]
    out = {}
    for t in tables:
        n = c.execute('SELECT COUNT(*) AS n FROM "' + t.replace('"', '""') + '" WHERE board=%s', (name,)).fetchone()[
            "n"
        ]
        if n:
            out[t] = n
    return out


def delete_board(name):
    """Delete a board that holds nothing: no task, archived task, agent presence or any other row keyed by it
    Its memberships go with it. Admin only; never `default`."""
    require_existing(name, "admin")
    if name == "default":
        raise ValueError("the default board cannot be deleted")
    with _session(write=True) as c:
        if c.execute("SELECT 1 FROM boards WHERE name=%s FOR UPDATE", (name,)).fetchone() is None:
            raise _not_found(name)
        left = _dependants(c, name)
        if left:
            what = ", ".join(f"{n} {_TABLE_LABEL.get(t, 'row(s) in ' + t)}" for t, n in left.items())
            raise ValueError(f"board {name!r} is not empty ({what}): archive it instead, or remove those first")
        c.batch(
            ("DELETE FROM board_members WHERE board=%s", (name,)),
            ("DELETE FROM boards WHERE name=%s", (name,)),  # board_repos and releases go with it (cascade)
            (FORGET_UNLINKED_REPOS, ()),
            last=True,
        )
    _RESOLVE_CACHE.clear()
    authz.invalidate()
    return {"ok": True}

"""Authorization: who is calling, and what they may see and do.

Principal and policy
--------------------
A `Principal` travels in a `contextvars.ContextVar` (`with authz.use(p):` / `authz.current()`).
`KANBAN_AUTH` (or `[auth] mode`) decides what an UNSET principal means:

- `off` (default; local use, the CLI, tests): unset behaves as SYSTEM, so every existing caller
  keeps working unchanged. An explicitly set principal is always enforced.
- `required` (hosted): unset is DENIED (`AuthRequired`). Background loops, webhooks and operator
  commands must run `with authz.use(authz.system()):`. Any value other than off/required fails closed.

A signed-in user and an API token of that user can do the same things on every board: read, write,
administer, create boards, reassign, move lanes, and act on the owner lane. There is no viewer /
editor / admin split and no worker / orchestrator token split. Login is the gate. A disabled user
is not signed in. A token still cannot mint, list or revoke tokens (that stays in the web UI, so a
leaked token cannot mint siblings). SYSTEM is unchanged.

The super admin (`[auth] super_admins`) sees how much the server is used and by whom (core/usage.py), and has no
access to boards beyond their own memberships. It is a property of a web session, never of a token. Nobody but SYSTEM
sees every board: `is_owner` used to (until 2026-12-28) and is an ordinary user now, whose tasks the other members of a
board can see.

Membership is flat too: being a member of a board IS administering it. The members API therefore
knows one role, "admin", and refuses anything else (2026-10-22: the role column survived the 2026-10-07
"login is enough" cutover and the API still stored and displayed viewer/editor/admin, so a "viewer"
member was a full admin while the API said otherwise).

A principal that cannot see a board gets "not found" (`PermissionDenied.hidden`), never "forbidden",
so object existence is not revealed. Only a disabled or missing user hits that path.

Caching: access is cached per process for CACHE_TTL_SECS (5 s). Disabling a user takes effect within
the TTL (sessions and tokens are also re-checked by their own lookups).
"""

import contextvars
import hashlib
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from agent_kanban import config
from agent_kanban.auth import sessions
from agent_kanban.core.transitions import OWNER, role_of
from agent_kanban.storage import db as _db

MODE_ENV = "KANBAN_AUTH"
SESSION_COOKIE = sessions.COOKIE_SECURE  # name on https deployments; sessions.cookie_name(secure) picks per mode
ACTIONS = ("read", "write", "admin")
OWNER_LANE = "owner"
CACHE_TTL_SECS = 5

_RANK = {"admin": 3}  # the only membership role; the action ranks below are its floor
_NEEDS = {"read": 1, "write": 2, "admin": 3}


class PermissionDenied(ValueError):
    """The principal may not do this. A ValueError so existing error handling (CLI `error:` line, MCP
    isError result, web 400) keeps working. `hidden=True` means the principal cannot even see the
    object: the message is then the plain not-found text, and the web layer answers exactly as for
    an object that does not exist. `hidden=False` is a 403 (the principal can see it)."""

    def __init__(self, message, *, hidden=False):
        super().__init__(message)
        self.hidden = hidden


class AuthRequired(PermissionDenied):
    """KANBAN_AUTH=required and no principal is set (web: 401)."""


@dataclass(frozen=True, slots=True)
class Principal:
    """kind: 'user' (web session), 'token' (API token: capped, see module doc) or 'system'
    (background loops, webhooks, operator CLI). `is_owner` for a token is the issuing user's flag."""

    user_id: int | None
    kind: str  # 'user' | 'token' | 'system'
    is_owner: bool
    token_role: str | None  # 'worker' | 'orchestrator' | None (user/system)
    name: str
    super_admin: bool = False  # a web session of an address in `[auth] super_admins`
    ai_access: bool = False  # a web session of a user a super admin gave the AI writing help


_SYSTEM = Principal(user_id=None, kind="system", is_owner=True, token_role=None, name="SYSTEM")
_current = contextvars.ContextVar("agent_kanban_principal", default=None)


def system():
    """The SYSTEM principal: sees and may do everything. Background loops and webhooks run as it."""
    return _SYSTEM


def current():
    """The principal set by the innermost `use()`, or None."""
    return _current.get()


@contextmanager
def use(principal):
    """Run the block as `principal` (None clears it)."""
    tok = _current.set(principal)
    try:
        yield principal
    finally:
        _current.reset(tok)


def set_current(principal):
    """Set the principal without a `with` block; returns a token for `reset_current` (None to keep it).
    For request handlers that authenticate part-way through and for process-wide operator entry points."""
    return _current.set(principal)


def reset_current(token):
    _current.reset(token)


def as_system(fn):
    """Wrap a background-loop target so it runs as SYSTEM: `Thread(target=authz.as_system(loop))`."""

    def run(*args, **kwargs):
        with use(_SYSTEM):
            return fn(*args, **kwargs)

    run.__name__ = getattr(fn, "__name__", "run")
    return run


def mode():
    """'off' or 'required' (re-read on every call: env > config.toml [auth] mode > off)."""
    v = str(config.setting("auth", "mode", "off", env=MODE_ENV, cast=str) or "off").strip().lower()
    return "off" if v in ("off", "0", "false", "no") else "required"


def effective():
    """The principal this call runs as: the one set by `use()`, else SYSTEM when KANBAN_AUTH=off,
    else AuthRequired (fail closed)."""
    p = _current.get()
    if p is not None:
        return p
    if mode() == "off":
        return _SYSTEM
    raise AuthRequired("authentication required")


def require_system(what="this operation"):
    """Raise unless the caller is SYSTEM (internal maintenance entry points)."""
    if effective().kind != "system":
        raise PermissionDenied(f"{what} is restricted to the system", hidden=False)


def may_use_ai():
    """Whether this caller may spend the server's language model: a signed-in user a super admin switched it on for.
    Without sign-in (KANBAN_AUTH=off) there are no users to choose between, so everybody may."""
    p = current()
    if p is None:
        return mode() == "off"
    return p.kind == "system" or p.ai_access


def require_super_admin():
    """Raise unless the caller is a signed-in super admin; for everybody else the thing does not exist."""
    if not effective().super_admin:
        raise PermissionDenied("not found", hidden=True)


# --- configuration ---------------------------------------------------------------------------


def _email_set(key, env):
    v = os.environ.get(env)
    if v:
        items = v.split(",")
    else:
        raw = config.load().get("auth", {}).get(key) or []
        items = [raw] if isinstance(raw, str) else list(raw)
    return frozenset(str(x).strip().lower() for x in items if str(x).strip())


def owners():
    """Emails that become `is_owner` at login (`[auth] owners` / KANBAN_AUTH_OWNERS)."""
    return _email_set("owners", "KANBAN_AUTH_OWNERS")


def board_creators():
    """Emails allowed to create boards besides owners (`[auth] board_creators` / KANBAN_AUTH_BOARD_CREATORS)."""
    return _email_set("board_creators", "KANBAN_AUTH_BOARD_CREATORS")


def bootstrap_admins():
    """Emails that are admin of every board, existing and future (`[auth] bootstrap_admins` / KANBAN_AUTH_BOOTSTRAP_ADMINS).
    A super admin never is: that role comes without the customers' data."""
    return _email_set("bootstrap_admins", "KANBAN_AUTH_BOOTSTRAP_ADMINS") - super_admins()


def super_admins():
    """Emails that may open the Admin page (`[auth] super_admins` / KANBAN_AUTH_SUPER_ADMINS). Read on every request, not
    stored: taking an address off the list takes the role away."""
    return _email_set("super_admins", "KANBAN_AUTH_SUPER_ADMINS")


def is_super_admin(email):
    """`email` is the address the session's own login proved (sessions.verified_email), or ''. The one of the users row
    is not enough: it stays there when the provider stops vouching for it."""
    return bool(email) and email.strip().lower() in super_admins()


# --- board access ----------------------------------------------------------------------------


class _Access:
    """What one principal may do per board: `all_role` applies to every board (also future ones),
    `roles` adds per-board roles; the higher wins."""

    __slots__ = ("all_role", "roles", "can_create")

    def __init__(self, all_role=None, roles=None, can_create=False):
        self.all_role = all_role
        self.roles = roles or {}
        self.can_create = can_create

    def role(self, board):
        r, a = self.roles.get(board), self.all_role
        return a if a and (r is None or _RANK[a] > _RANK[r]) else r

    def boards(self, minimum=1):
        """Board names with at least `minimum` rank, or None for 'every board'."""
        if self.all_role and _RANK[self.all_role] >= minimum:
            return None
        return {b for b, r in self.roles.items() if _RANK[r] >= minimum}


_FULL = _Access(all_role="admin", can_create=True)
_cache = {}  # (user_id, kind) -> (valid until, _Access)
_cache_lock = threading.Lock()


def invalidate(user_id=None):
    """Forget cached board access (one user, or everyone). Called after membership changes."""
    with _cache_lock:
        if user_id is None:
            _cache.clear()
            _known_boards.clear()
        else:
            for key in [k for k in _cache if k[0] == user_id]:
                del _cache[key]


def _load_identity(user_id):
    """(roles {board: role}, alive) in ONE round trip. Per-user data scope
    (2026-10-21): a signed-in user sees only boards they are a member of (board_members;
    everyone is an admin there — no role split), and within a board only the tasks they
    created or hold (task_scope). A missing or disabled user sees nothing."""
    with _db.session("auto") as c:
        row_cur, mem_cur = c.batch(
            ("SELECT disabled FROM users WHERE id=%s", (user_id,)),
            ("SELECT board FROM board_members WHERE user_id=%s", (user_id,)),
            last=True,
        )
        row = row_cur.fetchone()
        if row is None or row["disabled"]:
            return {}, False
        return {r["board"]: "admin" for r in mem_cur}, True


def _access(p):
    if p.kind == "system":
        return _FULL
    if p.user_id is None:
        return _Access()  # a hand-built principal without an identity sees nothing
    key = (p.user_id, p.kind)
    now = _db._now()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and now < hit[0]:
            return hit[1]
    roles, alive = _load_identity(p.user_id)
    acc = _Access(None, roles, alive)
    with _cache_lock:
        _cache[key] = (now + CACHE_TTL_SECS, acc)
    return acc


def board_role(board, principal=None):
    """'viewer' | 'editor' | 'admin' for `board`, or None when the principal cannot see it."""
    return _access(principal or effective()).role(board)


def visible_boards(principal=None):
    """Set of board names the principal may read, or None meaning every board. Cached per user."""
    return _access(principal or effective()).boards(1)


def writable_boards(principal=None):
    """Boards the principal may write to (editor or admin): a set, or None for every board."""
    return _access(principal or effective()).boards(2)


def can(principal, board, action):
    """True when `principal` may do `action` ('read' | 'write' | 'admin') on `board`."""
    if action not in _NEEDS:
        raise ValueError(f"unknown action {action!r}")
    r = _access(principal).role(board)
    return r is not None and _RANK[r] >= _NEEDS[action]


def require(board, action, principal=None):
    """Raise PermissionDenied unless the principal may do `action` on `board`. A board the principal
    cannot see raises a hidden 'not found'; a visible board with too little role raises a 403."""
    p = principal or effective()
    r = _access(p).role(board)
    if r is None:
        raise PermissionDenied(f"board {board!r} not found", hidden=True)
    if _RANK[r] < _NEEDS[action]:
        raise PermissionDenied(f"you cannot {_ACTION_TEXT[action]} on board {board!r}")
    return r


_ACTION_TEXT = {"read": "read", "write": "change tasks", "admin": "administer the board"}


def can_create_boards(principal=None):
    """Any signed-in user or their token. SYSTEM always can."""
    p = principal or effective()
    return p.kind == "system" or _access(p).can_create


def full_on(board, principal=None):
    """May act on owner-lane tasks: SYSTEM, or a member of the board (every member may)."""
    p = principal or effective()
    return p.kind == "system" or _access(p).role(board) == "admin"


def read_filter(column="board", principal=None):
    """('' , []) for an unrestricted reader, else (' AND <column> = ANY(%s::text[])', [boards])."""
    vis = visible_boards(principal)
    if vis is None:
        return "", []
    return f" AND {column} = ANY(%s::text[])", [sorted(vis)]


def _own_sql(alias="tasks"):
    return (
        f" AND ({alias}.user_id IS NULL"
        f" OR {alias}.user_id = %s::bigint"
        f" OR (SELECT u.is_owner FROM users u WHERE u.id = {alias}.user_id)"
        f" OR {alias}.assignee_user_id = %s::bigint)"
    )


_PRESENCE_OWN_SQL = " AND (user_id IS NULL OR user_id = %s::bigint)"


def task_scope(principal=None, alias="tasks"):
    """Per-user data scope (2026-10-21): (' AND (<a>.user_id IS NULL OR <a>.user_id = me OR
    <a>.user_id is an owner OR <a>.assignee_user_id = me)', params) for a signed-in
    principal, ('', []) for SYSTEM. Appended after read_filter('board') in every task-reading
    query; a write gate uses is_mine instead. `alias` is the tasks-table qualifier in the query.
    Rows stamped by an is_owner user remain visible to board members (decisions are shared).

    The holder is the USER the server attributed the agent to (`assignee_user_id`), not the agent
    name: two users may run agents with the same name on a shared board, and the name alone would
    hand one of them the other's rows (2026-10-22)."""
    p = effective()
    if p.kind == "system" or _access(p).all_role is not None:
        return "", []  # SYSTEM sees every row
    return _own_sql(alias), [p.user_id or 0, p.user_id or 0]


def presence_scope(principal=None):
    """task_scope for the `presence` table: a user's own agent rows."""
    p = effective()
    if p.kind == "system" or _access(p).all_role is not None:
        return "", []
    return _PRESENCE_OWN_SQL, [p.user_id or 0]


def archive_scope(principal=None):
    """task_scope for `task_archive`: the row's payload carries the task snapshot, so the same
    rules read through payload::jsonb #>> '{task,user_id}' / '{task,assignee_user_id}'."""
    p = effective()
    if p.kind == "system" or _access(p).all_role is not None:
        return "", []
    return (
        " AND ((payload::jsonb #>> '{task,user_id}') IS NULL"
        " OR (payload::jsonb #>> '{task,user_id}')::bigint = %s"
        " OR (SELECT u.is_owner FROM users u"
        " WHERE u.id::text = payload::jsonb #>> '{task,user_id}')"
        " OR COALESCE((payload::jsonb #>> '{task,assignee_user_id}')::bigint, 0) = %s)",
        [p.user_id or 0, p.user_id or 0],
    )


def is_mine(row, principal=None):
    """True when `row` (a tasks/presence row dict) belongs to the principal: created by them, held
    by one of their agents, authored through an owner-stamped chain, or a NULL-stamped
    imported/system row (the SQL scope treats those the same). The write analogue of task_scope()."""
    p = principal or effective()
    if p.kind == "system" or _access(p).all_role is not None:
        return True
    if row.get("user_id") is None or row["user_id"] == p.user_id:
        return True
    if row.get("assignee_user_id") is not None and row["assignee_user_id"] == p.user_id:
        return True
    from agent_kanban.auth import identity

    owner = identity.get_user(row["user_id"])
    return bool(owner and owner["is_owner"])


def write_guard(alias="t", principal=None):
    """SQL for writes that carry no row-level check of their own: (' AND <condition on alias>', params),
    or ('', []) when the principal may write everything."""
    p = principal or effective()
    if p.kind == "system":
        return "", []
    acc = _access(p)
    writable = acc.boards(2)
    if writable is None:
        return "", []
    return (f" AND {alias}.board = ANY(%s::text[])", [sorted(writable)])


def check_task(task, kind, *, agent="", status=None):
    """Gate a write to an existing task row and return the principal. A disabled or missing user
    gets the same hidden 'not found' as a missing task. Per-user scope (2026-10-21): a row the
    principal neither created nor holds (and that is not owner-stamped) looks missing too."""
    p = effective()
    if p.kind == "system":
        return p
    if _access(p).role(task["board"]) is None:
        raise PermissionDenied(f"task {task['id']} not found", hidden=True)
    if not is_mine(task, p):
        raise PermissionDenied(f"task {task['id']} not found", hidden=True)
    return p


def role_for(agent):
    """The transitions role a call runs as. A signed-in user and their token are the same: both may
    reassign and move lanes. SYSTEM (and auth-off) keep the historical name-based rule."""
    p = _current.get()
    if p is None or p.kind == "system":
        return role_of(agent)
    return OWNER


def stamp():
    """user_id to record on rows written by this call (None for SYSTEM / unauthenticated)."""
    p = _current.get()
    return p.user_id if p is not None else None


def board_creation_stamp():
    """(creator user_id | None, bootstrap admin emails) for a board being created now."""
    return stamp(), sorted(bootstrap_admins())


_known_boards = {}  # board name -> valid until (positive answers only)


def _board_exists(board):
    now = _db._now()
    with _cache_lock:
        if _known_boards.get(board, 0) > now:
            return True
    with _db.session("auto") as c:
        found = c.execute("SELECT 1 FROM boards WHERE name=%s", (board,)).fetchone() is not None
    if found:
        with _cache_lock:
            _known_boards[board] = now + CACHE_TTL_SECS
    return found


def ensure_board_access(board, action="write"):
    """Before a write that auto-creates `board` when absent (add_task, add-lane, set-wip): returns True
    when the board will be created by this call. An existing board needs `action` rights on it;
    creating one needs the board-creator right. Non-creators get the same 'not found' whether the
    board is hidden or unknown."""
    p = effective()
    if p.kind == "system":
        return False
    acc = _access(p)
    if acc.role(board) is not None:
        require(board, action, p)
        if not _board_exists(board) and can_create_boards(p):
            return True
        return False
    if not can_create_boards(p):
        raise PermissionDenied(f"board {board!r} not found", hidden=True)
    with _db.session("auto") as c:
        exists = c.execute("SELECT 1 FROM boards WHERE name=%s", (board,)).fetchone()
    if exists:
        raise PermissionDenied(f"board {board!r} not found", hidden=True)
    return True


# --- request authentication ------------------------------------------------------------------


# Credentials that just failed to authenticate, by SHA-256: a flood of bad tokens or cookies must not cost a
# database round trip each. Only failures are kept, and briefly; a new token or session is a never-seen value.
NEGATIVE_TTL_SECS = 5.0
NEGATIVE_MAX = 10_000
_negative = {}  # sha256 hex -> monotonic deadline
_negative_lock = threading.Lock()


def _known_bad(key):
    now = time.monotonic()
    with _negative_lock:
        until = _negative.get(key)
        if until is None:
            return False
        if until > now:
            return True
        del _negative[key]
        return False


def _remember_bad(key):
    now = time.monotonic()
    with _negative_lock:
        if len(_negative) >= NEGATIVE_MAX:
            for k in [k for k, until in _negative.items() if until <= now]:
                del _negative[k]
            if len(_negative) >= NEGATIVE_MAX:  # all live: a flood of distinct values, start over
                _negative.clear()
        _negative[key] = now + NEGATIVE_TTL_SECS


def authenticate(authorization=None, cookie=None):
    """The Principal for one request's credentials, or None. `Authorization: Bearer akt_...` wins over
    the session cookie (`sessions.cookie_name`: `__Host-ak_session`, or `ak_session` on a loopback http
    PUBLIC_URL); a presented-but-invalid token does not fall back to the cookie. A credential that failed is
    answered None from memory for NEGATIVE_TTL_SECS."""
    from agent_kanban.auth import tokens

    if authorization:
        scheme, _, value = authorization.strip().partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            return None
        key = hashlib.sha256(b"t:" + value.strip().encode("utf-8", "replace")).hexdigest()
        if _known_bad(key):
            return None
        p = tokens.lookup(value.strip())
        if p is None:
            _remember_bad(key)
        return p
    raw = sessions.request_session(cookie)
    if not raw:
        return None
    key = hashlib.sha256(b"s:" + raw.encode("utf-8", "replace")).hexdigest()
    if _known_bad(key):
        return None
    user = sessions.lookup(raw)
    if user:
        name = user["name"] or user["email"] or ""
        return Principal(
            user["id"],
            "user",
            bool(user["is_owner"]),
            None,
            name,
            is_super_admin(user["verified_email"]),
            user["ai_access"],
        )
    _remember_bad(key)
    return None


# --- membership ------------------------------------------------------------------------------


# The boards of the installation itself (`default`, made by the operator's CLI) nobody is a member of yet. One that a
# user created and everybody left is theirs, not the owner's.
_ADOPT_BOARDS = """
INSERT INTO board_members(board, user_id, role) SELECT b.name, %s, 'admin' FROM boards b
WHERE b.owner_user_id IS NULL AND NOT EXISTS (SELECT 1 FROM board_members m WHERE m.board = b.name)
ON CONFLICT DO NOTHING"""


def apply_bootstrap(user):
    """Call after every login with the users row (dict from identity.upsert_user). Grants `is_owner`
    when the email is in `[auth] owners` (never revokes) with the boards that belong to nobody (see
    _ADOPT_BOARDS), and admin on EVERY existing board when it is in `[auth] bootstrap_admins`. Boards created later are covered at creation (boards.ensure_stmt).
    Returns the refreshed user dict. The email must be one the IdP verified at this login."""
    email = (user.get("email") or "").lower()
    uid = user["id"]
    make_owner = bool(email) and email in owners()
    make_admin = bool(email) and email in bootstrap_admins()
    if make_owner or make_admin:
        with _db.session("write") as c:
            if make_owner:
                c.execute("UPDATE users SET is_owner=TRUE WHERE id=%s", (uid,))
                c.execute(_ADOPT_BOARDS, (uid,))
            if make_admin:
                c.execute(
                    "INSERT INTO board_members(board, user_id, role) SELECT name, %s, 'admin' FROM boards "
                    "ON CONFLICT (board, user_id) DO UPDATE SET role='admin'",
                    (uid,),
                )
        invalidate(uid)
    from agent_kanban.auth import identity

    return identity.get_user(uid) or user


def list_members(board):
    """[{user_id, email, name, role}] of `board`; admin only. Membership is flat: `role` is always
    "admin" - the stored column may still hold a legacy viewer/editor, which is not enforced either."""
    require(board, "admin")
    with _db.session("auto") as c:
        if not c.execute("SELECT 1 FROM boards WHERE name=%s", (board,)).fetchone():
            raise PermissionDenied(f"board {board!r} not found", hidden=True)
        rows = c.execute(
            "SELECT m.user_id, u.email, u.name FROM board_members m JOIN users u ON u.id = m.user_id "
            "WHERE m.board=%s ORDER BY m.user_id",
            (board,),
        ).fetchall()
    return [{**dict(r), "role": "admin"} for r in rows]


def set_member(board, user_id, role="admin"):
    """Add a member (admin only). Membership is flat: the only role is "admin", so a caller that
    asks for a lesser one is told the roles are gone instead of silently getting full rights."""
    require(board, "admin")
    if role != "admin":
        raise ValueError("board roles were removed: every board member is an admin")
    user_id = int(user_id)
    with _db.session("write") as c:
        if not c.execute("SELECT 1 FROM boards WHERE name=%s", (board,)).fetchone():
            raise PermissionDenied(f"board {board!r} not found", hidden=True)
        if not c.execute("SELECT 1 FROM users WHERE id=%s", (user_id,)).fetchone():
            raise ValueError(f"user {user_id} not found")
        c.execute(
            "INSERT INTO board_members(board, user_id, role) VALUES(%s,%s,'admin') "
            "ON CONFLICT (board, user_id) DO UPDATE SET role='admin'",
            (board, user_id),
        )
    invalidate(user_id)
    return {"board": board, "user_id": user_id, "role": "admin"}


def remove_member(board, user_id):
    """Remove a member (admin only). The last member of a board cannot be removed. True if a row
    was removed."""
    require(board, "admin")
    user_id = int(user_id)
    with _db.session("write") as c:
        if not c.execute("SELECT 1 FROM boards WHERE name=%s", (board,)).fetchone():
            raise PermissionDenied(f"board {board!r} not found", hidden=True)
        members = {
            r["user_id"]
            for r in c.execute("SELECT user_id FROM board_members WHERE board=%s FOR UPDATE", (board,)).fetchall()
        }
        if members == {user_id}:
            raise ValueError(f"cannot remove the last member of board {board!r}")
        removed = c.execute("DELETE FROM board_members WHERE board=%s AND user_id=%s", (board, user_id)).rowcount == 1
    invalidate(user_id)
    return removed


def me():
    """The caller's identity: {kind, user, is_owner, super_admin, token_role, boards: {name: role}}. For SYSTEM
    `boards` lists every board; for a user it lists the boards they belong to. The role is
    always "admin": membership is flat."""
    p = effective()
    acc = _access(p)
    user = None
    if p.user_id is not None:
        from agent_kanban.auth import identity

        user = identity.get_user(p.user_id)
    with _db.session("auto") as c:
        names = [r["name"] for r in c.execute('SELECT name FROM boards ORDER BY name COLLATE "C"').fetchall()]
    boards = {n: r for n in names if (r := acc.role(n))}
    return {
        "kind": p.kind,
        "user": user,
        "is_owner": p.is_owner and p.kind != "token",
        "super_admin": p.super_admin,
        "token_role": p.token_role,
        "can_create_boards": can_create_boards(p),
        "boards": boards,
    }


def reset():
    """Test hook: forget cached access and remembered bad credentials."""
    invalidate()
    with _negative_lock:
        _negative.clear()


__all__ = [
    "AuthRequired",
    "PermissionDenied",
    "Principal",
    "apply_bootstrap",
    "authenticate",
    "board_role",
    "can",
    "current",
    "effective",
    "invalidate",
    "list_members",
    "me",
    "mode",
    "remove_member",
    "require",
    "set_member",
    "system",
    "use",
    "visible_boards",
]

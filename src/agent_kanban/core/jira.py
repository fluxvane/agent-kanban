"""Jira sync, core side: a board connected to one Jira project and its status mapping, importing a
Jira issue as an anchor task, and re-queueing a stuck push (the push job itself is
integrations/jira_sync.py).

`board_jira` holds one row per connected board: the Jira site (`cloud_id`, from the connecting admin's own
account), the project key, `status_map` (`{kanban status: {id, name}}`, `done` required, `cancelled` and
`review` optional) and `comment_on_done`. It is the single source the web UI, the skill (through the CLI)
and the push job (integrations/jira_sync.py) read.

Jira is only ever called with the ACTING user's token (`integrations/jira_accounts.access_token`), never
anyone else's. The Atlassian client (`integrations/jira.py`) and the token store are imported lazily through
the `_client()` / `_token()` seams, so core stays importable without them and tests swap in a fake.

An anchor is the one task linked 1-1 to an issue (a `jira_sync` row); its children (`parent_id`) never reach
Jira. Imported Jira text is untrusted input: it goes through `redact()` and is stored as plain text only.

Errors the caller sees are `JiraProblem` (a ValueError: CLI `error:` line, RPC/web 400) with a short fixed
code and fixed text; nothing Jira answered and no token ever reaches an error message.
"""

import json
import re

from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core import boards
from agent_kanban.core import links as _links
from agent_kanban.core._base import _event_stmt
from agent_kanban.core.jira_outbox import MAPPABLE
from agent_kanban.core.reaper import _session
from agent_kanban.core.redact import redact

REQUIRED = "done"
PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,9}$")
ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,9}-[0-9]{1,9}$")
STATUS_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_CODE_RE = re.compile(r"^[a-z0-9_]{1,32}$")


class JiraProblem(ValueError):
    """A Jira step the caller asked for cannot be done. `code` is a short fixed token (`jira_off`,
    `no_user`, `not_connected`, `site_mismatch`, or the client's code such as `http_404`); the text is fixed."""

    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code


# --- seams (lazy: core must import without the server-only client) -----------------------------


def _client():
    """The Atlassian client module. Tests patch this."""
    from agent_kanban.integrations import jira

    return jira


def _token(user_id):
    """(access token, cloud_id) of `user_id`'s own Jira account, or None. Tests patch this."""
    from agent_kanban.integrations import jira_accounts

    return jira_accounts.access_token(user_id)


def enabled():
    """Jira features are on only when encryption keys are valid (and `cryptography` imports) and the
    Atlassian app is configured. Fails closed: anything missing means off."""
    from agent_kanban.auth import secretbox

    try:
        return bool(secretbox.enabled() and _client().configured())
    except ImportError:
        return False


def _require_enabled():
    if not enabled():
        raise JiraProblem("jira_off", "Jira is not configured on this server")


def _fixed_code(e):
    code = str(getattr(e, "code", "") or "")
    return code if _CODE_RE.fullmatch(code) else "error"


def _call(name, *args, **kwargs):
    """Call `integrations.jira.<name>`; its JiraError becomes a JiraProblem carrying only the fixed code.
    The JiraProblem is raised outside the `except` block, so it chains nothing: the client's frames (token,
    request body) never ride along on a traceback."""
    client = _client()
    try:
        return getattr(client, name)(*args, **kwargs)
    except client.JiraError as e:
        code = _fixed_code(e)
    raise JiraProblem(code, f"the Jira request failed ({code})")


def _acting_token():
    """(user_id, access token, cloud_id) of the caller's own Jira account, or JiraProblem. A transient refresh
    failure is a JiraProblem (400 with a fixed code) too, never an unhandled error: a 500 is reported to Sentry
    with its traceback."""
    authz.effective()  # AuthRequired when nobody is signed in (KANBAN_AUTH=required), like every core entry
    uid = authz.stamp()
    if uid is None:
        raise JiraProblem(
            "no_user", "Jira calls need a signed-in user (or their API token) with a connected Jira account"
        )
    client = _client()
    try:
        got = _token(uid)
    except client.JiraError as e:
        code = _fixed_code(e)
    else:
        code = None
    if code is not None:
        raise JiraProblem(code, f"refreshing your Jira connection failed ({code}); try again later")
    if not got:
        raise JiraProblem("not_connected", "connect your Jira account first (web UI: user menu, Connect Jira)")
    token, cloud_id = got
    return uid, token, cloud_id


# --- validation --------------------------------------------------------------------------------


def _check_board(board, action):
    """Validate the name, then the caller's right on it. A board that does not exist answers exactly like a
    hidden one."""
    if not isinstance(board, str) or not board or board == "*":
        raise ValueError("a board name is required")
    boards._check_name(board, "arg")
    authz.require(board, action)


def _not_found(board):
    return authz.PermissionDenied(f"board {board!r} not found", hidden=True)


def check_project_key(key):
    if not isinstance(key, str) or not PROJECT_KEY_RE.fullmatch(key):
        raise ValueError("project_key must be a Jira project key like PROJ")
    return key


def check_issue_key(key):
    if not isinstance(key, str) or not ISSUE_KEY_RE.fullmatch(key.strip().upper()):
        raise ValueError("key must be a Jira issue key like PROJ-123")
    return key.strip().upper()


def _status_ids(status_map):
    """{status: jira status id} from the caller's map. Values may be an id or an {id, name} object."""
    if not isinstance(status_map, dict):
        raise ValueError("status_map must be an object {kanban status: Jira status id}")
    unknown = [str(s)[:32] for s in status_map if s not in MAPPABLE]
    if unknown:
        raise ValueError(f"status_map keys must be among {', '.join(MAPPABLE)} (got {unknown[0]!r})")
    out = {}
    for status in MAPPABLE:
        v = status_map.get(status)
        if isinstance(v, dict):
            v = v.get("id")
        if v is None or v == "":
            continue
        if isinstance(v, bool) or not isinstance(v, (str, int)) or not STATUS_ID_RE.fullmatch(str(v).strip()):
            raise ValueError(f"status_map[{status!r}] must be a Jira status id")
        out[status] = str(v).strip()
    if REQUIRED not in out:
        raise ValueError(f"status_map must map {REQUIRED!r} (required)")
    return out


# --- reads -------------------------------------------------------------------------------------

_BOARD_SQL = (
    "SELECT b.name, j.cloud_id, j.project_key, j.status_map, j.comment_on_done, j.connected_by, j.updated_at "
    "FROM boards b LEFT JOIN board_jira j ON j.board=b.name WHERE b.name=%s"
)


def _board_row(board):
    """The boards ⟕ board_jira row, or the hidden not-found when the board does not exist."""
    with _session(write=False) as c:
        row = c.execute(_BOARD_SQL, (board,), last=True).fetchone()
    if row is None:
        raise _not_found(board)
    return row


def _shape(board, row):
    connected = row is not None and row["project_key"] is not None
    try:
        status_map = json.loads(row["status_map"] or "{}") if connected else {}
    except (TypeError, ValueError):
        status_map = {}
    return {
        "board": board,
        "enabled": enabled(),
        "connected": connected,
        "cloud_id": row["cloud_id"] if connected else None,
        "project_key": row["project_key"] if connected else None,
        "status_map": status_map if isinstance(status_map, dict) else {},
        "comment_on_done": bool(row["comment_on_done"]) if connected else True,
        "connected_by": row["connected_by"] if connected else None,
        "updated_at": row["updated_at"] if connected else None,
    }


def jira_board(board):
    """The board's Jira connection: {board, enabled, connected, cloud_id, project_key, status_map,
    comment_on_done, connected_by, updated_at}. Anyone who can read the board."""
    _check_board(board, "read")
    return _shape(board, _board_row(board))


def jira_projects():
    """Jira projects visible to the caller's own Jira account: [{id, key, name}]."""
    _require_enabled()
    _, token, cloud_id = _acting_token()
    return _call("projects", token, cloud_id)


def jira_statuses(board, project_key=None):
    """Statuses of `project_key` (default: the project the board is connected to), read with the caller's own
    token: {board, project_key, statuses: [{id, name, category}]}."""
    _check_board(board, "read")
    _require_enabled()
    row = _board_row(board)
    if project_key is None:
        project_key = row["project_key"]
        if project_key is None:
            raise ValueError(f"board {board!r} is not connected to a Jira project: pass project_key")
    check_project_key(project_key)
    _, token, cloud_id = _acting_token()
    return {"board": board, "project_key": project_key, "statuses": _call("statuses", token, cloud_id, project_key)}


# --- writes (board admins) ---------------------------------------------------------------------


def jira_board_set(board, project_key, status_map, comment_on_done=True):
    """Connect `board` to `project_key` and set its status mapping (board admins). The project must be visible
    to the admin's own Jira account and every mapped id must be one of its statuses; the Jira site
    (`cloud_id`) is the admin's. Returns jira_board(board)."""
    _check_board(board, "admin")
    check_project_key(project_key)
    ids = _status_ids(status_map)
    if not isinstance(comment_on_done, bool):
        raise ValueError("comment_on_done must be true or false")
    _require_enabled()
    _board_row(board)  # exists (hidden otherwise), before any Jira call
    uid, token, cloud_id = _acting_token()
    if not any(isinstance(p, dict) and p.get("key") == project_key for p in _call("projects", token, cloud_id)):
        raise JiraProblem("project_not_visible", f"project {project_key} is not visible to your Jira account")
    known = {str(s.get("id")): s for s in _call("statuses", token, cloud_id, project_key) if isinstance(s, dict)}
    mapped = {}
    for status, sid in ids.items():
        if sid not in known:
            raise JiraProblem("unknown_status", f"{sid!r} is not a status of project {project_key} (for {status!r})")
        mapped[status] = {"id": sid, "name": str(known[sid].get("name") or "")[:200]}
    now = _k._now()
    with _session(write=True) as c:
        c.execute(
            "INSERT INTO board_jira(board, cloud_id, project_key, status_map, comment_on_done, connected_by, updated_at) "
            "VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (board) DO UPDATE SET cloud_id=EXCLUDED.cloud_id, "
            "project_key=EXCLUDED.project_key, status_map=EXCLUDED.status_map, "
            "comment_on_done=EXCLUDED.comment_on_done, connected_by=EXCLUDED.connected_by, updated_at=EXCLUDED.updated_at",
            (board, cloud_id, project_key, json.dumps(mapped), comment_on_done, uid, now),
            last=True,
        )
    return jira_board(board)


def jira_board_remove(board):
    """Disconnect `board` from Jira (board admins). Anchors stay linked but nothing is pushed any more.
    Returns {board, removed}."""
    _check_board(board, "admin")
    _board_row(board)
    with _session(write=True) as c:
        n = c.execute("DELETE FROM board_jira WHERE board=%s", (board,), last=True).rowcount
    return {"board": board, "removed": n == 1}


# --- import (editors) --------------------------------------------------------------------------

IMPORT_MODES = ("single", "parent")
MAX_SUMMARY_CHARS = 255
MAX_DESCRIPTION_CHARS = 20_000
_SITE_RE = re.compile(r"^https://[A-Za-z0-9.-]{1,253}$")

_LINKED_SQL = (
    "SELECT s.task_id, s.mode FROM jira_sync s JOIN tasks t ON t.id=s.task_id "
    "WHERE t.board=%s AND s.issue_key=%s ORDER BY s.task_id LIMIT 1"
)


def _issue_link(site_url, key, fallback=None):
    """`https://<site>/browse/<KEY>` from the importer's account site, else the client's own `url`, else None."""
    site = str(site_url or "").rstrip("/")
    if _SITE_RE.fullmatch(site):
        return f"{site}/browse/{key}"
    if isinstance(fallback, str) and fallback.startswith("https://") and fallback.endswith(f"/browse/{key}"):
        return fallback
    return None


def _import_text(key, issue, link):
    """(title, description) of the anchor, before redaction: `<KEY> <summary>`, and the issue's plain-text
    description followed by a source line."""
    summary = " ".join(str(issue.get("summary") or "").split())[:MAX_SUMMARY_CHARS]
    desc = str(issue.get("description") or "").strip()
    if len(desc) > MAX_DESCRIPTION_CHARS:
        desc = desc[:MAX_DESCRIPTION_CHARS] + "\n[truncated]"
    source = f"Source: Jira {key}" + (f" {link}" if link else "")
    return f"{key} {summary}".strip(), (f"{desc}\n\n{source}" if desc else source)


def _imported(tid, key, mode, board, created, link=None):
    return {"id": tid, "created": created, "issue_key": key, "mode": mode, "board": board, "url": link}


def jira_import(board, key, mode="single", lane="worker"):
    """Import Jira issue `key` into `board` as one anchor task (editors). `mode`: `single` (the task is the
    work) or `parent` (the orchestrator adds children with `parent_id`). The board must be connected to the
    issue's project, and the importer's own Jira account must be on the board's site. The issue is read with
    the importer's token; title `<KEY> <summary>` and description (plain text + source line) are redacted;
    the task links to `https://<site>/browse/<KEY>` and gets a `jira_sync` row (`idle`). Importing a key that
    is already linked on this board returns that task. Never writes to Jira.
    Returns {id, created, issue_key, mode, board, url}."""
    _check_board(board, "write")
    key = check_issue_key(key)
    if mode not in IMPORT_MODES:
        raise ValueError(f"mode must be one of {', '.join(IMPORT_MODES)}")
    if not isinstance(lane, str) or not boards.LANE_RE.match(lane):
        raise ValueError(f"invalid lane name {str(lane)[:40]!r}")
    _require_enabled()
    with _session(write=False) as c:
        row_cur, linked_cur = c.batch((_BOARD_SQL, (board,)), (_LINKED_SQL, (board, key)), last=True)
        row, linked = row_cur.fetchone(), linked_cur.fetchone()
    if row is None:
        raise _not_found(board)
    project = row["project_key"]
    if project is None:
        raise JiraProblem("not_mapped", f"board {board!r} is not connected to Jira: map it first")
    if key.rsplit("-", 1)[0] != project:
        raise JiraProblem("wrong_project", f"{key} is not in project {project}, the board's Jira project")
    if linked is not None:
        return _imported(linked["task_id"], key, linked["mode"], board, False)
    uid, token, cloud_id = _acting_token()
    if cloud_id != row["cloud_id"]:
        raise JiraProblem(
            "site_mismatch", "your Jira account is on another site than the one this board is connected to"
        )
    issue = _call("issue", token, cloud_id, key)
    if not isinstance(issue, dict):
        raise JiraProblem("shape", "Jira sent an unexpected answer")
    real = str(issue.get("key") or key)
    if real != key:  # the issue moved: keep the key Jira uses now, if it still belongs here
        if not ISSUE_KEY_RE.fullmatch(real) or real.rsplit("-", 1)[0] != project:
            raise JiraProblem("wrong_project", f"{key} moved to {real[:24]}, outside project {project}")
        key = real
    now = _k._now()
    with _session(write=True) as c:
        _, lanes_cur, linked_cur, site_cur = c.batch(
            ("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"jira-import:{board}:{key}",)),
            boards.lanes_stmt(board),
            (_LINKED_SQL, (board, key)),
            ("SELECT site_url FROM jira_accounts WHERE user_id=%s", (uid,)),
        )
        linked = linked_cur.fetchone()
        if linked is not None:  # a concurrent import won
            return _imported(linked["task_id"], key, linked["mode"], board, False)
        board_lanes = boards.parse_lanes(lanes_cur)
        if lane not in board_lanes:
            raise ValueError(
                f"lane {lane!r} is not a lane of board {board!r} ({', '.join(board_lanes)}); "
                f"add it with: agent-kanban board add-lane {board} {lane}"
            )
        site = site_cur.fetchone()
        link = _issue_link(site["site_url"] if site else None, key, issue.get("url"))
        title, description = _import_text(key, issue, link)
        title, title_hit = redact(title)
        description, desc_hit = redact(description)
        task_links = [_links.parse(link)] if link else []
        tid = c.execute(
            "INSERT INTO tasks(title,description,lane,repo,priority,status,assignee,created_by,created_at,updated_at,"
            "board,user_id,links) VALUES(%s,%s,%s,'',2,'todo','','OWNER',%s,%s,%s,%s,%s) RETURNING id",
            (title, description, lane, now, now, board, uid, json.dumps(task_links, ensure_ascii=False)),
        ).fetchone()["id"]
        stmts = [
            _event_stmt(tid, "OWNER", "created", title),
            _event_stmt(tid, "OWNER", "jira:imported", f"{key} mode={mode}"),
            (
                "INSERT INTO jira_sync(task_id, issue_key, mode, imported_by, state, updated_at) "
                "VALUES(%s,%s,%s,%s,'idle',%s)",
                (tid, key, mode, uid, now),
            ),
        ]
        if title_hit or desc_hit:
            fields = ",".join(f for f, hit in (("title", title_hit), ("description", desc_hit)) if hit)
            stmts.append(_event_stmt(tid, "OWNER", "redacted", f"fields={fields}"))
        c.batch(*stmts, last=True)
    return _imported(tid, key, mode, board, True, link)


# --- retry a push (editors) --------------------------------------------------------------------


def jira_retry(task_id):
    """Queue the anchor's pending Jira push again, due now with fresh attempts (editors): for a push that is
    `failed` or `waiting_user` (after reconnecting Jira). The push still runs with the token of the human
    behind the change; only when the change had none (a SYSTEM close with no human on the task) does the
    retrying user become the one who pushes. Returns {id, issue_key, pending, state}."""
    try:
        tid = int(task_id)
    except (TypeError, ValueError):
        raise ValueError(f"task id must be an integer, got {task_id!r}") from None
    with _session(write=True) as c:
        row = c.execute(
            "SELECT t.id, t.board, s.issue_key, s.pending FROM tasks t LEFT JOIN jira_sync s ON s.task_id=t.id "
            "WHERE t.id=%s FOR UPDATE OF t",
            (tid,),
        ).fetchone()
        if row is None:
            raise authz.PermissionDenied(f"task {tid} not found", hidden=True)
        authz.check_task(row, "write")
        authz.require(row["board"], "write")
        if row["issue_key"] is None:
            raise ValueError(f"task #{tid} is not linked to a Jira issue")
        if row["pending"] is None:
            raise ValueError(f"task #{tid} has nothing to push to Jira")
        now = _k._now()
        c.batch(
            (
                "UPDATE jira_sync SET state='queued', attempts=0, next_at=%s, last_error_code='', "
                "pending_user_id=COALESCE(pending_user_id, %s), updated_at=%s WHERE task_id=%s",
                (now, authz.stamp(), now, tid),
            ),
            _event_stmt(tid, "OWNER", "jira:retry", f"{row['issue_key']} {row['pending']}"),
            last=True,
        )
    return {"id": tid, "issue_key": row["issue_key"], "pending": row["pending"], "state": "queued"}

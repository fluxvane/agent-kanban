"""The jira-sync leader job: push queued `jira_sync` rows to Jira. The only code that writes to Jira.

`update()` / `close_merged()` queue a push in the same transaction as the status change (core/jira_outbox.py).
Every 30 s the leader takes up to BATCH due rows (`FOR UPDATE SKIP LOCKED`), marks them taken (due
again after CLAIM_SECS, in case the pass dies mid-push) and pushes each one with the token of the human
behind the change (`pending_user_id`), never anyone else's:

- a mapped status: one transition to `status_map[pending].id`, skipped when the issue is already there; no
  transition leads there -> `failed` (`no_transition`);
- `done` with `comment_on_done`, or `reopened` (comment only, never a backward transition): one comment, the
  redacted task report capped at COMMENT_MAX_BYTES, plus the task's PR/MR links.

Success -> `idle`, `last_pushed=pending`, event `jira:pushed`. No usable token (or the account is on another
site than the board) -> `waiting_user` (reconnecting re-queues; or `jira_retry`). 5xx, network trouble
and 429 back off `min(2^attempts * 30 s, 1 h)` (at least the 429's Retry-After) for at most MAX_ATTEMPTS
attempts, then `failed`; any other Jira error -> `failed`. `failed` / `waiting_user` record an event with the
fixed error code. Nothing raises out of a pass for one bad row (skip-not-raise, like mr_sync), and no token,
Jira text or ciphertext is logged or stored.

The Atlassian client and token store are reached through core/jira.py's `_client()` / `_token()` seams.
"""

import json
import re

from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import jira as jira_core
from agent_kanban.core import links as _links
from agent_kanban.core.jira_outbox import REOPENED
from agent_kanban.core.redact import redact

INTERVAL_SECS = 30
BATCH = 20
MAX_ATTEMPTS = 8
BACKOFF_BASE_SECS = 30
BACKOFF_MAX_SECS = 3600
CLAIM_SECS = 300
COMMENT_MAX_BYTES = 2048
MAX_COMMENT_LINKS = 10
_CODE_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_RETRYABLE_RE = re.compile(r"^(rate_limited|unreachable|http_5[0-9][0-9])$")

# Take the due rows: lock them (skipping rows another pass holds), push next_at out by CLAIM_SECS, and read
# what the push needs. `updated_at` set here is the row's version: a result is only written back while it
# still matches, so a status change that re-queued the row during the push is never overwritten.
_CLAIM_SQL = """
WITH due AS (
  SELECT task_id FROM jira_sync WHERE state='queued' AND next_at <= %s
  ORDER BY next_at, task_id LIMIT %s FOR UPDATE SKIP LOCKED),
claimed AS (
  UPDATE jira_sync s SET next_at=%s, updated_at=%s FROM due WHERE s.task_id = due.task_id
  RETURNING s.task_id, s.issue_key, s.pending, s.pending_user_id, s.attempts, s.updated_at)
SELECT c.task_id, c.issue_key, c.pending, c.pending_user_id, c.attempts, c.updated_at AS version,
       t.status, t.report, t.links, b.cloud_id, b.status_map, b.comment_on_done
FROM claimed c JOIN tasks t ON t.id = c.task_id LEFT JOIN board_jira b ON b.board = t.board
ORDER BY c.task_id
"""

_EVENT_SQL = (
    "INSERT INTO events(task_id, agent, kind, message, ts, user_id) SELECT task_id, 'SYSTEM', %s, %s, %s, NULL FROM upd"
)


def enabled():
    return jira_core.enabled()


def interval_secs():
    return INTERVAL_SECS


def backoff_secs(attempts, retry_after=None):
    """Delay before the next try after `attempts` earlier failures: min(2^attempts * 30 s, 1 h), and at least
    a 429's Retry-After (still capped at 1 h)."""
    delay = min(BACKOFF_BASE_SECS * (2 ** max(0, int(attempts))), BACKOFF_MAX_SECS)
    if retry_after:
        try:
            delay = max(delay, min(float(retry_after), BACKOFF_MAX_SECS))
        except (TypeError, ValueError):
            pass
    return delay


def _cap_bytes(text, limit):
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[: limit - 4].decode("utf-8", "ignore").rstrip() + " ..."


def comment_for(row, pending):
    """(text, links) of the comment for `row`: the redacted report (done) or a reopen notice, at most
    COMMENT_MAX_BYTES, plus the task's PR/MR urls."""
    tid = row["task_id"]
    if pending == REOPENED:
        text = f"Reopened on agent-kanban: task #{tid} is {row['status']} again."
    else:
        text = f"Done on agent-kanban (task #{tid})."
        report = redact((row["report"] or "").strip())[0]
        if report:
            text += "\n\n" + report
    urls = [x["url"] for x in _links.merged(row) if x.get("kind") in ("pr", "mr") and x.get("url")]
    return _cap_bytes(text, COMMENT_MAX_BYTES), urls[:MAX_COMMENT_LINKS]


class _Outcome(Exception):
    """A row's push ended without success: state (`waiting_user` | `failed`) and a fixed code."""

    def __init__(self, state, code):
        super().__init__(code)
        self.state, self.code = state, code


def _push(row, http):
    """Push one claimed row. Returns None on success, raises _Outcome or the client's JiraError."""
    pending = row["pending"]
    if row["cloud_id"] is None:
        raise _Outcome("failed", "not_mapped")
    try:
        status_map = json.loads(row["status_map"] or "{}")
    except (TypeError, ValueError):
        status_map = {}
    if pending != REOPENED and not (isinstance(status_map.get(pending), dict) and status_map[pending].get("id")):
        raise _Outcome("failed", "not_mapped")
    uid = row["pending_user_id"]
    got = jira_core._token(uid) if uid is not None else None
    if not got:
        raise _Outcome("waiting_user", "not_connected")
    token, cloud_id = got
    if cloud_id != row["cloud_id"]:
        raise _Outcome("waiting_user", "site_mismatch")
    client, key = jira_core._client(), row["issue_key"]
    if pending != REOPENED:
        target = str(status_map[pending]["id"])
        current = client.issue(token, cloud_id, key, http=http)
        status = current.get("status") if isinstance(current, dict) else None
        if not (isinstance(status, dict) and str(status.get("id")) == target):
            match = next(
                (
                    t
                    for t in client.transitions(token, cloud_id, key, http=http)
                    if isinstance(t, dict) and isinstance(t.get("to"), dict) and str(t["to"].get("id")) == target
                ),
                None,
            )
            if match is None:
                raise _Outcome("failed", "no_transition")
            client.transition(token, cloud_id, key, str(match["id"]), http=http)
    if pending == REOPENED or (pending == "done" and row["comment_on_done"]):
        text, urls = comment_for(row, pending)
        client.comment(token, cloud_id, key, text, urls, http=http)


def _write(row, now, sets, args, event=None):
    """Write one row's result while its version still matches, with an optional (kind, message) event."""
    sql = f"UPDATE jira_sync SET {sets}, updated_at=%s WHERE task_id=%s AND updated_at=%s RETURNING task_id"
    params = (*args, now, row["task_id"], row["version"])
    with k._session(write=True) as c:
        if event is None:
            c.execute(sql, params, last=True)
        else:
            c.execute(f"WITH upd AS ({sql}) {_EVENT_SQL}", (*params, event[0], event[1], now), last=True)


def _settle(row, now, error):
    """Record a failed push: back off, or end in `failed` / `waiting_user`. Returns the resulting state."""
    if isinstance(error, _Outcome):
        state, code, retry_after = error.state, error.code, None
    else:
        code = str(getattr(error, "code", "") or "")
        code = code if _CODE_RE.match(code) else "internal"
        retry_after = getattr(error, "retry_after", None)
        if code == "invalid_grant":
            state, code = "waiting_user", "needs_reconnect"
        elif _RETRYABLE_RE.match(code) or code == "internal":
            state = "queued"
        else:
            state = "failed"
    attempts = int(row["attempts"] or 0) + 1
    if state == "queued" and attempts >= MAX_ATTEMPTS:
        state = "failed"
    if state == "queued":
        _write(
            row,
            now,
            "state='queued', attempts=%s, next_at=%s, last_error_code=%s",
            (attempts, now + backoff_secs(attempts - 1, retry_after), code),
        )
    else:
        _write(
            row,
            now,
            "state=%s, attempts=%s, next_at=NULL, last_error_code=%s",
            (state, attempts, code),
            event=(f"jira:{state}", f"{row['issue_key']} {row['pending']}: {code}"),
        )
    return state


def push_pending(now=None, http=None):
    """One pass of the jira-sync job (SYSTEM only). `now` and `http` (handed to every Jira client call) are
    test seams. Returns {ok, pushed, retry, waiting, failed}."""
    authz.require_system("push_pending")
    if not enabled():
        return {"ok": False, "reason": "Jira is not configured"}
    now = k._now() if now is None else now
    with k._session(write=True) as c:
        rows = c.execute(_CLAIM_SQL, (now, BATCH, now + CLAIM_SECS, now), last=True).fetchall()
    out = {"ok": True, "pushed": 0, "retry": 0, "waiting": 0, "failed": 0}
    for row in rows:
        try:
            client = jira_core._client()
            try:
                _push(row, http)
            except client.JiraError as e:
                state = _settle(row, now, e)
            except _Outcome as e:
                state = _settle(row, now, e)
            else:
                _write(
                    row,
                    now,
                    "last_pushed=pending, pending=NULL, pending_user_id=NULL, state='idle', attempts=0, "
                    "next_at=NULL, last_error_code=''",
                    (),
                    event=("jira:pushed", f"{row['issue_key']} {row['pending']}"),
                )
                state = "idle"
        except Exception as e:  # one bad row never stops the pass; the row backs off like a network error
            try:
                state = _settle(row, now, e)
            except Exception:
                continue
        out[{"idle": "pushed", "queued": "retry", "waiting_user": "waiting", "failed": "failed"}[state]] += 1
    return out

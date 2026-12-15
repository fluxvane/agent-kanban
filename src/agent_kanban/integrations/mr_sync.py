"""`agent-kanban mr-sync`: refresh the state/pipeline status of every GitLab
MR linked from an open task, so `update(..., status="done")` can block on an
open or red MR. Read-only against GitLab; never stores or logs the token.

Runs on demand (CLI) and, when a token is configured, on the web service's
existing periodic tick (throttled — see server/app.py).
"""

from agent_kanban import core as k
from agent_kanban.integrations import gitlab as gl


def run(board=None, fetch=None, tok=None):
    """Sync every mr-kind link on every open task (board '*' for all boards).
    `fetch`/`tok` are injectable for tests; real calls go through gitlab.py.
    Never raises for a single bad/unreachable ref — that ref is just skipped,
    so one dead link can't stop the rest of the board from syncing."""
    tok = gl.token() if tok is None else tok
    if not tok:
        return {"ok": False, "reason": "no GitLab token (KANBAN_GITLAB_TOKEN or `glab auth token`)"}
    fetch = fetch or gl.fetch_mr_state
    checked = changed = skipped = 0
    for t in k.list_tasks(include_closed=False, board=board or "*"):
        for lk in t.get("links", []):
            if lk.get("kind") != "mr":
                continue
            parsed = gl.parse_mr_ref(lk["ref"])
            if not parsed:
                skipped += 1
                continue
            host, project_path, iid = parsed
            result = fetch(host, project_path, iid, tok)
            checked += 1
            if result is None:
                skipped += 1
                continue
            if k.sync_mr_state(
                t["id"], lk["ref"], result["state"], result["pipeline_status"], result.get("pipeline_detail", "")
            ):
                changed += 1
    return {"ok": True, "checked": checked, "changed": changed, "skipped": skipped}

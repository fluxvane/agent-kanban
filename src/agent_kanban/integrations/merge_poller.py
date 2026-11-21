"""Auto-close `review` tasks once their linked PR/MR is merged.

Opt-in: a leader-only job (runtime.JobRunner) in server.app scans `review` tasks every
`[merge_poller] interval_secs` (default 300) when `[merge_poller] enabled`
in config.toml or KANBAN_MERGE_POLLER=1. For each task, the first `pr`/`mr`
link that carries a URL decides the checker: `github.com` -> `gh pr view`
(run for several tasks at once, at most MAX_WORKERS in flight); any other
host is GitLab, answered from the `mr_state` table that `agent-kanban
mr-sync` keeps fresh, with no `glab` call (no sync yet -> task left alone).
A merged state closes the task via the privileged OWNER update path (same as
the web UI) and records a `merged` event as agent SYSTEM; the DB writes all
happen in the polling thread. Everything is best-effort: missing CLIs,
timeouts and bad output are logged to <home>/web.log and the task is left
alone.
"""

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.auth import authz
from agent_kanban.core import jira_outbox
from agent_kanban.core.transitions import LEASED

STATE_TIMEOUT_SECS = 30
MAX_WORKERS = 4


def enabled():
    return config.flag("merge_poller", "enabled", False, env="KANBAN_MERGE_POLLER")


def interval_secs():
    return config.setting("merge_poller", "interval_secs", 5 * 60)


def _log(msg):
    try:
        os.makedirs(config.home(), exist_ok=True)
        with open(os.path.join(config.home(), "web.log"), "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg[:500] + "\n")
    except OSError:
        pass


def _link_for(task):
    """First URL-bearing pr/mr link on the task, else None."""
    for lnk in task.get("links") or []:
        if lnk.get("kind") in ("pr", "mr") and lnk.get("url"):
            return lnk
    return None


def _is_github(url):
    return urlparse(url).netloc.lower().endswith("github.com")


def _gh_state(url):
    """Lowercased merge state ('merged', 'open', ...) from `gh pr view`, or
    None on any failure."""
    argv = ["gh", "pr", "view", url, "--json", "state"]
    try:
        p = subprocess.run(argv, capture_output=True, timeout=STATE_TIMEOUT_SECS, text=True)
    except Exception as e:
        _log(f"merge_poller: {argv[0]} failed for {url}: {e}")
        return None
    if p.returncode != 0:
        _log(f"merge_poller: {argv[0]} exit {p.returncode} for {url}: {(p.stderr or '')[:200]}")
        return None
    try:
        state = json.loads(p.stdout).get("state")
    except (json.JSONDecodeError, AttributeError, TypeError):
        _log(f"merge_poller: unparseable {argv[0]} output for {url}: {(p.stdout or '')[:200]}")
        return None
    return str(state).lower() if state else None


def close_merged(task_id, url, from_statuses=("review",)):
    """<from_statuses> -> done through the same privileged path the web UI uses (OWNER), then the
    spec'd `merged` event as agent SYSTEM, atomically. Shared by this poller (from `review`) and the
    webhooks (`[webhook] close_from`): both lock the row and re-check the status, so a task that
    moved on, or was already closed by the other path, is left alone (returns False)."""
    with k._session(write=True) as c:
        cur, jira_cur = c.batch(
            ("SELECT status FROM tasks WHERE id=%s FOR UPDATE", (int(task_id),)), jira_outbox.lookup_stmt(task_id)
        )
        r, jira_row = cur.fetchone(), jira_cur.fetchone()
        if not r or r["status"] not in from_statuses:
            return False  # moved on since the scan
        sets, args = "status='done', updated_at=%s", [time.time()]
        if r["status"] in LEASED:
            sets += ", lease_expires_at=NULL"
            if r["status"] == "waiting_ci":
                sets += ", lease_secs=%s"
                args.append(k.LEASE_SECS_DEFAULT)
        writes = [
            (f"UPDATE tasks SET {sets} WHERE id=%s", (*args, int(task_id))),
            k._event_stmt(int(task_id), "SYSTEM", "status:done", ""),
            k._event_stmt(int(task_id), "SYSTEM", "merged", url),
        ]
        if jira_outbox.pending_for(jira_row, r["status"], "done"):
            # SYSTEM closes, so the push runs as the newest human on the task.
            writes.append(jira_outbox.enqueue_stmt(int(task_id), "done", authz.stamp()))
        c.batch(*writes, last=True)
        return True


def poll():
    """One scan pass. Returns the number of tasks auto-closed."""
    candidates = []  # [task id, url, state]; GitLab state comes from mr_state, GitHub's filled in below
    gh_idx = []  # indexes into candidates that need a `gh` answer
    for task in k.list_tasks(status="review", board="*"):
        lnk = _link_for(task)
        if not lnk:
            continue
        url = lnk["url"]
        if _is_github(url):
            gh_idx.append(len(candidates))
            candidates.append([task["id"], url, None])
        else:
            candidates.append([task["id"], url, str(lnk.get("state") or "").lower()])
    if gh_idx:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            for i, state in zip(gh_idx, ex.map(lambda j: _gh_state(candidates[j][1]), gh_idx)):
                candidates[i][2] = state
    merged = 0
    for task_id, url, state in candidates:
        if state != "merged":
            continue
        try:
            if close_merged(task_id, url):
                merged += 1
        except Exception as e:
            _log(f"merge_poller: close failed for #{task_id}: {e}")
    return merged

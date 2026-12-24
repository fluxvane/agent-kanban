"""Notifications for the web server daemon.

A daemon thread in server.app polls the `events` table every
`[notify] interval_secs` (default 30) and sends a best-effort notification —
macOS `osascript` and/or a Slack webhook — when:

- a task is created in the `owner` lane         (event kind `created`)
- a task is handed to a person                  (event kind `status:human`, or `created` as such)
- a task is set to `blocked`                    (event kind `status:blocked`)
- a lease expires                               (event kind `lease_expired`)
- a stale agent is still holding an open task   (polled from needs_me())

Disabled by default. Enabled when `[notify] enabled = true` in config.toml
(or KANBAN_NOTIFY=1) or when a Slack webhook URL is configured. Delivery
itself is also gated per channel: `osascript` only runs on macOS unless
`[notify] macos = false`; Slack only when `notify.slack_webhook_url`
(or KANBAN_SLACK_WEBHOOK_URL) is set. Each (kind, task_id) fires at most once
per 30 minutes, tracked in memory. Everything is best-effort: errors are
logged (runtime.job_log: the server's log, and <home>/web.log on a local one)
and never reach the server loop.
"""

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request

from agent_kanban import config
from agent_kanban import core as k
from agent_kanban.server import runtime

DEDUP_WINDOW_SECS = 30 * 60
NOTIFY_KINDS = ("created", "status:human", "status:blocked", "lease_expired")

_last_event_id = None
_sent = {}  # (kind, task_id) -> last send ts


def enabled():
    if config.flag("notify", "enabled", False, env="KANBAN_NOTIFY"):
        return True
    return bool(config.setting("notify", "slack_webhook_url", "", env="KANBAN_SLACK_WEBHOOK_URL", cast=None))


def interval_secs():
    return config.setting("notify", "interval_secs", 30)


def _reset():
    """Test hook: clear the event cursor and dedup cache."""
    global _last_event_id
    _last_event_id = None
    _sent.clear()


def _failed(channel, e):
    """Only what kind of error it was: its text can hold the webhook URL (which is a secret) or the notification."""
    status = {"status": e.code} if isinstance(e, urllib.error.HTTPError) else {}
    cause = getattr(e, "reason", None)  # URLError: what went wrong underneath
    error = type(cause if isinstance(cause, Exception) else e).__name__
    runtime.job_log("notification failed", channel=channel, error=error, **status)


def _send_macos(title, body):
    esc = lambda s: str(s).replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
    subprocess.run(
        ["osascript", "-e", f'display notification "{esc(body)}" with title "{esc(title)}"'],
        capture_output=True,
        timeout=15,
    )


def _send_slack(url, title, body):
    req = urllib.request.Request(
        url,
        data=json.dumps({"text": f"*{title}*\n{body}"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10):
        pass


def send(title, body):
    """Best-effort fan-out to every configured channel; swallows + logs errors."""
    if config.flag("notify", "macos", True) and sys.platform == "darwin":
        try:
            _send_macos(title, body)
        except Exception as e:
            _failed("macos", e)
    url = config.setting("notify", "slack_webhook_url", "", env="KANBAN_SLACK_WEBHOOK_URL", cast=None)
    if url:
        try:
            _send_slack(url, title, body)
        except Exception as e:
            _failed("slack", e)


def _mark_or_skip(key, now):
    last = _sent.get(key)
    if last is not None and now - last < DEDUP_WINDOW_SECS:
        return True
    _sent[key] = now
    if len(_sent) > 1000:  # bound the dedup cache
        cutoff = now - DEDUP_WINDOW_SECS
        for kk in [kk for kk, ts in _sent.items() if ts < cutoff]:
            del _sent[kk]
    return False


def _poll_events(c, now):
    global _last_event_id
    if _last_event_id is None:
        _last_event_id = c.execute("SELECT COALESCE(MAX(id),0) AS n FROM events").fetchone()["n"]
        return
    rows = c.execute(
        "SELECT e.id, e.task_id, e.kind, e.message, t.title, t.lane, t.status "
        "FROM events e LEFT JOIN tasks t ON t.id = e.task_id "
        "WHERE e.id > %s AND e.kind = ANY(%s::text[]) ORDER BY e.id",
        (_last_event_id, list(NOTIFY_KINDS)),
    ).fetchall()
    asked = {r["task_id"] for r in rows if r["kind"] == "status:human"}
    for r in rows:
        _last_event_id = max(_last_event_id, r["id"])
        tid, kind = r["task_id"], r["kind"]
        if kind == "created":
            # "A new owner task appears": created events only fire for the owner lane, or for a person's task.
            if r["status"] == "human":
                if tid in asked:  # created and handed over since the last poll: the other event has the question
                    continue
                kind = "status:human"
            elif r["lane"] != "owner":
                continue
        if _mark_or_skip((kind, tid), now):
            continue
        title = {
            "created": "New task in your lane",
            "status:human": "Waiting for you",
            "status:blocked": "Task blocked",
            "lease_expired": "Lease expired",
        }[kind]
        send(title, f"#{tid} {r['title'] or ''} — {r['message'] or ''}".strip())


def _poll_stale(now):
    for h in k.needs_me(board="*").get("stale_holders") or []:
        for t in h["tasks"]:
            if _mark_or_skip(("stale_holder", t["id"]), now):
                continue
            send("Agent stale, holding task", f"{h['agent']} quiet — #{t['id']} {t['title']}")


def poll():
    now = time.time()
    c = k.conn()
    try:
        _poll_events(c, now)
    finally:
        c.close()
    _poll_stale(now)

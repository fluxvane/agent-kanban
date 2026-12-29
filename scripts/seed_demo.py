#!/usr/bin/env python3
"""Seed a throwaway demo board in PostgreSQL for manual QA of the web UI.

Usage:
  export KANBAN_DATABASE_URL=postgresql://user:pw@127.0.0.1:5432/dbname
  uv run python scripts/seed_demo.py --schema ak_demo
  KANBAN_DATABASE_URL=<printed url, add your password> uv run agent-kanban serve --port 18765

Seeds the database named by KANBAN_DATABASE_URL (refuses to run when it is unset). Nothing is
ever dropped, so the target must be fresh/empty:
  --schema NAME   CREATE SCHEMA NAME (it must not exist yet) and seed that schema only, selected
                  through the connection's `options` parameter (search_path). Recommended.
                  The printed connection string never contains the password.
  --i-know-this-is-a-throwaway-db
                  required when the database host is not loopback (127.0.0.0/8, ::1, localhost,
                  a unix socket): the demo data is meant for local throwaway databases only.
"""

import argparse
import os
import re
import sys
import time
from datetime import date, timedelta

URL_ENV = "KANBAN_DATABASE_URL"
SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _is_loopback(host):
    host = (host or "").strip()
    if not host or host.startswith("/"):  # empty -> libpq default (unix socket)
        return True
    return host == "localhost" or host == "::1" or host.startswith("127.")


def _hosts(info):
    return [h for h in (info.get("hostaddr") or info.get("host") or "").split(",")]


def _public(info):
    """Connection string without the password."""
    from psycopg.conninfo import make_conninfo

    return make_conninfo("", **{k: v for k, v in info.items() if k != "password"})


def demo_docs(k):
    epic = k.add_task("Album sharing", type="epic", board="acme-demo")["id"]
    k.add_task("Share links with an expiry date", parent_id=epic, board="acme-demo", status="done")
    k.add_task("Revoke a share link", parent_id=epic, board="acme-demo")
    k.write_doc(
        "album-sharing",
        "MAIN",
        board="acme-demo",
        kind="plan",
        tasks=[epic],
        body="# Album sharing\n\nLet people share an album **without an account**.\n\n## Steps\n\n"
        "1. Share links with an expiry date\n2. Revoke a link\n\n## Limits\n\n| Plan | Links |\n| --- | --- |\n"
        "| Free | 3 |\n| Pro | 100 |\n",
    )
    k.write_doc(
        "deploy-notes",
        "W1",
        board="acme-demo",
        body="# Deploy notes\n\nRun `make migrate` before the rollout.\n",
    )


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--schema", help="create this schema and seed it (must not exist)")
    ap.add_argument("--i-know-this-is-a-throwaway-db", action="store_true", dest="throwaway")
    a = ap.parse_args(argv)

    url = os.environ.get(URL_ENV)
    if not url:
        print(f"refusing: {URL_ENV} is not set (this script seeds the PostgreSQL named by it)")
        return 2
    if a.schema and not SCHEMA_RE.match(a.schema):
        print(f"refusing: invalid schema name {a.schema!r} (use lowercase letters, digits, underscores)")
        return 2

    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    info = conninfo_to_dict(url)
    if not all(_is_loopback(h) for h in _hosts(info)) and not a.throwaway:
        print(
            f"refusing: database host {info.get('hostaddr') or info.get('host')!r} is not loopback; "
            "pass --i-know-this-is-a-throwaway-db if this really is a throwaway database"
        )
        return 2

    if a.schema:
        import psycopg

        with psycopg.connect(url, autocommit=True) as c:
            c.execute(f'CREATE SCHEMA "{a.schema}"')
        url = make_conninfo(url, options=f"-c search_path={a.schema}")
        info = conninfo_to_dict(url)
    os.environ[URL_ENV] = url
    os.environ["KANBAN_BOARD"] = "acme-demo"

    from agent_kanban import core as k
    from agent_kanban.core import boards
    from agent_kanban.storage import db as _db

    boards.add_lane("acme-demo", "standin")

    now = time.time()
    LONG_DESC = (
        """Multi-line description for QA.

Steps:
1. Reproduce the issue on a fresh clone.
2. Check the logs for the traceback below.
3. Verify the fix against staging.

Expected: the worker picks this up, heartbeats, and reports.
Notes: <b>html</b> must render as text, not markup."""
        + "\n"
        + "filler line\n" * 30
    )

    # --- acme-demo ---
    k.add_task(
        "Fix EXIF rotation on upload", LONG_DESC, lane="worker", repo="acme-photos", priority=1, board="acme-demo"
    )
    k.add_task("Add retry to S3 uploads", lane="worker", repo="acme-photos", priority=2, board="acme-demo")
    k.add_task("Write release notes for 2.4", lane="standin", board="acme-demo")
    k.add_task("Investigate duplicate thumbnails", lane="worker", repo="acme-photos", board="acme-demo")
    k.add_task("Decide: keep or drop RAW support?", lane="owner", priority=1, board="acme-demo")
    k.add_task("Approve new pricing tier", lane="owner", board="acme-demo")
    k.add_task("Pick cover photo for landing", lane="owner", priority=3, board="acme-demo")

    # backlog: planned for later, off the board and never handed out by claim
    k.add_task("Support HEIC uploads", lane="worker", repo="acme-photos", status="backlog", board="acme-demo")
    k.add_task("Dark mode for the album viewer", lane="worker", priority=3, status="backlog", board="acme-demo")
    k.add_task("Evaluate a CDN for thumbnails", lane="standin", priority=1, status="backlog", board="acme-demo")
    epic = k.add_task("Shared albums v3", type="epic", status="backlog", board="acme-demo")
    k.add_task("Invite links with expiry", parent_id=epic["id"], status="backlog", board="acme-demo")

    t = k.add_task("Migrate album shares to v2 API", lane="worker", repo="acme-photos", board="acme-demo")
    k.claim("W1", task_id=t["id"])
    k.update(t["id"], "W1", status="in_progress", note="schema mapped, starting backfill")

    t = k.add_task("Rebuild search index", lane="worker", board="acme-demo")
    k.claim("W2", task_id=t["id"])

    t = k.add_task("Review: face-tagging opt-out", lane="worker", board="acme-demo")
    k.claim("W1", task_id=t["id"])
    k.update(t["id"], "W1", status="review", report="PR up, 214 photos re-tagged in staging")

    t = k.add_task("Fix 429 on batch import", lane="worker", repo="acme-photos", board="acme-demo")
    k.claim("W2", task_id=t["id"])
    k.update(t["id"], "W2", status="in_progress")
    k.update(
        t["id"], "W2", status="blocked", note="rate-limited by upstream; need API quota bump", blocker_kind="upstream"
    )

    t = k.add_task("Backfill missing EXIF dates", lane="worker", board="acme-demo")
    k.claim("W_STALE1", task_id=t["id"])
    k.update(t["id"], "W_STALE1", status="in_progress")
    k.update(t["id"], "W_STALE1", status="blocked", note="db lock contention with nightly job", blocker_kind="infra")

    t = k.add_task("Quota backoff demo task", lane="worker", board="acme-demo")
    k.claim("W2", task_id=t["id"])
    k.pause(t["id"], "W2", "+45m", note="hit 429, resuming after reset")

    t = k.add_task("Reaped demo task", lane="worker", board="acme-demo")
    with k._session(write=True) as c:
        c.execute("UPDATE tasks SET reaped_at=%s WHERE id=%s", (now - 300, t["id"]))
        c.execute(
            "INSERT INTO events(task_id,agent,kind,message,ts) VALUES(%s,%s,%s,%s,%s)",
            (t["id"], "SYSTEM", "lease_expired", "agent=W_GONE; last_note=halfway through", now - 300),
        )

    t = k.add_task("Ship acme-photos 2.4", lane="worker", repo="acme-photos", board="acme-demo")
    k.update(t["id"], "OWNER", status="done", report="tagged v2.4.0")
    k.add_task("Old experiment", lane="worker", status="cancelled", board="acme-demo")
    k.add_task("Archive 2024 albums", lane="worker", status="done", board="acme-demo")

    # deadlines for the Calendar tab, around the day it is seeded
    dated = [
        ("Fix EXIF rotation on upload", -2),
        ("Approve new pricing tier", 0),
        ("Migrate album shares to v2 API", 0),
    ]
    dated += [("Add retry to S3 uploads", 1), ("Review: face-tagging opt-out", 3), ("Support HEIC uploads", 9)]
    ids = {t["title"]: t["id"] for t in k.list_tasks(board="acme-demo", include_backlog=True)}
    for title, days in dated:
        k.update(ids[title], "OWNER", due_date=(date.today() + timedelta(days=days)).isoformat())

    # releases around the day it is seeded, for the Roadmap tab: one late, one at risk, one on track, one shipped
    def day(offset):
        return (date.today() + timedelta(days=offset)).isoformat()

    for name, first, last, goal in (
        ("2.4", -50, -4, "Uploads that never lose a photo"),
        ("2.5", -20, 24, "Album sharing without an account"),
        ("Mobile beta", -5, 60, "The viewer on phones"),
        ("2.3", -80, -40, "Faster search"),
    ):
        k.write_release(
            name, "MAIN", board="acme-demo", create=True, start_date=day(first), target_date=day(last), goal=goal
        )
    k.write_release("Pricing page", "MAIN", board="acme-demo", create=True, target_date=day(2))
    k.write_release("Someday", "MAIN", board="acme-demo", create=True)
    for release, title, status, kind, due in (
        ("2.4", "Resume interrupted uploads", "done", "story", -10),
        ("2.4", "Upload hangs on a slow network", "todo", "bug", -5),
        ("2.4", "Keep EXIF data on resize", "done", "task", -12),
        ("2.5", "Share links with an expiry date", "done", "story", -3),
        ("2.5", "Shared album shows deleted photos", "todo", "bug", 4),
        ("2.5", "Revoke a share link", "todo", "story", 12),
        ("2.5", "Limit links per plan", "todo", "task", None),
        ("Mobile beta", "Pinch to zoom", "done", "story", -1),
        ("Mobile beta", "Swipe between photos", "todo", "story", 20),
        ("Pricing page", "Compare the plans", "done", "task", -1),
        ("2.3", "Index the captions", "done", "task", -45),
        (None, "Login loops on an expired session", "todo", "bug", None),
        (None, "Renew the TLS certificate", "todo", "task", 3),
    ):
        k.add_task(
            title, board="acme-demo", type=kind, status=status, release=release, due_date=day(due) if due else None
        )
    k.write_release("2.3", "MAIN", board="acme-demo", status="released")

    # stale agents holding open tasks
    t = k.add_task("Stale holder: thumbnail worker", lane="worker", board="acme-demo")
    k.claim("W_STALE1", task_id=t["id"])
    t = k.add_task("Stale holder: metadata sync", lane="worker", board="acme-demo")
    k.claim("W_STALE2", task_id=t["id"])
    k.update(t["id"], "W_STALE2", status="in_progress")

    # links: GitHub PR + GitLab MR + plain ref
    t = k.add_task("Merge upload pipeline PR", lane="worker", board="acme-demo")
    k.update(t["id"], "OWNER", link="https://github.com/acme/photos/pull/128")
    k.update(t["id"], "OWNER", link="https://gitlab.com/acme/photos/-/merge_requests/42")
    k.update(t["id"], "OWNER", link="acme-photos!77")

    # --- acme-web ---
    k.add_task("Generate 3 logo variants for Acme", lane="worker", board="acme-web")
    k.add_task("Tune vectorizer thresholds", lane="worker", priority=1, board="acme-web")
    k.add_task("Empty-state illustration", lane="worker", board="acme-web")
    k.add_task("Animated logo export", lane="worker", status="backlog", board="acme-web")
    t = k.add_task("Export SVG with fonts embedded", lane="worker", board="acme-web")
    k.claim("W1", task_id=t["id"])
    k.update(t["id"], "W1", status="in_progress")
    k.add_task("Logo API rate limits", lane="worker", status="done", board="acme-web")
    k.add_task("Old brand kit cleanup", lane="worker", status="cancelled", board="acme-web")

    # --- agents: 3 alive, 2 stale (holding tasks above) ---
    k.heartbeat("MAIN", note="orchestrating")
    k.heartbeat("W1", note="on in_progress tasks")
    k.heartbeat("W2", note="paused on quota")
    with k._session(write=True) as c:
        old_ts = now - 40 * 60
        for name in ("W_STALE1", "W_STALE2"):
            c.execute("UPDATE presence SET last_seen=%s WHERE name=%s", (old_ts, name))

    with k._session(write=False) as c:
        counts = c.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status ORDER BY status").fetchall()
    where = _db.describe(url)
    demo_docs(k)
    print(f"seeded {where}" + (f" (schema {a.schema})" if a.schema else ""))
    for r in counts:
        print(f"  {r['status']}: {r['n']}")
    print(
        f'serve with (add password=... if needed):\n{URL_ENV}="{_public(info)}" uv run agent-kanban serve --port 18765'
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Benchmark hot paths and payload sizes on a synthetic kanban database.

Usage: KANBAN_BENCH_DATABASE_URL=postgresql://user:pw@127.0.0.1:5432/dbname \\
       uv run python scripts/bench.py [--tasks 6300] [--events 157500] [--open 300] [--keep]

Creates a throwaway schema (`bench_<rand>`) in the database named by KANBAN_BENCH_DATABASE_URL,
fills it, drops it on exit unless --keep, then prints:
  * median wall time (ms) of the hot paths (list, metrics, claim, heartbeat, config, conn);
  * bytes and ~tokens (bytes/4) of the MCP payloads an agent pays for, plus SKILL.md.

Refuses to run when the variable is unset or the host is not loopback. Timings are machine-dependent
(and include the network round trips to that database); the deterministic size budgets live in
tests/test_payload_budget.py.
"""

import argparse
import contextlib
import io
import json
import os
import random
import secrets
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOARD = "bench"
URL_ENV = "KANBAN_BENCH_DATABASE_URL"
CLOSED = ("done", "cancelled")
OPEN_STATUSES = ("todo", "todo", "claimed", "in_progress", "in_progress", "review", "blocked")
KINDS = ("heartbeat", "note", "status:in_progress", "claimed", "mr", "status:review", "status:done")


def _chunks(rows, size=500):
    for i in range(0, len(rows), size):
        yield rows[i : i + size]


def build(tasks, events, n_open):
    """Open the pool (creating the schema), then bulk-insert with SQL in one transaction."""
    os.environ["KANBAN_BOARD"] = BOARD
    from agent_kanban import core as k
    from agent_kanban.core import boards
    from agent_kanban.core import links as links_mod

    rnd = random.Random(7)
    now = time.time()
    task_sql = (
        "INSERT INTO tasks(title,description,lane,repo,priority,status,assignee,links,report,"
        "created_by,created_at,updated_at,lease_expires_at,lease_secs,board) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
    )
    stmts = []
    for i in range(tasks):
        is_open = i >= tasks - n_open
        status = rnd.choice(OPEN_STATUSES) if is_open else rnd.choice(CLOSED)
        assignee = "" if status == "todo" else f"W{rnd.randint(1, 40)}"
        created = now - (tasks - i) * 600
        desc = ("Step %d: reproduce, fix, verify. " % i) * rnd.randint(8, 30)
        lease = now + 1200 if status in ("claimed", "in_progress") else None
        links = [links_mod.parse(f"bench-repo!{i}")] if status in ("review", "done") else []
        stmts.append(
            (
                task_sql,
                (
                    f"Task {i}: implement feature {i % 97} for the bench repo",
                    desc,
                    "worker",
                    "bench-repo",
                    rnd.choice((1, 2, 2, 2, 3)),
                    status,
                    assignee,
                    json.dumps(links),
                    "shipped" if status == "done" else "",
                    "MAIN",
                    created,
                    created + 300,
                    lease,
                    1200 if lease else None,
                    BOARD,
                ),
            )
        )
    per = max(1, events // tasks)
    event_sql = "INSERT INTO events(task_id,agent,kind,message,ts) VALUES(%s,%s,%s,%s,%s)"
    for tid in range(1, tasks + 1):
        base = now - (tasks - tid) * 600
        for j in range(per):
            args = (tid, f"W{rnd.randint(1, 40)}", rnd.choice(KINDS), "progress note %d" % j, base + j * 7)
            stmts.append((event_sql, args))
    for n in range(1, 41):
        stmts.append(
            (
                "INSERT INTO presence(board,name,role,last_seen) VALUES(%s,%s,%s,%s) "
                "ON CONFLICT (board,name) DO UPDATE SET last_seen=excluded.last_seen",
                (BOARD, f"W{n}", "worker", now - n * 30),
            )
        )
    with k._session(write=True) as c:
        boards.ensure_board(c, BOARD)
        for chunk in _chunks(stmts):  # pipelined: one round trip per chunk
            c.batch(*chunk)


def timed(fn, runs=5):
    ts = []
    for _ in range(runs):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    return statistics.median(ts)


def mcp_text(name, args=None):
    """Result text the MCP server would put on the wire for tools/call (or the tools/list line)."""
    from agent_kanban.client import mcp_server

    mcp_server.BOARD, mcp_server.BOARD_SOURCE = BOARD, "bench"
    buf = io.StringIO()
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    if name:
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}
    with contextlib.redirect_stdout(buf):
        mcp_server.handle(req)
    line = buf.getvalue()
    if not name:
        return line
    return json.loads(line)["result"]["content"][0]["text"]


def report(rows, title):
    print(f"\n{title}")
    w = max(len(r[0]) for r in rows)
    for label, *rest in rows:
        print(f"  {label:<{w}}  " + "  ".join(str(x) for x in rest))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tasks", type=int, default=6300)
    ap.add_argument("--events", type=int, default=157500)
    ap.add_argument("--open", type=int, default=300, dest="n_open")
    ap.add_argument("--keep", action="store_true", help="keep the schema after the run")
    a = ap.parse_args(argv)
    url = os.environ.get(URL_ENV)
    if not url:
        print(f"refusing: {URL_ENV} is not set (a throwaway Postgres on loopback)")
        return 2
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    host = conninfo_to_dict(url).get("host") or ""
    if not all(
        (h == "localhost" or h == "::1" or h.startswith("127.") or h.startswith("/") or not h) for h in host.split(",")
    ):
        print(f"refusing: database host {host!r} is not loopback")
        return 2
    if a.n_open > a.tasks:
        print("--open cannot exceed --tasks")
        return 2

    import psycopg

    schema = f"bench_{secrets.token_hex(4)}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
    os.environ["KANBAN_DATABASE_URL"] = make_conninfo(url, options=f"-c search_path={schema}")
    try:
        t0 = time.perf_counter()
        build(a.tasks, a.events, a.n_open)
        print(
            f"built schema {schema}: {a.tasks} tasks, ~{a.events} events, {a.n_open} open, {time.perf_counter() - t0:.1f}s"
        )

        from agent_kanban import core as k
        from agent_kanban.core import metrics
        from agent_kanban.storage import db as _db

        n = iter(range(10_000))
        rows = [
            ("list_tasks open", f"{timed(lambda: k.list_tasks(board=BOARD)):8.1f} ms"),
            ("list_tasks include_closed", f"{timed(lambda: k.list_tasks(include_closed=True, board=BOARD)):8.1f} ms"),
            ("metrics.compute", f"{timed(lambda: metrics.compute(BOARD)):8.1f} ms"),
            ("claim next", f"{timed(lambda: k.claim(f'B{next(n)}', board=BOARD)):8.1f} ms"),
            ("heartbeat", f"{timed(lambda: k.heartbeat('B1', None, 'bench')):8.1f} ms"),
            ("db.url", f"{timed(_db.url):8.1f} ms"),
            ("conn open+close", f"{timed(lambda: k.conn().close()):8.1f} ms"),
        ]
        report(rows, "Hot paths (median of 5)")

        open_ids = [t["id"] for t in k.list_tasks(board=BOARD)]
        payloads = [
            ("tools/list", mcp_text(None)),
            ("kanban_list (open, compact)", mcp_text("kanban_list")),
            ("kanban_list (open, full)", mcp_text("kanban_list", {"full": True})),
            ("kanban_agents", mcp_text("kanban_agents")),
            ("kanban_get", mcp_text("kanban_get", {"id": open_ids[0]})),
            ("SKILL.md", (ROOT / "skills/agent-kanban/SKILL.md").read_text()),
        ]
        ref = ROOT / "skills/agent-kanban/reference.md"
        if ref.exists():
            payloads.append(("reference.md", ref.read_text()))
        report(
            [(label, f"{len(s.encode()):>9} B", f"~{len(s.encode()) // 4:>7} tok") for label, s in payloads],
            f"Payloads ({len(open_ids)} open tasks)",
        )
    finally:
        _db.close_pool()
        if not a.keep:
            with psycopg.connect(url, autocommit=True) as admin:
                admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""HTTP load test of the hosted server (agents, SSE listeners, browsers). Stdlib only.

Usage: KANBAN_LOAD_DATABASE_URL=postgresql://user@127.0.0.1:5432/dbname \\
       uv run python scripts/loadtest.py [--duration 60] [--agents 50] [--sse 10] [--browsers 5] \\
                                         [--pool-max 5] [--think-ms 0] [--port 18770] [--json out.json]

Creates a throwaway schema (`lt_<rand>`) in that database (refuses when the variable is unset or the host is
not loopback), seeds ~300 open tasks on 3 boards, starts the real server (`KANBAN_AUTH=off`) as a subprocess
and drives it over HTTP with keep-alive threads:

  * N "agents" loop heartbeat / list / claim next / note / get (and finish the task after a few turns);
  * S SSE listeners on /api/stream, B "browsers" polling /api/board and /api/needs-me;
  * a producer tops each board back up to ~100 open tasks, so /api/board keeps seeing ~300 open tasks.

The server subprocess runs through this file (`--serve`), which mounts `POST /__load/<fn>` on the real handler
class: a route that calls core.heartbeat / claim / list_tasks / update on a handler thread, i.e. the path
/api/rpc takes (same pool, same GIL, same access log). Everything else is a real route (/api/note, /api/add,
/api/task, /api/board, /api/needs-me, /api/stream).

Reports client-side latency, server-side latency (the server's own access log), RSS (`ps`), pool statistics,
database connections (SSE streams must not hold one) and claim correctness (no task claimed twice, WIP limit
respected). Timings depend on the machine: with the database on loopback the RTT is ~0. Never run it against a
shared server; it only talks to 127.0.0.1.
"""

import argparse
import collections
import http.client
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

URL_ENV = "KANBAN_LOAD_DATABASE_URL"
BOARDS = ("lt-a", "lt-b", "lt-c")
WIP_BOARD, WIP_LIMIT = "lt-c", 8
OPEN_PER_BOARD = 100
RPC_FNS = ("heartbeat", "claim", "list_tasks", "update")
ACCESS_RE = re.compile(r" access (\w+) (\S+) (\d+) ([\d.]+)ms ")


def serve(port):
    """Child process: the real server plus the load-test-only /__load/<fn> route."""
    from agent_kanban import core as k
    from agent_kanban.server import app as server
    from agent_kanban.storage import db as _db

    fns = {n: getattr(k, n) for n in RPC_FNS}
    orig = server.H._write

    def _write(self, method):
        route = self.path.partition("?")[0]
        if not route.startswith("/__load/"):
            return orig(self, method)
        if not self._admit():
            return
        try:
            args = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if route == "/__load/pool_stats":
                return self._send(200, json.dumps(_db.pool().get_stats()))
            self._send(200, k.dumps(fns[route[len("/__load/") :]](**args)))
        except Exception as e:
            self._send(400, json.dumps({"error": str(e)}))

    server.H._write = _write
    server.main(port)


def pct(xs, p):
    xs = sorted(xs)
    return xs[max(0, math.ceil(p / 100 * len(xs)) - 1)] if xs else float("nan")


class Client:
    """One keep-alive connection; every call is timed and filed under `name`."""

    def __init__(self, port, stats):
        self.port, self.stats, self.conn = port, stats, None

    def call(self, name, method, path, body=None, headers=None):
        h = {"Accept-Encoding": "gzip", **(headers or {})}
        data = None if body is None else json.dumps(body)
        if data is not None:
            h["Content-Type"] = "application/json"
        t0 = time.perf_counter()
        try:
            if self.conn is None:
                self.conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
            self.conn.request(method, path, data, h)
            r = self.conn.getresponse()
            raw = r.read()
            status = r.status
        except (OSError, http.client.HTTPException) as e:
            self.stats.error(name, f"conn:{type(e).__name__} errno={getattr(e, 'errno', None)}")
            self.close()
            return 0, None
        ms = (time.perf_counter() - t0) * 1000
        out = None
        if raw[:2] == b"\x1f\x8b":
            import gzip

            raw = gzip.decompress(raw)
        try:
            out = json.loads(raw) if raw[:1] in (b"{", b"[", b"n") else None
        except ValueError:
            pass
        if status >= 500 or (status >= 400 and not (status == 400 and "WIP limit" in str(out))):
            self.stats.error(name, f"http {status}: {str(out)[:80]}")
        elif status == 400:
            self.stats.count("wip_refused")
        self.stats.lat(name, ms)
        return status, out

    def rpc(self, fn, **args):
        return self.call(fn, "POST", "/__load/" + fn, args)

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None


class Stats:
    def __init__(self):
        self._l = threading.local()
        self._all = []
        self._lock = threading.Lock()

    def _mine(self):
        s = getattr(self._l, "s", None)
        if s is None:
            s = self._l.s = (collections.defaultdict(list), collections.Counter(), collections.Counter())
            with self._lock:
                self._all.append(s)
        return s

    def lat(self, name, ms):
        self._mine()[0][name].append(ms)

    def error(self, name, what):
        self._mine()[1][(name, what)] += 1

    def count(self, what, n=1):
        self._mine()[2][what] += n

    def merged(self):
        lat, err, cnt = collections.defaultdict(list), collections.Counter(), collections.Counter()
        for l_, e_, c_ in self._all:
            for k_, v in l_.items():
                lat[k_] += v
            err.update(e_)
            cnt.update(c_)
        return lat, err, cnt


def rss_kb(pid):
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return int(out) if out else 0


def cpu_secs(pid):
    """Cumulative CPU time of a process (`ps -o time=`: [[hh:]mm:]ss.ff)."""
    out = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    secs = 0.0
    for part in out.split(":") if out else ["0"]:
        secs = secs * 60 + float(part)
    return secs


def table(rows, head):
    lines = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    return "\n".join(lines + ["| " + " | ".join(str(c) for c in r) + " |" for r in rows])


def lat_rows(lat):
    return [
        (n, len(v), f"{pct(v, 50):.1f}", f"{pct(v, 95):.1f}", f"{pct(v, 99):.1f}", f"{max(v):.1f}")
        for n, v in sorted(lat.items())
    ]


LAT_HEAD = ("endpoint", "n", "p50 ms", "p95 ms", "p99 ms", "max ms")


def server_lat(logfile, start, end):
    """Per-route handler time from the server's access log between two byte offsets."""
    with open(logfile, "rb") as f:
        f.seek(start)
        text = f.read(end - start).decode(errors="replace")
    lat = collections.defaultdict(list)
    for m in ACCESS_RE.finditer(text):
        if m.group(2) == "/api/stream":
            continue  # lives until the client leaves
        lat[f"{m.group(1)} {re.sub(r'/[0-9]+$', '/*', m.group(2))}"].append(float(m.group(4)))
    return lat


def calibrate(monitor, pool_max):
    """What the machine looked like: other processes' load inflates every number below."""
    t0 = time.perf_counter()
    sum(i * i for i in range(1_000_000))
    py_ms = (time.perf_counter() - t0) * 1000
    rtts = []
    for _ in range(200):
        t0 = time.perf_counter()
        monitor.c.execute("SELECT 1").fetchone()
        rtts.append((time.perf_counter() - t0) * 1000)
    return {
        "cpus": os.cpu_count(),
        "loadavg": [round(x, 1) for x in os.getloadavg()],
        "python_1M_squares_ms": round(py_ms, 1),
        "db_select1_p50_ms": round(pct(rtts, 50), 2),
        "db_select1_p99_ms": round(pct(rtts, 99), 2),
        "pool_max": pool_max,
    }


# --- workers ---------------------------------------------------------------------------------


def agent(i, ctx):
    name, board, c, held, turns = f"LT{i}", BOARDS[i % len(BOARDS)], Client(ctx.port, ctx.stats), None, 0
    while not ctx.stop.is_set():
        c.rpc("heartbeat", agent=name, task_id=held)
        c.rpc("list_tasks", status="todo", board=board)
        if held is None:
            st, out = c.rpc("claim", agent=name, board=board, lane="worker")
            if st == 200 and out:
                held, turns = out["id"], 0
                with ctx.lock:
                    ctx.claims[held].append(name)
        else:
            c.call("note", "POST", "/api/note", {"id": held, "note": "progress"})
        c.call("get", "GET", f"/api/task/{held or 1}")
        if held is not None:
            turns += 1
            if turns >= 3:
                c.rpc("update", agent=name, task_id=held, status="done")
                held = None
        if ctx.think:
            time.sleep(ctx.think)
    c.close()


def browser(i, ctx):
    c = Client(ctx.port, ctx.stats)
    while not ctx.stop.is_set():
        c.call("browser board *", "GET", "/api/board?board=*")
        c.call("browser needs-me", "GET", "/api/needs-me?board=*")
        ctx.stop.wait(ctx.browser_interval)
    c.close()


class Sse:
    """One /api/stream listener; `events` collects (monotonic time, event name)."""

    def __init__(self, port):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        self.events, self.alive = [], True
        self.conn.request("GET", "/api/stream")
        self.resp = self.conn.getresponse()
        self.status = self.resp.status
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            for line in iter(self.resp.fp.readline, b""):
                if line.startswith(b"event:"):
                    self.events.append((time.perf_counter(), line[6:].strip().decode()))
        except (OSError, ValueError):
            pass
        self.alive = False

    def close(self):
        self.conn.close()


class Monitor(threading.Thread):
    """Samples the database every 100 ms: WIP per lane, open tasks per board, connection counts."""

    def __init__(self, dsn):
        super().__init__(daemon=True)
        import psycopg

        self.c = psycopg.connect(dsn, autocommit=True, application_name="loadtest-monitor")
        self.stop_ev = threading.Event()
        self.open = {b: 0 for b in BOARDS}
        self.max_wip = collections.Counter()
        self.max_conns = collections.Counter()

    def conns(self):
        rows = self.c.execute(
            "SELECT application_name, count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND application_name <> 'loadtest-monitor' GROUP BY 1"
        ).fetchall()
        return {a or "pool": n for a, n in rows}

    def run(self):
        while not self.stop_ev.wait(0.1):
            for b, n in self.c.execute(
                "SELECT board, count(*) FROM tasks WHERE status NOT IN ('done','cancelled') GROUP BY 1"
            ).fetchall():
                self.open[b] = n
            for b, lane, n in self.c.execute(
                "SELECT board, lane, count(*) FROM tasks WHERE status IN ('claimed','in_progress') GROUP BY 1,2"
            ).fetchall():
                self.max_wip[(b, lane)] = max(self.max_wip[(b, lane)], n)
            for a, n in self.conns().items():
                self.max_conns[a] = max(self.max_conns[a], n)

    def one(self, sql):
        return self.c.execute(sql).fetchall()


def producer(ctx):
    c, n = Client(ctx.port, ctx.stats), 0
    while not ctx.stop.wait(0.25):
        for b in BOARDS:
            for _ in range(max(0, OPEN_PER_BOARD - ctx.monitor.open[b])):
                n += 1
                c.call("producer add", "POST", "/api/add", {"title": f"filler {n}", "board": b, "lane": "worker"})
    c.close()


# --- main ------------------------------------------------------------------------------------


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--duration", type=float, default=60)
    ap.add_argument("--agents", type=int, default=50)
    ap.add_argument("--sse", type=int, default=10)
    ap.add_argument("--browsers", type=int, default=5)
    ap.add_argument("--pool-max", type=int, default=5, help="KANBAN_DB_POOL_MAX of the server (dev server: 5)")
    ap.add_argument("--think-ms", type=float, default=0, help="pause per agent turn; 0 = saturate")
    ap.add_argument("--browser-interval", type=float, default=0.5)
    ap.add_argument("--port", type=int, default=18770)
    ap.add_argument("--json", help="also write the raw results here")
    ap.add_argument("--serve", type=int, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.serve:
        return serve(a.serve)
    if a.port == 8765:
        sys.exit("refusing: 8765 is the real board's port")
    base = os.environ.get(URL_ENV)
    if not base:
        sys.exit(f"refusing: {URL_ENV} is not set")
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    info = conninfo_to_dict(base)
    host = info.get("hostaddr") or info.get("host") or ""
    if not (host == "localhost" or host.startswith("127.") or host == "::1" or host.startswith("/")):
        sys.exit(f"refusing: database host {host!r} is not loopback")
    schema = f"lt_{secrets.token_hex(4)}"
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
    dsn = make_conninfo(base, options=f"-c search_path={schema}")
    home = tempfile.mkdtemp(prefix="ak_load_")
    logfile = os.path.join(home, "server.log")
    env = {
        **os.environ,
        "KANBAN_DATABASE_URL": dsn,
        "KANBAN_AUTH": "off",
        "KANBAN_HOME": home,
        "KANBAN_DB_POOL_MAX": str(a.pool_max),
        "KANBAN_BOARD": "lt-a",
    }
    proc = monitor = None
    sses = []
    res = {}
    try:
        # seed through the core API in this process, then drop its pool so only the server's remain
        os.environ.update(env)
        from agent_kanban import core as k
        from agent_kanban.core import boards
        from agent_kanban.storage import db as _db

        for b in BOARDS:
            for j in range(OPEN_PER_BOARD):
                k.add_task(f"seed {b} {j}", board=b, priority=1 + j % 3)
        boards.set_wip(WIP_BOARD, "worker", WIP_LIMIT)
        _db.close_pool()

        t0 = time.perf_counter()
        log = open(logfile, "wb")
        proc = subprocess.Popen([sys.executable, __file__, "--serve", str(a.port)], env=env, stdout=log, stderr=log)
        probe = Client(a.port, Stats())
        while probe.call("readyz", "GET", "/readyz")[0] != 200:
            if proc.poll() is not None or time.perf_counter() - t0 > 30:
                sys.exit("server did not become ready; see " + logfile)
            time.sleep(0.05)
        res["startup_s"] = round(time.perf_counter() - t0, 2)
        time.sleep(3)
        res["rss_idle_mb"] = round(rss_kb(proc.pid) / 1024, 1)
        stats = Stats()
        ctx = argparse.Namespace(
            port=a.port, stats=stats, stop=threading.Event(), lock=threading.Lock(), claims=collections.defaultdict(list),
            think=a.think_ms / 1000, browser_interval=a.browser_interval,
        )  # fmt: skip
        monitor = ctx.monitor = Monitor(dsn)
        base_conns = monitor.conns()
        res["machine"] = calibrate(monitor, a.pool_max)

        # 1. quiescent latency with ~300 open tasks
        c = Client(a.port, Stats())
        qstats, q0 = c.stats, os.path.getsize(logfile)
        for _ in range(200):
            c.call("GET /api/board?board=*", "GET", "/api/board?board=*")
        for _ in range(100):
            c.call("GET /api/board?board=lt-a", "GET", "/api/board?board=lt-a")
            c.call("GET /api/needs-me?board=*", "GET", "/api/needs-me?board=*")
            c.call("GET /api/task/1", "GET", "/api/task/1")
            c.rpc("heartbeat", agent="LTQ")
        res["rss_warm_mb"] = round(rss_kb(proc.pid) / 1024, 1)
        quiet = {n: list(v) for n, v in qstats.merged()[0].items()}
        qserver = server_lat(logfile, q0, os.path.getsize(logfile))

        # 2. SSE: connections held, delivery latency
        sses = [Sse(a.port) for _ in range(a.sse)]
        time.sleep(2)
        res["conns_before_sse"], res["conns_with_sse"] = base_conns, monitor.conns()
        res["sse_status"] = sorted({s.status for s in sses})
        marks = [len(s.events) for s in sses]
        t_note = time.perf_counter()
        c.call("note", "POST", "/api/note", {"id": 1, "note": "sse probe"})
        time.sleep(1.5)
        res["sse_delivery_ms"] = [
            round((next(t for t, _ in s.events[m:]) - t_note) * 1000, 1) if len(s.events) > m else None
            for s, m in zip(sses, marks)
        ]

        # 3. load
        log_start, cpu0, gen0 = os.path.getsize(logfile), cpu_secs(proc.pid), sum(os.times()[:2])
        monitor.start()
        rss_peak, rss_stop = [0], threading.Event()

        def sample_rss():
            while not rss_stop.wait(1):
                rss_peak[0] = max(rss_peak[0], rss_kb(proc.pid))

        threads = [threading.Thread(target=sample_rss, daemon=True), threading.Thread(target=producer, args=(ctx,))]
        threads += [threading.Thread(target=agent, args=(i, ctx)) for i in range(a.agents)]
        threads += [threading.Thread(target=browser, args=(i, ctx)) for i in range(a.browsers)]
        t_load = time.perf_counter()
        for t in threads:
            t.start()
        time.sleep(a.duration)
        ctx.stop.set()
        for t in threads[1:]:
            t.join(90)
        elapsed = time.perf_counter() - t_load
        res["server_cpu_cores"] = round((cpu_secs(proc.pid) - cpu0) / elapsed, 2)
        res["loadgen_cpu_cores"] = round((sum(os.times()[:2]) - gen0) / elapsed, 2)
        log_end = os.path.getsize(logfile)
        rss_stop.set()
        monitor.stop_ev.set()
        monitor.join(5)
        res["rss_peak_mb"] = round(rss_peak[0] / 1024, 1)
        time.sleep(3)
        res["rss_after_mb"] = round(rss_kb(proc.pid) / 1024, 1)
        res["sse_alive"] = sum(s.alive for s in sses)
        res["sse_events_per_listener"] = [len(s.events) - m for s, m in zip(sses, marks)]
        res["pool_stats"] = c.call("pool_stats", "POST", "/__load/pool_stats", {})[1]

        lat, err, cnt = stats.merged()
        total = sum(len(v) for v in lat.values())
        slat = server_lat(logfile, log_start, log_end)
        dup = [t for t, who in ctx.claims.items() if len(who) > 1]
        db_dup = monitor.one("SELECT task_id FROM events WHERE kind='claimed' GROUP BY 1 HAVING count(*) > 1")
        res.update(
            requests=total, rps=round(total / elapsed), claims=sum(len(v) for v in ctx.claims.values()),
            double_claimed_client=dup, double_claimed_db=[r[0] for r in db_dup], wip_refused=cnt["wip_refused"],
            errors={f"{n}: {w}": v for (n, w), v in err.items()}, max_conns=dict(monitor.max_conns),
            max_wip={f"{b}/{ln}": n for (b, ln), n in monitor.max_wip.items()},
            open_tasks=sum(monitor.open.values()),
        )  # fmt: skip
        print(f"\n## loadtest: {a.agents} agents, {a.sse} SSE, {a.browsers} browsers, {elapsed:.0f}s, pool_max={a.pool_max}, "
              f"think={a.think_ms:g}ms\n")  # fmt: skip
        print("### quiescent, client-side (ms)\n" + table(lat_rows(quiet), LAT_HEAD))
        print("\n### quiescent, server-side (access log, ms)\n" + table(lat_rows(qserver), LAT_HEAD))
        print("\n### under load, client-side (ms)\n" + table(lat_rows(lat), LAT_HEAD))
        print("\n### under load, server-side (access log, ms)\n" + table(lat_rows(slat), LAT_HEAD))
        print("\n### other\n```\n" + json.dumps(res, indent=1, default=str) + "\n```")
        if a.json:
            Path(a.json).write_text(
                json.dumps({"result": res, "client": lat, "quiet": quiet, "server": slat}, default=str)
            )
    finally:
        for s in sses:
            s.close()
        if monitor is not None:
            monitor.stop_ev.set()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


if __name__ == "__main__":
    main()

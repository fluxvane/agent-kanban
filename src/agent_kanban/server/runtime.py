"""Server runtime: logging, SSE fan-out over LISTEN/NOTIFY, leader election, readiness.

One process = one `ThreadingHTTPServer` (server/app.py) plus these pieces, all stdlib + psycopg:

- `log()` / `access()`: one line per record on stdout (JSON when `LOG_FORMAT=json`). Never given
  headers, cookies, bodies or query strings by the callers.
- `Hub` + `Listener`: migration v12 puts an AFTER INSERT trigger on `events` that calls
  `pg_notify('kanban_events', ...)`. ONE dedicated connection and ONE thread per process LISTENs and
  feeds the in-process `Hub`; every SSE stream is a `Subscription` on it, so a stream holds NO pool
  connection and the per-stream `MAX(events.id)` polling is gone. After a reconnect the hub publishes
  one catch-up `changed` so clients refetch whatever they missed.
- `Leader` + `JobRunner`: background loops (reaper, gc, mr-sync, notify, merge poller) run in exactly
  one process of a deployment: the holder of a session-level `pg_try_advisory_lock`. The lock is
  released by Postgres when the holder's dedicated connection drops; leadership is re-verified every
  tick, followers retry every ~15 s.
- `ready()`: the `/readyz` database probe (2 s budget, single flight).
- `as_system()`: run a block as the SYSTEM principal (see authz.py when it exists).

Connections per process: pool (`KANBAN_DB_POOL_MAX`) + 1 LISTEN + 1 leader lock.
"""

import json
import os
import re
import secrets
import sys
import threading
import time
from contextlib import contextmanager

from agent_kanban import config
from agent_kanban.server import sentry_init
from agent_kanban.storage import db as _db

NOTIFY_CHANNEL = "kanban_events"
# Event kinds that only refresh an agent's presence/lease (SSE 'presence', not 'changed').
PRESENCE_KINDS = frozenset({"heartbeat"})
PRESENCE_MIN_INTERVAL_SECS = 1.0  # at most one 'presence' event per stream per second

LEADER_KEY = 0x616B_6C64  # first int of pg_try_advisory_lock(int, int); the second is hashtext(current_schema())
LEADER_RETRY_SECS = 15.0
LEADER_VERIFY_SECS = 1.0


# --- logging ---------------------------------------------------------------------------------

_log_lock = threading.Lock()
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_RID_OK = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def json_logs():
    return os.environ.get("LOG_FORMAT", "").strip().lower() == "json"


def _clean(v, limit=300):
    return _CONTROL.sub("?", str(v))[:limit]


def _write_line(line):
    with _log_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def _ts():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _text_line(msg, level, fields):
    return f"{_ts()} {level} {_clean(msg)}" + "".join(f" {k}={_clean(v)}" for k, v in fields.items())


def log(msg, level="info", **fields):
    """One log line on stdout. Callers must not pass secrets, headers, cookies, bodies or queries.
    The line is also mirrored to Sentry Logs when sentry_init is active (no-op otherwise)."""
    if json_logs():
        _write_line(json.dumps({"ts": _ts(), "level": level, "msg": msg, **fields}, default=str))
    else:
        _write_line(_text_line(msg, level, fields))
    sentry_init.forward(level, msg, **fields)


def job_log(msg, level="error", **fields):
    """log() for a background job. Without JSON logs (a local server) the line also goes to `<home>/web.log`, where
    it has always been, unless stdout already is that file, as in the installed service."""
    log(msg, level=level, **fields)
    if json_logs():
        return
    path = os.path.join(config.home(), "web.log")
    try:
        os.makedirs(config.home(), exist_ok=True)
        with open(path, "a") as f:
            if not _stdout_is(f):
                f.write(_text_line(msg, level, fields) + "\n")
    except OSError:
        pass


def _stdout_is(f):
    try:
        return os.path.sameopenfile(sys.stdout.fileno(), f.fileno())
    except (AttributeError, OSError, ValueError):  # no stdout, or not a real file
        return False


def access(method, path, status, ms, rid):
    """The access-log line: method, path WITHOUT query string, status, duration, request id."""
    path = path.partition("?")[0]
    if json_logs():
        _write_line(
            json.dumps(
                {
                    "ts": _ts(),
                    "level": "info",
                    "msg": "access",
                    "method": method,
                    "path": _clean(path, 200),
                    "status": status,
                    "ms": round(ms, 1),
                    "rid": rid,
                }
            )
        )
    else:
        _write_line(f"{_ts()} access {_clean(method, 16)} {_clean(path, 200)} {status} {ms:.1f}ms rid={rid}")
    # Per-request lines ship only when SENTRY_LOGS_LEVEL=debug: they are one per request.
    sentry_init.forward("debug", "access", method=method, path=path, status=status, ms=round(ms, 1), rid=rid)


def new_request_id(incoming=None):
    """A client-supplied X-Request-Id when it is short and plain, else a fresh random one."""
    if incoming and _RID_OK.match(incoming):
        return incoming
    return secrets.token_hex(8)


@contextmanager
def as_system():
    """Run the block as the SYSTEM principal (hosted mode denies an unset principal, so every
    background loop and webhook wraps its work in this)."""
    from agent_kanban.auth import authz

    with authz.use(authz.system()):
        yield


# --- SSE hub ---------------------------------------------------------------------------------


class Subscription:
    """One SSE stream's mailbox. Holds only "what is pending" (coalesced), never a queue of events:
    a burst of N events is one 'changed'. 'changed' wins over 'presence'; a lone 'presence' is
    held back so it is emitted at most once per PRESENCE_MIN_INTERVAL_SECS."""

    def __init__(self, hub, allowed_boards):
        self._hub = hub
        self.allowed = None if allowed_boards is None else frozenset(allowed_boards)
        self._cond = threading.Condition()
        self._changed = None  # seq of the newest pending board-relevant event
        self._presence = None
        self._closed = False
        self._last_presence = None

    def wants(self, board):
        return self.allowed is None or (board is not None and board in self.allowed)

    def offer(self, seq, kind):
        with self._cond:
            if kind in PRESENCE_KINDS:
                self._presence = seq
            else:
                self._changed = seq
            self._cond.notify_all()

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def _poll_locked(self, now):
        if self._closed:
            return ("closed", 0)
        if self._changed is not None:
            seq, self._changed, self._presence = self._changed, None, None  # a refetch covers presence too
            self._last_presence = now
            return ("changed", seq)
        if self._presence is not None and (
            self._last_presence is None or now - self._last_presence >= PRESENCE_MIN_INTERVAL_SECS
        ):
            seq, self._presence = self._presence, None
            self._last_presence = now
            return ("presence", seq)
        return None

    def poll(self, now=None):
        """Non-blocking: ('changed'|'presence'|'closed', seq) or None."""
        with self._cond:
            return self._poll_locked(self._hub.clock() if now is None else now)

    def next_event(self, timeout):
        """Block up to `timeout` seconds for the next event; None on timeout."""
        end = self._hub.clock() + timeout
        with self._cond:
            while True:
                now = self._hub.clock()
                ev = self._poll_locked(now)
                if ev is not None:
                    return ev
                wait = end - now
                if wait <= 0:
                    return None
                if self._presence is not None and self._last_presence is not None:
                    wait = min(wait, max(0.001, PRESENCE_MIN_INTERVAL_SECS - (now - self._last_presence)))
                self._cond.wait(wait)


class Hub:
    """In-process fan-out of NOTIFY payloads to SSE subscriptions."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self._subs = set()
        self._closed = False

    def subscribe(self, allowed_boards=None):
        """`allowed_boards`: the visible-board set computed once at connect (None = all boards)."""
        sub = Subscription(self, allowed_boards)
        with self._lock:
            if self._closed:
                sub.close()
            else:
                self._subs.add(sub)
        return sub

    def unsubscribe(self, sub):
        with self._lock:
            self._subs.discard(sub)

    def publish(self, seq, board, kind):
        """One event row. A restricted subscription never sees events of other boards, nor events
        whose board is unknown (fail closed)."""
        with self._lock:
            subs = list(self._subs)
        for s in subs:
            if s.wants(board):
                s.offer(seq, kind)

    def publish_resync(self, seq=0):
        """Something may have been missed (listener reconnected): every stream gets a 'changed'."""
        with self._lock:
            subs = list(self._subs)
        for s in subs:
            s.offer(seq, "resync")

    def close(self):
        with self._lock:
            self._closed = True
            subs = list(self._subs)
            self._subs.clear()
        for s in subs:
            s.close()


def _dedicated_connect(application_name):
    """A fresh autocommit connection outside the pool (the LISTEN and leader connections)."""
    import psycopg
    from psycopg.conninfo import make_conninfo

    return psycopg.connect(
        make_conninfo(
            _db.url(),
            application_name=application_name,
            connect_timeout=10,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
        ),
        autocommit=True,
    )


class Listener:
    """The single LISTEN connection of a process, with reconnect + backoff."""

    BACKOFF_INITIAL_SECS = 0.5
    BACKOFF_MAX_SECS = 30.0
    KEEPALIVE_SECS = 30.0
    POLL_SECS = 0.2  # how often the LISTEN loop looks at the stop flag (bounds shutdown latency)

    def __init__(self, hub):
        self.hub = hub
        self.backend_pid = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = None
        self._start_lock = threading.Lock()

    def start(self):
        with self._start_lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="kanban-listen", daemon=True)
                self._thread.start()

    def wait_ready(self, timeout):
        return self._ready.wait(timeout)

    def stop(self, timeout=3.0):
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout)

    def _run(self):
        delay = self.BACKOFF_INITIAL_SECS
        connected_before = failed = False
        while not self._stop.is_set():
            conn = None
            try:
                _db.pool()  # schema present (the trigger exists) before we listen
                conn = _dedicated_connect("agent-kanban-listen")
                schema = conn.execute("SELECT current_schema()").fetchone()[0]
                conn.execute(f"LISTEN {NOTIFY_CHANNEL}")
                self.backend_pid = conn.info.backend_pid
                self._ready.set()
                if connected_before or failed:
                    self.hub.publish_resync()
                    log("listener reconnected, clients resynced")
                connected_before, failed, delay = True, False, self.BACKOFF_INITIAL_SECS
                self._listen(conn, schema)
            except Exception as e:
                if not self._stop.is_set():
                    log("listener disconnected", level="warn", error=type(e).__name__)
            finally:
                self._ready.clear()
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            if self._stop.is_set():
                break
            failed = True
            self._stop.wait(delay)
            delay = min(delay * 2, self.BACKOFF_MAX_SECS)

    def _listen(self, conn, schema):
        last_ok = time.monotonic()
        while not self._stop.is_set():
            for n in conn.notifies(timeout=self.POLL_SECS):
                self._dispatch(n.payload, schema)
                if self._stop.is_set():
                    return
            if time.monotonic() - last_ok >= self.KEEPALIVE_SECS:
                conn.execute("SELECT 1")  # raises on a dead connection -> reconnect
                last_ok = time.monotonic()

    def _dispatch(self, payload, schema):
        try:
            d = json.loads(payload)
            if d.get("s") != schema:  # NOTIFY channels are per database, not per schema
                return
            self.hub.publish(int(d["seq"]), d.get("board"), str(d.get("kind") or ""))
        except (ValueError, KeyError, TypeError, AttributeError):
            return


# --- leader election -------------------------------------------------------------------------

_HELD_SQL = (
    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND granted AND pid = pg_backend_pid() "
    "AND classid = %s::oid AND objid = hashtext(current_schema())::oid AND objsubid = 2)"
)


class Leader:
    """Session-level advisory lock on a dedicated connection. `check()` is cheap and thread-safe:
    the holder re-verifies (at most every `verify_secs`), a follower retries at most every
    `retry_secs`. Closing (or losing) the connection releases the lock, so leadership moves."""

    def __init__(self, key=LEADER_KEY, retry_secs=LEADER_RETRY_SECS, verify_secs=LEADER_VERIFY_SECS):
        self.key = key
        self.retry_secs = retry_secs
        self.verify_secs = verify_secs
        self._lock = threading.Lock()
        self._conn = None
        self._verified = 0.0
        self._attempted = None

    def is_leader(self):
        return self._conn is not None

    def check(self):
        """True iff this process holds the lock right now (re-verified, or freshly acquired)."""
        with self._lock:
            now = time.monotonic()
            if self._conn is not None:
                if now - self._verified < self.verify_secs:
                    return True
                try:
                    held = self._conn.execute(_HELD_SQL, (self.key,)).fetchone()[0]
                except Exception:
                    held = False
                if held:
                    self._verified = now
                    return True
                self._drop()
                self._attempted = now
                log("leadership lost", level="warn")
                return False
            if self._attempted is not None and now - self._attempted < self.retry_secs:
                return False
            self._attempted = now
            conn = None
            try:
                conn = _dedicated_connect("agent-kanban-leader")
                got = conn.execute("SELECT pg_try_advisory_lock(%s, hashtext(current_schema()))", (self.key,))
                if got.fetchone()[0]:
                    self._conn, self._verified = conn, now
                    conn = None
                    log("leadership acquired")
                    return True
            except Exception as e:
                log("leader election failed", level="warn", error=type(e).__name__)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            return False

    def _drop(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def close(self):
        with self._lock:
            self._drop()
            self._attempted = None


_active = {"leader": None}


def is_leader():
    """True iff this process currently runs the background loops."""
    leader = _active["leader"]
    return leader is not None and leader.is_leader()


class Job:
    """A leader-only background loop body. `interval`/`enabled` are callables so config changes apply."""

    def __init__(self, name, fn, interval, enabled=None):
        self.name = name
        self.fn = fn
        self.interval = interval if callable(interval) else (lambda: interval)
        self.enabled = enabled or (lambda: True)


class JobRunner:
    """One thread per job; each pass runs only while `leader.check()` says we hold the lock."""

    def __init__(self, leader, jobs):
        self.leader = leader
        self.jobs = jobs
        self._stop = threading.Event()
        self._threads = []

    def start(self):
        _active["leader"] = self.leader
        for job in self.jobs:
            t = threading.Thread(target=self._loop, args=(job,), name=f"kanban-{job.name}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self, timeout=3.0):
        """Stop the loops (a pass already running is waited for at most `timeout` seconds in total)."""
        self._stop.set()
        deadline = time.monotonic() + timeout
        for t in self._threads:
            t.join(max(0.0, deadline - time.monotonic()))
        self.leader.close()
        if _active["leader"] is self.leader:
            _active["leader"] = None

    def _loop(self, job):
        next_due = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now < next_due:
                self._stop.wait(next_due - now)
                continue
            try:
                interval = max(0.05, float(job.interval()))
                if not job.enabled():
                    next_due = now + interval
                elif self.leader.check():
                    self._run(job)
                    next_due = time.monotonic() + interval
                else:
                    next_due = now + min(interval, self.leader.retry_secs)
            except Exception as e:
                from agent_kanban.server.sentry_init import capture

                capture(e)
                log(f"job {job.name} failed", level="error", error=type(e).__name__)
                next_due = time.monotonic() + 5

    def _run(self, job):
        try:
            with as_system():
                job.fn()
        except Exception as e:
            from agent_kanban.server.sentry_init import capture

            capture(e)
            log(f"job {job.name} failed", level="error", error=type(e).__name__, detail=str(e)[:200])


# --- readiness -------------------------------------------------------------------------------

READY_TIMEOUT_SECS = 2.0
_ready_state = {"thread": None, "box": None}
_ready_lock = threading.Lock()


def _probe(box):
    try:
        p = _db.pool()
        conn = p.getconn(timeout=READY_TIMEOUT_SECS)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            p.putconn(conn)
        box["ok"] = True
    except Exception:
        box["ok"] = False


def ready(timeout=READY_TIMEOUT_SECS):
    """(ok, reason): can we run `SELECT 1` through the pool within `timeout`? Single flight: while a
    slow probe is still running, further calls fail fast instead of piling up threads. The reason is
    generic on purpose: never connection details."""
    with _ready_lock:
        t = _ready_state["thread"]
        if t is not None and t.is_alive():
            return False, "database timeout"
        box = {}
        t = threading.Thread(target=_probe, args=(box,), name="kanban-readyz", daemon=True)
        _ready_state["thread"], _ready_state["box"] = t, box
        t.start()
    t.join(timeout)
    if t.is_alive():
        return False, "database timeout"
    return (True, "") if box.get("ok") else (False, "database unavailable")

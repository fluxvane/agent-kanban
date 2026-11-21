"""Shared test helpers: per-test Postgres schemas, MCP and web clients.

Tests run against a real PostgreSQL named by KANBAN_TEST_DATABASE_URL (a LOCAL server: the
suite issues thousands of statements, so never point it at a remote/shared one). Every test
gets its own schema (`CREATE SCHEMA t_<rand>`), selected on every connection of the app's
pool through the libpq `options` parameter, and dropped on teardown. The URL is exported
as KANBAN_DATABASE_URL, so CLI/MCP subprocesses spawned by a test use the same schema.

Compat tests must never touch module globals directly — they go through
TempDBTestCase (which owns the KANBAN_DATABASE_URL/KANBAN_HOME/KANBAN_BOARD env vars)
and use `self.dbpath` (the per-test connection string; the name is historical).

Without KANBAN_TEST_DATABASE_URL every DB test is *skipped* with a loud message; when CI is
set (CI=true) a missing URL is a hard failure instead, so CI can never silently pass.
"""

import atexit
import http.client
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_kanban import core
from agent_kanban.server.app import make_server
from agent_kanban.storage import db

FIXTURES = Path(__file__).parent / "fixtures"

TEST_URL_ENV = "KANBAN_TEST_DATABASE_URL"
_SKIP_MESSAGE = (
    f"{TEST_URL_ENV} is not set: DB tests are SKIPPED, nothing was verified. Start a local Postgres, e.g. "
    "`docker run -d --name ak-test-pg -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=ak_test -p 55432:5432 postgres:17-alpine` "
    f"and export {TEST_URL_ENV}=postgresql://postgres:pw@127.0.0.1:55432/ak_test"
)

# Upper bound for waiting on another thread/process whose answer we always wait for
# (an HTTP response, a stream event). It only turns a deadlock into a failure: no
# test may depend on the answer arriving within it, because CI runners have been
# seen to starve server threads for 30s+.
HANG_GUARD_SECS = 120

_admin = {"conn": None}
_admin_lock = threading.Lock()


def test_database_url():
    """The base URL for tests, or None when unset."""
    return os.environ.get(TEST_URL_ENV) or None


def _admin_conn():
    """One autocommit connection (shared by the whole run) for CREATE/DROP SCHEMA."""
    import psycopg

    with _admin_lock:
        c = _admin["conn"]
        if c is None or c.closed:
            c = _admin["conn"] = psycopg.connect(test_database_url(), autocommit=True)
        return c


@atexit.register
def _close_admin():
    c = _admin["conn"]
    if c is not None and not c.closed:
        c.close()


def create_schema(prefix="t"):
    """Create a fresh empty schema and return (schema name, connection string selecting it)."""
    from psycopg.conninfo import make_conninfo

    name = f"{prefix}_{secrets.token_hex(6)}"
    _admin_conn().execute(f'CREATE SCHEMA "{name}"')
    return name, make_conninfo(test_database_url(), options=f"-c search_path={name}")


def drop_schema(name):
    _admin_conn().execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


class FakeClock:
    """Controllable stand-in for core._now/db._now: time moves only when the
    test calls advance(). Tests that need a lease or pause deadline to pass
    must use this instead of sleeping, otherwise a stalled CI runner can push
    the clock across (or past) a deadline between two back-to-back calls."""

    def __init__(self, start=None):
        self.t = float(time.time() if start is None else start)

    def __call__(self):
        return self.t

    def advance(self, secs):
        self.t += secs


class TempDBTestCase(unittest.TestCase):
    """Points agent_kanban at a fresh Postgres schema (and a temp KANBAN_HOME) for one test."""

    def setUp(self):
        if not test_database_url():
            if os.environ.get("CI"):
                self.fail(f"{TEST_URL_ENV} must be set in CI (see tests/helpers.py)")
            self.skipTest(_SKIP_MESSAGE)
        self._tmpdir = tempfile.mkdtemp(prefix="ak_test_")
        self.schema, self.dbpath = create_schema()
        self._old_env = {v: os.environ.get(v) for v in ("KANBAN_DATABASE_URL", "KANBAN_HOME", "KANBAN_BOARD")}
        os.environ["KANBAN_DATABASE_URL"] = self.dbpath
        os.environ["KANBAN_HOME"] = os.path.join(self._tmpdir, "home")
        os.environ["KANBAN_BOARD"] = "default"
        # Lazy reaping is exercised at full strength by default (every core call checks);
        # the throttle itself is tested in test_reap_throttle.
        patcher = mock.patch.object(core, "REAP_THROTTLE_SECS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        core._reap_state["at"] = None

    def fake_clock(self, start=None):
        """Freeze core/db time (default: now) and return the clock; cleaned up with the test."""
        clock = FakeClock(start)
        for mod in (core, db):
            patcher = mock.patch.object(mod, "_now", clock)
            patcher.start()
            self.addCleanup(patcher.stop)
        return clock

    def tearDown(self):
        for var, old in self._old_env.items():
            if old is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = old
        db.close_pool()
        drop_schema(self.schema)
        shutil.rmtree(self._tmpdir, ignore_errors=True)


class McpToolError(Exception):
    """A tools/call result that came back with isError=True."""


class McpClient:
    """Drives `python -m agent_kanban mcp` over stdio, one JSON-RPC message per line."""

    def __init__(self, db):
        self._next_id = 0
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "agent_kanban", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": str(db)},
        )

    def __enter__(self):
        return self

    def request(self, method, params=None):
        self._next_id += 1
        msg = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise AssertionError(f"no response; stderr={self.proc.stderr.read()}")
        return json.loads(line)

    def tool(self, name, **args):
        res = self.request("tools/call", {"name": name, "arguments": args})
        result = res["result"]
        text = result["content"][0]["text"]
        if result.get("isError"):
            raise McpToolError(text)
        return json.loads(text)

    def __exit__(self, *exc):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=HANG_GUARD_SECS)
        finally:
            self.proc.stdout.close()
            self.proc.stderr.close()
        return False


class WebServer:
    """Runs the kanban web handler on an OS-assigned localhost port (port 0)."""

    def __init__(self, host="127.0.0.1", allow_hosts=None, **server_kwargs):
        self.server = make_server(0, host=host, allow_hosts=allow_hosts, **server_kwargs)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def request(self, method, path, body=None, headers=None, host=None):
        """Send one request. Returns (status, headers_dict, parsed_body).

        `host` overrides the Host header (default 127.0.0.1:<port>) so tests can
        send forged hosts. Dict bodies are JSON-encoded; str/bytes go verbatim.
        """
        headers = dict(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=HANG_GUARD_SECS)
        try:
            conn.putrequest(method, path, skip_host=True)
            conn.putheader("Host", host or f"127.0.0.1:{self.port}")
            data = None
            if isinstance(body, dict):
                data = json.dumps(body).encode()
                headers.setdefault("Content-Type", "application/json")
            elif isinstance(body, str):
                data = body.encode()
            elif body is not None:
                data = body
            if data is not None and "Content-Length" not in headers:
                headers["Content-Length"] = str(len(data))
            for name, value in headers.items():
                conn.putheader(name, value)
            conn.endheaders(data)
            res = conn.getresponse()
            raw = res.read()
            ctype = res.getheader("Content-Type") or ""
            parsed = json.loads(raw) if ctype.startswith("application/json") else raw
            return res.status, dict(res.getheaders()), parsed
        finally:
            conn.close()

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        return False

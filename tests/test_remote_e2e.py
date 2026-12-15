"""the remote surface end to end against the real web server on port 0 with KANBAN_AUTH=required:
POST /api/rpc (whitelist, roles), RemoteCore, the CLI and MCP stdio proxy without psycopg, POST /mcp,
the hooks, login/logout, the token routes and the brute-force limiter."""

import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import psycopg.errors

from agent_kanban import core as k
from agent_kanban.auth import authlimit, authz, tokens
from agent_kanban.client import hooks, remote, worktree
from agent_kanban.core import boards
from agent_kanban.server import rpc
from agent_kanban.storage import db
from tests.authz_helpers import AuthzCase
from tests.helpers import HANG_GUARD_SECS, TempDBTestCase, WebServer, create_schema, drop_schema

# A child process that behaves like a machine WITHOUT the database driver: importing psycopg fails.
NO_PSYCOPG = (
    "import sys; sys.modules['psycopg']=None; sys.modules['psycopg_pool']=None; "
    "from agent_kanban.client.cli import main; main(sys.argv[1:])"
)
DB_VARS = ("KANBAN_DATABASE_URL", "KANBAN_TEST_DATABASE_URL", "KANBAN_URL", "KANBAN_TOKEN", "KANBAN_AUTH")


def remote_env(url, token, home, board="alpha", **extra):
    env = {k_: v for k_, v in os.environ.items() if k_ not in DB_VARS}
    env.update(KANBAN_HOME=home, KANBAN_BOARD=board, **extra)
    if url:
        env["KANBAN_URL"] = url
    if token:
        env["KANBAN_TOKEN"] = token
    return env


class KeepAliveServer:
    """A tiny HTTP/1.1 server that answers one request per connection and then drops it."""

    def __init__(self):
        import http.server
        import threading

        outer = self
        self.connections, self.requests, self.always_drop = 0, 0, False

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                outer.connections += 1

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if outer.always_drop:
                    self.close_connection = True
                    return
                outer.requests += 1
                body = json.dumps({"n": outer.requests}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                # keep-alive was promised; the connection dies anyway. close_connection: a next request the client
                # managed to send before the shutdown is never read, so it is never executed (a race otherwise)
                self.close_connection = True
                self.connection.shutdown(2)

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class RemoteCase(AuthzCase):
    def setUp(self):
        super().setUp()
        self.web = WebServer()
        self.web.__enter__()
        self.addCleanup(self.web.__exit__, None, None, None)
        self.url = f"http://127.0.0.1:{self.web.port}"
        raw_v, _ = tokens.create(self.users["viewer"]["id"], "v", role="worker")
        raw_x, _ = tokens.create(self.users["outsider"]["id"], "x", role="worker")
        self.bearers.update(vtoken=raw_v, xtoken=raw_x)
        self.home = tempfile.mkdtemp(prefix="ak_home_")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.home, ignore_errors=True))

    def rpc(self, who, fn, *args, board="alpha", **kwargs):
        headers = {"Authorization": f"Bearer {self.bearers[who]}"} if who in self.bearers else {}
        body = {"fn": fn, "args": list(args), "kwargs": kwargs}
        if board:
            body["board"] = board
        status, _, out = self.web.request("POST", "/api/rpc", body=body, headers=headers)
        return status, out

    def rc(self, who="wtoken"):
        rc = remote.RemoteCore(self.url, self.bearers[who])
        self.addCleanup(rc.close)
        return rc

    def cli(self, *args, who="wtoken", stdin=None, env=None, board="alpha"):
        e = env if env is not None else remote_env(self.url, self.bearers.get(who), self.home, board)
        return subprocess.run(
            [sys.executable, "-c", NO_PSYCOPG, *args],
            input=stdin,
            capture_output=True,
            text=True,
            env=e,
            timeout=HANG_GUARD_SECS,
        )


class TestRpc(RemoteCase):
    def test_worker_token_happy_path_over_every_task_category(self):
        s, t = self.rpc("wtoken", "add_task", "via rpc", "desc")
        self.assertEqual(s, 200, t)
        tid = t["id"]
        s, c = self.rpc("wtoken", "claim", "W1", tid)
        self.assertEqual((s, c["assignee"]), (200, "W1"), c)
        self.assertEqual(self.rpc("wtoken", "heartbeat", "W1", tid, note="n")[0], 200)
        self.assertEqual(self.rpc("wtoken", "add_event", tid, "W1", "note", "hello")[0], 200)
        self.assertEqual(self.rpc("wtoken", "update", tid, "W1", note="progress")[0], 200)
        t2 = self.rpc("wtoken", "add_task", "to pause")[1]["id"]
        self.assertEqual(self.rpc("wtoken", "claim", "W2", t2)[0], 200)
        self.assertEqual(self.rpc("wtoken", "pause", t2, "W2", "+30m")[0], 200)
        s, got = self.rpc("wtoken", "get_task", tid)
        self.assertEqual((s, got["title"]), (200, "via rpc"))
        self.assertIn(tid, [r["id"] for r in self.rpc("wtoken", "list_tasks", None, None, None, True)[1]])
        self.assertEqual(self.rpc("wtoken", "agents")[0], 200)
        self.assertEqual(self.rpc("wtoken", "context", "alpha")[1]["board"], "alpha")
        self.assertEqual(self.rpc("wtoken", "needs_me")[0], 200)
        self.assertEqual(self.rpc("wtoken", "board_view", "alpha")[0], 200)
        self.assertIsInstance(self.rpc("wtoken", "last_event_id")[1], int)
        self.assertIn("alpha", [b["name"] for b in self.rpc("wtoken", "boards.list_boards")[1]])
        self.assertEqual(self.rpc("wtoken", "boards.list_wip", "alpha")[0], 200)
        s, out = self.rpc("wtoken", "update", tid, "W1", status="done", note="fin")
        self.assertEqual(s, 200, out)

    def test_a_token_can_administer_a_board(self):
        self.assertEqual(self.rpc("otoken", "boards.add_lane", "alpha", "qa")[0], 200)
        self.assertEqual(self.rpc("otoken", "boards.set_wip", "alpha", "worker", 3)[0], 200)

    def test_hook_composites(self):
        with self.as_system():
            t = k.add_task("held", board="alpha")
            k.claim("W9", t["id"])
        s, out = self.rpc("wtoken", "hook_touch", "W9", t["id"], ["https://gitlab.example/g/p/-/merge_requests/7"], "n")
        self.assertEqual((s, out["held"], out["done"]), (200, True, ["mr", "heartbeat"]), out)
        self.assertEqual(self.rpc("wtoken", "hook_touch", "OTHER", t["id"])[1], {"held": False, "done": []})
        self.assertEqual(self.rpc("wtoken", "hook_session_end", "W9", t["id"], "logout")[1], {"held": True})
        with self.as_system():
            kinds = [e["kind"] for e in k.get_task(t["id"], events_limit=50)["events"]]
        self.assertIn("session_end", kinds)

    def test_functions_outside_the_whitelist_are_404(self):
        for fn in (
            "reap",
            "conn",
            "migrate",
            "gc",
            "dumps",
            "compact",
            "_now",
            "boards.resolve",
            "boards._check_name",
            "os.system",
            "__import__",
            "rpc.invoke",
            "hook_touch ",
            "",
            None,
            5,
        ):
            with self.subTest(fn=fn):
                self.assertEqual(self.rpc("otoken", fn)[0], 404)

    def test_bad_requests_are_400_not_500(self):
        def post(body):
            return self.web.request(
                "POST",
                "/api/rpc",
                body=body,
                headers={"Authorization": f"Bearer {self.bearers['wtoken']}", "Content-Type": "application/json"},
            )[0]

        self.assertEqual(post("not json"), 400)
        self.assertEqual(post("[1,2]"), 400)
        self.assertEqual(post({"fn": "get_task", "args": "x"}), 400)
        self.assertEqual(post({"fn": "get_task", "kwargs": [1]}), 400)
        self.assertEqual(post({"fn": "get_task", "args": [], "kwargs": {}}), 400)  # missing argument
        self.assertEqual(post({"fn": "get_task", "args": [1], "kwargs": {"nope": 1}}), 400)
        self.assertEqual(post({"fn": "get_task", "args": [1], "board": "Not A Board!"}), 400)
        self.assertEqual(self.rpc("wtoken", "claim", "W1", board=None)[0], 400)  # no default board anywhere
        self.assertEqual(self.rpc("wtoken", "get_task", 999999)[1], None)

    def test_credentials(self):
        self.assertEqual(self.rpc(None, "agents")[0], 401)
        self.assertEqual(self.rpc("revoked", "agents")[0], 401)
        s, _, _ = self.web.request(
            "POST",
            "/api/rpc",
            body={"fn": "agents", "board": "alpha"},
            headers={"Cookie": self.cookies["editor"]},
        )
        self.assertEqual(s, 401, "a session cookie is not a machine credential")
        # expired
        tid = tokens.create(self.users["editor"]["id"], "short", role="worker")
        raw, row = tid
        self.sql("UPDATE api_tokens SET expires_at=1 WHERE id=%s", (row["id"],))
        tokens.clear_cache()
        self.bearers["expired"] = raw
        self.assertEqual(self.rpc("expired", "agents")[0], 401)

    def test_a_token_can_read_and_write_like_a_login(self):
        t = self.fresh_task()
        owner_lane = self.fresh_task(lane="owner")
        self.assertEqual(self.rpc("vtoken", "get_task", t)[0], 200)
        self.assertEqual(self.rpc("vtoken", "add_task", "from token")[0], 200)
        self.assertEqual(self.rpc("vtoken", "claim", "V1", t)[0], 200)
        self.assertEqual(self.rpc("wtoken", "claim", "A1", owner_lane)[0], 200)
        # xtoken belongs to the outsider: alpha is hidden (RPC answers null), a member board behaves like a login
        self.assertIsNone(self.rpc("xtoken", "get_task", t)[1])
        btask = self.fresh_task(board="beta")
        self.assertEqual(self.rpc("xtoken", "list_tasks", board="beta")[0], 200)
        self.assertIsNotNone(self.rpc("xtoken", "get_task", btask, board="beta")[1])


class TestRemoteCore(RemoteCase):
    def test_errors_map_to_clear_exceptions(self):
        rc = self.rc()
        with self.assertRaises(ValueError) as cm:
            rc.update(999999, "W1", note="x")
        self.assertTrue(str(cm.exception))
        bad = self.rc("revoked")
        with self.assertRaises(remote.AuthError) as cm:
            bad.agents()
        self.assertIn("agent-kanban login", str(cm.exception))
        self.assertNotIn(self.bearers["revoked"], str(cm.exception))
        with self.assertRaises(AttributeError):
            rc.reap
        with self.assertRaises(AttributeError):
            rc.boards.resolve_all
        down = remote.RemoteCore("http://127.0.0.1:1", "akt_" + "a" * 32)
        with self.assertRaises(ConnectionError) as cm:
            down.agents()
        self.assertIn("cannot reach", str(cm.exception))

    def test_a_connection_the_server_dropped_is_replaced_once_and_only_once(self):
        flaky = KeepAliveServer()
        self.addCleanup(flaky.close)
        rc = remote.RemoteCore(flaky.url, "akt_" + "a" * 32)
        self.addCleanup(rc.close)
        self.assertEqual(rc.agents(), {"n": 1})
        self.assertEqual(rc.agents(), {"n": 2})  # the first connection was dropped by the server: one reconnect
        self.assertEqual(flaky.connections, 2)
        flaky.always_drop = True
        with self.assertRaises(ConnectionError):
            rc.agents()
        self.assertLessEqual(flaky.connections, 4, "retries once, not forever")

    def test_default_board_is_resolved_client_side(self):
        os.environ["KANBAN_BOARD"] = "alpha"
        t = self.rc().add_task("client side board")
        self.assertEqual(t["board"], "alpha")

    def test_plain_http_to_a_remote_host_is_refused(self):
        with self.assertRaises(ValueError):
            remote.normalize_url("http://agents.example.com")
        self.assertEqual(remote.normalize_url("https://agents.example.com/"), "https://agents.example.com")
        for bad in ("ftp://x", "https://", "https://u:p@h", "agents.example.com"):
            with self.assertRaises(ValueError, msg=bad):
                remote.normalize_url(bad)


class TestCli(RemoteCase):
    def test_add_claim_list_show_done_without_psycopg(self):
        r = self.cli("add", "from the cli", "--desc", "d")
        self.assertEqual(r.returncode, 0, r.stderr)
        tid = int(re.search(r"created #(\d+)", r.stdout).group(1))
        r = self.cli("claim", "C1", "--id", str(tid))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["assignee"], "C1")
        r = self.cli("list")
        self.assertIn(f"#{tid}", r.stdout)
        self.assertIn("from the cli", r.stdout)
        r = self.cli("show", str(tid), "--compact")
        self.assertEqual(r.returncode, 0, r.stderr)
        for cmd in (("agents",), ("context",), ("board", "list"), ("board", "wip", "alpha")):
            with self.subTest(cmd=cmd):
                r = self.cli(*cmd)
                self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli("done", str(tid), "C1", "--note", "ok")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli("list", "--json", "--all")
        self.assertEqual([t["status"] for t in json.loads(r.stdout) if t["id"] == tid], ["done"])

    def test_list_full_pages_in_remote_mode(self):
        # #8050: --full pages and counts; the count must resolve the default board client-side
        # like list_tasks does (NEEDS_DEFAULT_BOARD), or the server answers "no board given".
        r = self.cli("add", "paged remotely", "--desc", "x" * 300)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli("list", "--all", "--full", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        env = json.loads(r.stdout)
        self.assertGreaterEqual(env["total"], 1)
        mine = [t for t in env["tasks"] if t["title"] == "paged remotely"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["description_preview"], "x" * 200)
        self.assertNotIn("description", mine[0])

    def test_output_is_identical_to_direct_mode(self):
        with self.as_system():
            k.add_task("same output", "d", board="alpha")
        direct_env = {**os.environ, "KANBAN_AUTH": "off", "KANBAN_BOARD": "alpha", "KANBAN_HOME": self.home}
        for v in ("KANBAN_URL", "KANBAN_TOKEN"):
            direct_env.pop(v, None)
        for cmd in (("list",), ("list", "--json"), ("list", "--json", "--format", "table"), ("agents",), ("context",)):
            with self.subTest(cmd=cmd):
                d = subprocess.run(
                    [sys.executable, "-m", "agent_kanban", *cmd],
                    capture_output=True,
                    text=True,
                    env=direct_env,
                    timeout=HANG_GUARD_SECS,
                )
                r = self.cli(*cmd)
                self.assertEqual((r.returncode, r.stderr), (d.returncode, d.stderr))
                # the database location is operator information that a remote caller does not get
                self.assertEqual(r.stdout, d.stdout.replace(self.local_db_line(d.stdout), '  "db": "",'))

    @staticmethod
    def local_db_line(text):
        m = re.search(r'^  "db": ".*",$', text, re.M)
        return m.group(0) if m else "\0"

    def test_operator_commands_are_refused_locally(self):
        for cmd in (("gc",), ("migrate",), ("doctor",), ("mr-sync",), ("serve",)):
            with self.subTest(cmd=cmd):
                r = self.cli(*cmd)
                self.assertEqual(r.returncode, 2)
                self.assertIn("not available in remote mode", r.stderr)
                self.assertNotIn("Traceback", r.stderr)

    def test_failures_are_one_line_errors(self):
        r = self.cli("list", who="revoked")
        self.assertEqual(r.returncode, 2)
        self.assertIn("agent-kanban login", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertNotIn(self.bearers["revoked"], r.stderr + r.stdout)
        r = self.cli("list", env=remote_env("http://127.0.0.1:1", "akt_" + "a" * 32, self.home))
        self.assertEqual(r.returncode, 2)
        self.assertIn("cannot reach", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        r = self.cli("list", who="nobody")  # no token at all
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)
        r = self.cli("update", "999999", "W1", "--note", "x")
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("Traceback", r.stderr)

    def test_worktree_bind_checks_the_task_on_the_server(self):
        t = self.fresh_task()
        wt = os.path.join(self.home, "wt")
        os.makedirs(wt)
        r = self.cli("worktree", "bind", wt, "--agent", "W1", "--task", str(t))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli("worktree", "bind", wt, "--agent", "W1", "--task", "999999")
        self.assertEqual(r.returncode, 2)


class TestLoginConfig(RemoteCase):
    def config_path(self):
        return Path(self.home) / "config.toml"

    def do_login(self, token=None, url=None, extra=()):
        return self.cli(
            "login",
            "--url",
            url or self.url,
            "--token-stdin",
            *extra,
            stdin=(token or self.bearers["wtoken"]) + "\n",
            env=remote_env(None, None, self.home),
        )

    def test_login_token_stdin_writes_a_private_file_and_never_prints_the_token(self):
        r = self.do_login()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(self.bearers["wtoken"], r.stdout + r.stderr)
        self.assertIn("logged in", r.stdout)
        self.assertEqual(stat.S_IMODE(self.config_path().stat().st_mode), 0o600)
        # subsequent commands need no env vars
        r = self.cli("list", env=remote_env(None, None, self.home))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli("whoami", env=remote_env(None, None, self.home))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(self.bearers["wtoken"], r.stdout + r.stderr)
        self.assertIn("token", r.stdout)

    def test_login_keeps_other_config_and_logout_removes_only_remote(self):
        self.config_path().write_text("[server]\nport = 9999\n", encoding="utf-8")
        self.assertEqual(self.do_login().returncode, 0)
        text = self.config_path().read_text()
        self.assertIn("port = 9999", text)
        self.assertIn("[remote]", text)
        r = self.cli("logout", env=remote_env(None, None, self.home))
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.config_path().read_text()
        self.assertIn("port = 9999", text)
        self.assertNotIn("[remote]", text)
        self.assertNotIn(self.bearers["wtoken"], text)

    def test_a_config_that_holds_a_token_must_be_private(self):
        self.assertEqual(self.do_login().returncode, 0)
        os.chmod(self.config_path(), 0o644)
        r = self.cli("list", env=remote_env(None, None, self.home))
        self.assertEqual(r.returncode, 2)
        self.assertIn("chmod 600", r.stderr)
        self.assertNotIn(self.bearers["wtoken"], r.stdout + r.stderr)
        os.chmod(self.config_path(), 0o600)
        self.assertEqual(self.cli("list", env=remote_env(None, None, self.home)).returncode, 0)

    def test_login_verifies_the_credentials_and_rejects_garbage(self):
        r = self.do_login(token=self.bearers["revoked"])
        self.assertEqual(r.returncode, 2)
        self.assertFalse(self.config_path().exists())
        r = self.do_login(token="not-a-token")
        self.assertEqual(r.returncode, 2)
        self.assertIn("akt_", r.stderr)
        r = self.do_login(url="http://agents.example.com")
        self.assertEqual(r.returncode, 2)
        self.assertIn("https", r.stderr)
        self.assertFalse(self.config_path().exists())

    def test_env_token_wins_and_whoami_reports_the_token_principal(self):
        r = self.cli("whoami", "--json", who="otoken")
        me = json.loads(r.stdout)
        self.assertEqual((me["kind"], me["token_role"]), ("token", "worker"))


class TestMcpStdioProxy(RemoteCase):
    def spawn(self, who="wtoken"):
        env = remote_env(self.url, self.bearers[who], self.home)
        proc = subprocess.Popen(
            [sys.executable, "-c", NO_PSYCOPG, "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.stdin.close)
        return proc

    def ask(self, proc, i, method, params=None):
        msg = {"jsonrpc": "2.0", "id": i, "method": method}
        if params is not None:
            msg["params"] = params
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    def test_tools_run_against_the_server_without_psycopg(self):
        proc = self.spawn()
        init = self.ask(proc, 1, "initialize", {"protocolVersion": "2025-06-18"})
        self.assertIn("serverInfo", init["result"])
        tools = self.ask(proc, 2, "tools/list")["result"]["tools"]
        self.assertIn("kanban_claim", [t["name"] for t in tools])
        with self.as_system():
            t = k.add_task("stdio remote", board="alpha")
        out = self.ask(proc, 3, "tools/call", {"name": "kanban_claim", "arguments": {"agent": "M1", "id": t["id"]}})
        self.assertFalse(out["result"].get("isError"), out)
        self.assertEqual(json.loads(out["result"]["content"][0]["text"])["assignee"], "M1")
        proc2 = self.spawn("vtoken")
        self.ask(proc2, 1, "initialize", {})
        added = self.ask(proc2, 2, "tools/call", {"name": "kanban_add", "arguments": {"title": "x"}})
        self.assertFalse(added["result"].get("isError"), added)
        proc.stdin.close()
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertNotIn("Traceback", proc.stderr.read())


class TestMcpHttp(RemoteCase):
    def post(self, who, msg, board="alpha", headers=None, raw=None):
        h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", **(headers or {})}
        if who in self.bearers:
            h["Authorization"] = f"Bearer {self.bearers[who]}"
        if board:
            h["X-Kanban-Board"] = board
        return self.web.request("POST", "/mcp", body=raw if raw is not None else msg, headers=h)

    def call(self, who, name, board="alpha", **args):
        s, _, out = self.post(
            who, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}, board
        )
        self.assertEqual(s, 200, out)
        return out["result"]

    def test_initialize_list_call(self):
        s, hdr, out = self.post(
            "wtoken", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        )
        self.assertEqual(s, 200)
        self.assertTrue(hdr["Content-Type"].startswith("application/json"))
        self.assertEqual(out["result"]["serverInfo"]["name"], "kanban")
        self.assertNotIn("Mcp-Session-Id", hdr)
        s, _, out = self.post(
            "wtoken",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={"MCP-Protocol-Version": "2025-06-18"},
        )
        from agent_kanban.client import mcp_server

        self.assertEqual({t["name"] for t in out["result"]["tools"]}, set(mcp_server.TOOLS))

    def test_notification_is_202_and_get_is_405(self):
        s, hdr, body = self.post("wtoken", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual((s, body), (202, b""))
        s, hdr, _ = self.web.request("GET", "/mcp", headers={"Authorization": f"Bearer {self.bearers['wtoken']}"})
        self.assertEqual(s, 405)
        self.assertEqual(hdr["Allow"], "POST")

    def test_requires_a_bearer_token(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        self.assertEqual(self.post(None, msg)[0], 401)
        self.assertEqual(self.post("revoked", msg)[0], 401)
        s, _, _ = self.web.request(
            "POST", "/mcp", body=msg, headers={"Cookie": self.cookies["editor"], "X-Kanban-Board": "alpha"}
        )
        self.assertEqual(s, 401)
        s, _, _ = self.web.request("GET", "/mcp")
        self.assertEqual(s, 401)

    def test_malformed_requests(self):
        self.assertEqual(self.post("wtoken", None, raw="{nope")[0], 400)
        self.assertEqual(self.post("wtoken", None, raw="[]")[0], 400)
        self.assertEqual(self.post("wtoken", None, raw='"x"')[0], 400)
        self.assertEqual(
            self.post(
                "wtoken", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"MCP-Protocol-Version": "garbage"}
            )[0],
            400,
        )
        self.assertEqual(self.post("wtoken", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, board="Bad Board!")[0], 400)

    def test_board_comes_from_the_header_and_its_absence_names_the_header(self):
        r = self.call("wtoken", "kanban_add", title="http task")
        self.assertFalse(r.get("isError"), r)
        self.assertIn("http task", [t["title"] for t in self.rpc("wtoken", "list_tasks")[1]])
        r = self.call("wtoken", "kanban_add", board=None, title="no board")
        self.assertTrue(r["isError"])
        self.assertIn("X-Kanban-Board", r["content"][0]["text"])

    def test_a_token_can_write_through_mcp(self):
        r = self.call("vtoken", "kanban_add", title="viewer write")
        self.assertFalse(r.get("isError"), r)
        owner_lane = self.fresh_task(lane="owner")
        r = self.call("wtoken", "kanban_claim", agent="W1", id=owner_lane)
        self.assertFalse(r.get("isError"), r)

    def test_output_matches_the_stdio_server(self):
        """list / claim / get return the same text over /mcp as from `agent-kanban mcp` (stdio, direct)."""
        with self.as_system():
            a = k.add_task("parity", "same body", board="alpha")["id"]
            b = k.add_task("parity", "same body", board="alpha")["id"]
        env = {**os.environ, "KANBAN_AUTH": "off", "KANBAN_BOARD": "alpha", "KANBAN_HOME": self.home}
        env.pop("KANBAN_URL", None)
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_kanban", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.stdin.close)

        def stdio(name, **args):
            proc.stdin.write(
                json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
                )
                + "\n"
            )
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())["result"]

        def scrub(r):
            return re.sub(r"\d+", "N", json.dumps(r, sort_keys=True))

        self.assertEqual(stdio("kanban_list"), self.call("wtoken", "kanban_list"))
        self.assertEqual(stdio("kanban_list", full=True), self.call("wtoken", "kanban_list", full=True))
        self.assertEqual(stdio("kanban_get", id=a), self.call("wtoken", "kanban_get", id=a))
        self.assertEqual(
            scrub(stdio("kanban_claim", agent="P1", id=a)), scrub(self.call("wtoken", "kanban_claim", agent="P1", id=b))
        )


class TestHooksRemote(RemoteCase):
    def test_post_tool_use_and_session_end_use_one_http_call_each(self):
        with self.as_system():
            t = k.add_task("hooked", board="alpha")
            k.claim("H1", t["id"])
        wt = os.path.join(self.home, "wt")
        os.makedirs(os.path.join(wt, "src"))
        worktree.bind(wt, "H1", t["id"], board="alpha", core=self.rc())
        env = {"KANBAN_URL": self.url, "KANBAN_TOKEN": self.bearers["wtoken"], "KANBAN_HOME": self.home}
        old = {n: os.environ.get(n) for n in env}
        os.environ.update(env)
        self.addCleanup(
            lambda: [os.environ.pop(n, None) if v is None else os.environ.__setitem__(n, v) for n, v in old.items()]
        )
        calls = []
        orig = remote.RemoteCore.call
        remote.RemoteCore.call = lambda self_, fn, a, kw: (calls.append(fn), orig(self_, fn, a, kw))[1]
        self.addCleanup(setattr, remote.RemoteCore, "call", orig)
        data = {
            "cwd": os.path.join(wt, "src"),
            "tool_name": "Bash",
            "tool_input": {"command": "glab mr create"},
            "tool_response": {"stdout": "https://gitlab.example/g/p/-/merge_requests/5"},
        }
        out = hooks.run("post-tool-use", json.dumps(data))
        self.assertEqual(out["action"], "mr+heartbeat", out)
        self.assertEqual(calls, ["hook_touch"])
        calls.clear()
        out = hooks.run("post-tool-use", json.dumps({**data, "tool_input": {}, "tool_name": "Read"}))
        self.assertEqual((out["action"], out["reason"]), ("noop", "throttled"))
        self.assertEqual(calls, [], "a throttled hook makes no network call")
        out = hooks.run("session-end", json.dumps({"cwd": data["cwd"], "reason": "clear"}))
        self.assertEqual(out["action"], "session_end")
        self.assertEqual(calls, ["hook_session_end"])
        with self.as_system():
            full = k.get_task(t["id"], events_limit=50)
        self.assertIn("session_end", [e["kind"] for e in full["events"]])
        self.assertTrue(full["mrs"])

    def test_a_dead_server_never_breaks_the_hook(self):
        wt = os.path.join(self.home, "wt2")
        os.makedirs(wt)
        with open(os.path.join(wt, ".agent-kanban.toml"), "w") as f:
            f.write('agent = "H2"\ntask = 1\nboard = "alpha"\n')
        env = remote_env("http://127.0.0.1:1", "akt_" + "a" * 32, self.home)
        r = subprocess.run(
            [sys.executable, "-c", NO_PSYCOPG, "hook", "session-end"],
            input=json.dumps({"cwd": wt}),
            capture_output=True,
            text=True,
            env=env,
            timeout=HANG_GUARD_SECS,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)


class TestPluginSessionStart(RemoteCase):
    def test_context_line_comes_from_the_server_without_psycopg(self):
        with self.as_system():
            k.add_task("open one", board="alpha")
            k.add_task("open two", board="alpha")
        wrapper = os.path.join(self.home, "agent-kanban")
        with open(wrapper, "w") as f:
            f.write(f'#!/bin/sh\nexec "{sys.executable}" -c "{NO_PSYCOPG}" "$@"\n')
        os.chmod(wrapper, 0o755)
        script = Path(__file__).resolve().parent.parent / "plugin" / "scripts" / "session_start.py"
        env = remote_env(self.url, self.bearers["wtoken"], self.home, AGENT_KANBAN_BIN=wrapper)
        r = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps({"cwd": self.home}),
            capture_output=True,
            text=True,
            env=env,
            timeout=HANG_GUARD_SECS,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"board 'alpha' \(lanes: worker, owner\): 3 open tasks; cursor=\d+")
        env["KANBAN_URL"] = "http://127.0.0.1:1"  # unreachable: silent, exit 0
        r = subprocess.run(
            [sys.executable, str(script)], input="{}", capture_output=True, text=True, env=env, timeout=HANG_GUARD_SECS
        )
        self.assertEqual((r.returncode, r.stdout), (0, ""))


class TestTokenRoutes(RemoteCase):
    def session(self, who, method, path, body=None, extra=None):
        return self.call(method, path, who, body=body, headers=extra)

    def call(self, method, path, who=None, body=None, headers=None):
        h = dict(headers or {})
        if who in self.cookies:
            h["Cookie"] = self.cookies[who]
        elif who in self.bearers:
            h["Authorization"] = f"Bearer {self.bearers[who]}"
        return self.web.request(method, path, body=body, headers=h)

    def test_create_shows_the_secret_once_and_it_works(self):
        s, _, out = self.call("POST", "/api/tokens", "editor", {"name": "laptop", "role": "worker"})
        self.assertEqual(s, 201, out)
        raw = out["token"]
        self.assertTrue(raw.startswith("akt_"))
        self.assertEqual((out["name"], out["role"]), ("laptop", "worker"))
        self.assertAlmostEqual(out["expires_at"] - out["created_at"], 90 * 86400, delta=5)
        s, _, lst = self.call("GET", "/api/tokens", "editor")
        self.assertEqual(s, 200)
        text = json.dumps(lst)
        self.assertNotIn(raw, text)
        self.assertNotIn("hash", text)
        self.assertNotIn("token_hash", text)
        mine = [t for t in lst["tokens"] if t["name"] == "laptop"]
        self.assertEqual(len(mine), 1)
        self.assertFalse(mine[0]["revoked"])
        # the new token authenticates RPC
        s, _, _ = self.web.request(
            "POST", "/api/rpc", body={"fn": "agents", "board": "alpha"}, headers={"Authorization": f"Bearer {raw}"}
        )
        self.assertEqual(s, 200)
        # ...and does not appear in the access log / stderr
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            self.call("POST", "/api/tokens", "editor", {"name": "second"})
            self.call("GET", "/api/tokens", "editor")
        self.assertNotIn("akt_", buf.getvalue())

    def test_validation(self):
        def create(body):
            return self.call("POST", "/api/tokens", "editor", body)[0]

        self.assertEqual(create({"name": ""}), 400)
        self.assertEqual(create({"role": "worker"}), 400)
        self.assertEqual(create({"name": "x" * 101}), 400)
        self.assertEqual(create({"name": "x", "role": "owner"}), 201)
        self.assertEqual(create({"name": "x", "role": "root"}), 201)
        for days in (0, -1, 366, "30", 1.5, True, [1], {}):
            with self.subTest(days=days):
                self.assertEqual(create({"name": "x", "expires_in_days": days}), 400)
        self.assertEqual(create({"name": "x", "expires_in_days": 365}), 201)
        self.assertEqual(create({"name": "x", "expires_in_days": 1}), 201)
        self.assertEqual(create({"name": "x", "role": "orchestrator"}), 201)

    def test_only_signed_in_users_manage_tokens(self):
        for who in ("wtoken", "otoken"):
            for method, path, body in (
                ("POST", "/api/tokens", {"name": "x"}),
                ("GET", "/api/tokens", None),
                ("DELETE", "/api/tokens/1", None),
            ):
                with self.subTest(who=who, route=f"{method} {path}"):
                    self.assertEqual(self.call(method, path, who, body)[0], 403)
        for method, path, body in (
            ("POST", "/api/tokens", {"name": "x"}),
            ("GET", "/api/tokens", None),
            ("DELETE", "/api/tokens/1", None),
        ):
            self.assertEqual(self.call(method, path, None, body)[0], 401)

    def test_revoke_is_own_only(self):
        _, _, made = self.call("POST", "/api/tokens", "editor", {"name": "mine"})
        tid, raw = made["id"], made["token"]
        self.assertEqual(self.call("DELETE", f"/api/tokens/{tid}", "viewer")[0], 404)
        self.assertEqual(self.call("DELETE", "/api/tokens/999999", "editor")[0], 404)
        self.assertEqual(self.call("DELETE", "/api/tokens/abc", "editor")[0], 404)
        auth = {"Authorization": f"Bearer {raw}"}
        ok = lambda: self.web.request("POST", "/api/rpc", body={"fn": "agents", "board": "alpha"}, headers=auth)[0]  # noqa: E731
        self.assertEqual(ok(), 200)
        self.assertEqual(self.call("DELETE", f"/api/tokens/{tid}", "editor")[0], 200)
        self.assertEqual(ok(), 401)
        self.assertEqual(self.call("DELETE", f"/api/tokens/{tid}", "editor")[0], 404)
        _, _, other = self.call("POST", "/api/tokens", "editor", {"name": "mine2"})
        self.assertEqual(self.call("DELETE", f"/api/tokens/{other['id']}", "owner")[0], 404)

    def test_secret_response_is_not_cacheable(self):
        s, hdr, _ = self.call("POST", "/api/tokens", "editor", {"name": "nc"})
        self.assertEqual(hdr.get("Cache-Control"), "no-store")


class TestLimiter(RemoteCase):
    def test_unit_backoff_and_recovery(self):
        now = [1000.0]
        lim = authlimit.Limiter(clock=lambda: now[0])
        for _ in range(authlimit.MAX_FAILURES - 1):
            lim.fail("1.2.3.4")
            lim.check("1.2.3.4")
        lim.fail("1.2.3.4")
        with self.assertRaises(authlimit.Blocked) as cm:
            lim.check("1.2.3.4")
        self.assertLessEqual(cm.exception.retry_after, authlimit.BLOCK_SECS + 1)
        lim.check("5.6.7.8")  # per IP
        now[0] += authlimit.BLOCK_SECS + 1
        lim.check("1.2.3.4")
        # failures spread over more than the window never accumulate
        for _ in range(authlimit.MAX_FAILURES * 3):
            lim.fail("9.9.9.9")
            now[0] += authlimit.WINDOW_SECS / 5
        lim.check("9.9.9.9")

    def test_web_blocks_a_guessing_client_even_for_a_valid_token_then_recovers(self):
        now = [5000.0]
        authlimit.limiter_for(self.web.server).now = lambda: now[0]
        junk = {"Authorization": "Bearer akt_" + "z" * 32}
        codes = [
            self.web.request("POST", "/api/rpc", body={"fn": "agents"}, headers=junk)[0]
            for _ in range(authlimit.MAX_FAILURES)
        ]
        self.assertEqual(set(codes), {401})
        s, _, out = self.web.request(
            "POST",
            "/api/rpc",
            body={"fn": "agents", "board": "alpha"},
            headers={"Authorization": f"Bearer {self.bearers['wtoken']}"},
        )
        self.assertEqual(s, 429, out)
        self.assertIn("retry_after", out)
        now[0] += authlimit.BLOCK_SECS + 2
        s, _, _ = self.web.request(
            "POST",
            "/api/rpc",
            body={"fn": "agents", "board": "alpha"},
            headers={"Authorization": f"Bearer {self.bearers['wtoken']}"},
        )
        self.assertEqual(s, 200)

    def test_successful_calls_and_cookie_failures_do_not_count(self):
        for _ in range(authlimit.MAX_FAILURES * 2):
            self.assertEqual(self.rpc("wtoken", "agents")[0], 200)
            self.web.request("GET", "/api/me", headers={"Cookie": f"{authz.SESSION_COOKIE}=nope"})
        self.assertEqual(self.rpc("wtoken", "agents")[0], 200)


class TestParityWithDirectCore(TempDBTestCase):
    """The same call sequence through core directly and through RemoteCore (auth off, SYSTEM) returns
    the same values and raises the same errors, on two identical fresh databases."""

    NOW = 1_700_000_000

    def sequence(self, c, b):
        """c: core or RemoteCore; b: boards module or RemoteCore.boards."""
        out = []

        def step(name, fn, *a, **kw):
            try:
                out.append((name, "ok", json.loads(c.dumps(fn(*a, **kw)))))
            except ValueError as e:
                out.append((name, "ValueError", str(e)))

        step("add1", c.add_task, "first", "d1", "worker", "repo", 1, "MAIN", board="par")
        step("add2", c.add_task, "second", "", "owner", board="par", depends_on=[1])
        step("add3", c.add_task, "third", board="par", op_id="op-1")
        step("add3-again", c.add_task, "third", board="par", op_id="op-1")
        step("default-board-add", c.add_task, "on default")
        step("claim-blocked-by-dep", c.claim, "W1", 2)
        step("claim", c.claim, "W1", 1, board="par", repo="r", paths=["src/**"])
        step("claim-none", c.claim, "W9", board="nosuch")
        step("heartbeat", c.heartbeat, "W1", 1, note="alive")
        step("presence-hb", c.heartbeat, "W1")
        step("event", c.add_event, 1, "W1", "note", "hello")
        step("update-note", c.update, 1, "W1", note="progress", mr="https://gitlab.example/g/p/-/merge_requests/3")
        step("update-bad-status", c.update, 1, "W1", status="nonsense")
        step("update-unknown", c.update, 999, "W1", note="x")
        step("pause", c.pause, 3, "MAIN", "+30m", "later")
        step("get", c.get_task, 1)
        step("get-unknown", c.get_task, 999)
        step("list", c.list_tasks, None, None, None, True, board="par")
        step("list-status", c.list_tasks, "claimed", board="par")
        step("list-default", c.list_tasks)
        step("list-all-boards", c.list_tasks, board="*")
        step("agents", c.agents, "par")
        step("context", c.context, "par")
        step("needs-me", c.needs_me)
        step("board-view", c.board_view, "par")
        step("last-event", c.last_event_id)
        step("lane", b.add_lane, "par", "qa")
        step("lane-bad", b.add_lane, "par", "Bad Lane!")
        step("wip", b.set_wip, "par", "worker", 5)
        step("list-wip", b.list_wip, "par")
        step("boards", b.list_boards)
        step("set-description", b.update_board, "par", description="what this board is for")
        step("rename", b.rename_board, "par", "par2", "OWNER")
        step("done", c.update, 1, "W1", status="done", note="fin")
        step("list-after", c.list_tasks, None, None, None, True, board="par2")
        return out

    def test_same_calls_same_results(self):
        clock = self.fake_clock(self.NOW)
        direct = self.sequence(k, boards)
        schema2, url2 = create_schema()
        self.addCleanup(drop_schema, schema2)
        os.environ["KANBAN_DATABASE_URL"] = url2
        db.close_pool()
        k._reap_state["at"] = None
        clock.t = self.NOW
        with WebServer() as web:
            rc = remote.RemoteCore(f"http://127.0.0.1:{web.port}")
            self.addCleanup(rc.close)
            via_rpc = self.sequence(rc, rc.boards)
        self.assertGreater(len(direct), 30)
        for d, r in zip(direct, via_rpc, strict=True):
            self.assertEqual(r, d, d[0])
        # the sequence exercised both successes and ValueErrors
        self.assertTrue({"ok", "ValueError"} <= {x[1] for x in direct})

    def test_every_whitelisted_board_admin_function_works_for_a_system_caller(self):
        with WebServer() as web:
            rc = remote.RemoteCore(f"http://127.0.0.1:{web.port}")
            self.addCleanup(rc.close)
            rc.add_task("seed", board="adm")
            rc.boards.add_lane("adm", "review")
            rc.boards.set_wip("adm", "worker", 2)
            self.assertEqual(rc.boards.list_wip("adm")["wip_limits"], {"worker": 2})
            out = rc.boards.update_board("adm", description="what this board is for")
            self.assertEqual(out["description"], "what this board is for")
            out = rc.boards.update_board("adm", description="")
            self.assertEqual(out["description"], "")
            rc.boards.rename_board("adm", "adm2", "OWNER")
            self.assertIn("adm2", [x["name"] for x in rc.boards.list_boards()])


class TestRouteTable(unittest.TestCase):
    def test_the_new_routes_are_classified(self):
        from agent_kanban.server import app as server

        for method, path in (
            ("POST", "/api/rpc"),
            ("POST", "/mcp"),
            ("GET", "/mcp"),
            ("GET", "/api/tokens"),
            ("POST", "/api/tokens"),
            ("DELETE", "/api/tokens/5"),
        ):
            self.assertEqual(server.route_class(method, path), "any", (method, path))
        self.assertTrue(rpc.WHITELIST)


class TestMachineErrorText(RemoteCase):
    """On /api/rpc and /mcp: a database or internal error never reaches the caller as text."""

    SQL = "function hashtextextended(smallint) does not exist\nLINE 1: SELECT 1"

    def mcp_add(self, **args):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "kanban_add", "arguments": args}}
        h = {"Authorization": f"Bearer {self.bearers['wtoken']}", "X-Kanban-Board": "alpha"}
        s, _, out = self.web.request("POST", "/mcp", body=body, headers=h)
        self.assertEqual(s, 200, out)
        return out["result"]["content"][0]["text"]

    def test_rpc_hides_unexpected_database_errors(self):
        boom = psycopg.errors.UndefinedFunction(self.SQL)
        with mock.patch.object(k, "add_task", side_effect=boom):
            self.assertEqual(self.rpc("wtoken", "add_task", "x"), (500, {"error": "internal"}))

    def test_rpc_value_postgres_rejects_is_a_fixed_400(self):
        self.assertEqual(self.rpc("wtoken", "add_task", "a\u0000b"), (400, {"error": "invalid value"}))

    def test_rpc_keeps_user_facing_messages(self):
        s, out = self.rpc("wtoken", "add_task", "x", op_id=5)
        self.assertEqual((s, out), (400, {"error": "op_id must be a string"}))

    def test_mcp_hides_unexpected_database_errors(self):
        boom = psycopg.errors.UndefinedFunction(self.SQL)
        with mock.patch.object(k, "add_task", side_effect=boom):
            self.assertEqual(self.mcp_add(title="x"), "error: internal")

    def test_mcp_value_postgres_rejects_is_a_fixed_message(self):
        self.assertEqual(self.mcp_add(title="a\u0000b"), "error: invalid value")

    def test_mcp_keeps_user_facing_messages(self):
        self.assertEqual(self.mcp_add(title="x", op_id=5), "error: op_id must be a string")


if __name__ == "__main__":
    unittest.main()

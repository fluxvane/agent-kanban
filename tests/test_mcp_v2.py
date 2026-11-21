"""MCP board params, kanban_context, protocol negotiation, clean stdout."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from tests.helpers import HANG_GUARD_SECS, McpClient, TempDBTestCase


class TestMcpV2(TempDBTestCase):
    def _client(self, board=None):
        old = os.environ.get("KANBAN_BOARD")
        if board is not None:
            os.environ["KANBAN_BOARD"] = board
        try:
            return McpClient(self.dbpath)
        finally:
            if old is None:
                os.environ.pop("KANBAN_BOARD", None)
            else:
                os.environ["KANBAN_BOARD"] = old

    def test_context_env_board(self):
        with self._client(board="alpha") as mcp:
            ctx = mcp.tool("kanban_context")
        self.assertEqual(ctx["board"], "alpha")
        self.assertEqual(ctx["board_source"], "env")
        self.assertIn("version", ctx)
        self.assertIn("db", ctx)
        self.assertIn("schema_version", ctx)
        self.assertIn("lanes", ctx)
        self.assertIn("roles", ctx)

    def test_context_board_arg(self):
        # Over /mcp the process resolved no board at startup (BOARD is None and the request
        # context holds none either), so a client that cannot send X-Kanban-Board must be able
        # to pass `board` in the tool arguments. Without it the tool errors.
        from agent_kanban.client import mcp_server
        from agent_kanban.core import boards

        run = mcp_server.TOOLS["kanban_context"][2]
        with boards.request_board(None, "header:X-Kanban-Board", "no board given"):
            self.assertEqual(run({"board": "beta"})["board"], "beta")
            with self.assertRaises(ValueError):
                run({})

        # Stdio-style: a startup board resolved from env. An explicit arg must report "arg",
        # not the startup board's source; the fallback keeps reporting the startup source.
        mcp_server.BOARD, mcp_server.BOARD_SOURCE = "alpha", "env"
        try:
            with boards.request_board(None, "header:X-Kanban-Board", "no board given"):
                ctx = run({"board": "beta"})
                self.assertEqual((ctx["board"], ctx["board_source"]), ("beta", "arg"))
                ctx = run({})
                self.assertEqual((ctx["board"], ctx["board_source"]), ("alpha", "env"))
        finally:
            mcp_server.BOARD, mcp_server.BOARD_SOURCE = None, None

    def test_board_scoping(self):
        with self._client(board="alpha") as mcp:
            t = mcp.tool("kanban_add", title="beta task", board="beta", full=True)
            self.assertEqual(t["board"], "beta")
            beta = mcp.tool("kanban_list", board="beta")
            self.assertEqual([x["id"] for x in beta], [t["id"]])
            alpha = mcp.tool("kanban_list")
            self.assertEqual(alpha, [])
            allb = mcp.tool("kanban_list", board="*")
            self.assertEqual(len(allb), 1)

    def test_protocol_negotiation(self):
        with self._client() as mcp:
            res = mcp.request("initialize", {"protocolVersion": "2024-11-05"})
            self.assertEqual(res["result"]["protocolVersion"], "2024-11-05")
        with self._client() as mcp:
            res = mcp.request("initialize", {"protocolVersion": "1999-01-01"})
            self.assertEqual(res["result"]["protocolVersion"], "2025-06-18")

    def test_update_link_and_events_limit(self):
        with self._client() as mcp:
            t = mcp.tool("kanban_add", title="x")
            mcp.tool("kanban_update", id=t["id"], agent="MAIN", link="https://docs.example.com/s")
            got = mcp.tool("kanban_get", id=t["id"], events_limit=1)
            self.assertEqual(len(got["events"]), 1)
            self.assertEqual(got["links"][0]["ref"], "https://docs.example.com/s")

    def test_stdout_is_pure_json(self):
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_kanban", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n")
        proc.stdin.close()
        out = proc.stdout.read()
        proc.wait(timeout=HANG_GUARD_SECS)
        for line in out.splitlines():
            json.loads(line)  # raises if any non-JSON line leaked to stdout
        self.assertIn("board=", proc.stderr.read())

        proc.stdout.close()
        proc.stderr.close()

    def test_notification_gets_no_response(self):
        # JSON-RPC notifications (no id) must never be answered.
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_kanban", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialize", "params": {}}) + "\n")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}) + "\n")
            proc.stdin.flush()
            res = json.loads(proc.stdout.readline())
            self.assertEqual(res["id"], 7)  # first line out is the ping reply
            proc.stdin.close()
            self.assertEqual(proc.stdout.read(), "")  # nothing else was emitted
            proc.wait(timeout=HANG_GUARD_SECS)
        finally:
            proc.stdout.close()
            proc.stderr.close()

    def test_idless_request_not_dispatched(self):
        # A request method sent without an id is neither executed nor answered.
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_kanban", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )
        try:
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "tools/call",
                        "params": {"name": "kanban_add", "arguments": {"title": "ghost"}},
                    }
                )
                + "\n"
            )
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}) + "\n")
            proc.stdin.flush()
            res = json.loads(proc.stdout.readline())
            self.assertEqual(res["id"], 9)
            self.assertIn("tools", res["result"])
            proc.stdin.close()
            proc.wait(timeout=HANG_GUARD_SECS)
        finally:
            proc.stdout.close()
            proc.stderr.close()
        self.assertEqual(k.list_tasks(), [])


if __name__ == "__main__":
    unittest.main()

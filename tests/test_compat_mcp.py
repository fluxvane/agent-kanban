"""Compat contract: the MCP surface must stay a superset of the v0 baseline.

Baseline: tests/fixtures/mcp_tools_v0.json (captured from the prototype).
These tests lock current behavior; they must never be edited to make a change
pass — fix the code instead.
"""

import json
import unittest

from tests.helpers import FIXTURES, McpClient, TempDBTestCase


class TestMcpCompat(TempDBTestCase):
    def test_server_info_name(self):
        with McpClient(self.dbpath) as mcp:
            res = mcp.request("initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(res["result"]["serverInfo"]["name"], "kanban")

    def test_tools_superset_of_baseline(self):
        baseline = json.loads((FIXTURES / "mcp_tools_v0.json").read_text())["tools"]
        with McpClient(self.dbpath) as mcp:
            res = mcp.request("tools/list")
        current = {t["name"]: t for t in res["result"]["tools"]}
        for base in baseline:
            name = base["name"]
            self.assertIn(name, current, f"tool {name} missing")
            cur = current[name]
            base_schema = base["inputSchema"]
            cur_schema = cur["inputSchema"]
            self.assertEqual(set(cur_schema.get("required") or []), set(base_schema.get("required") or []), name)
            for prop, pspec in base_schema.get("properties", {}).items():
                self.assertIn(prop, cur_schema["properties"], f"{name}.{prop} missing")
                self.assertEqual(
                    cur_schema["properties"][prop].get("type"), pspec.get("type"), f"{name}.{prop} type changed"
                )
                if "enum" in pspec:
                    self.assertGreaterEqual(
                        set(cur_schema["properties"][prop].get("enum") or []),
                        set(pspec["enum"]),
                        f"{name}.{prop} enum shrank",
                    )

    def test_worker_happy_path(self):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="mcp happy path")
            tid = t["id"]
            claimed = mcp.tool("kanban_claim", agent="W1", id=tid)
            self.assertEqual(claimed["status"], "claimed")
            mcp.tool("kanban_update", id=tid, agent="W1", status="in_progress", note="coding")
            mcp.tool("kanban_heartbeat", agent="W1", task_id=tid, note="tests")
            mcp.tool("kanban_update", id=tid, agent="W1", mr="repo!12")
            mcp.tool("kanban_update", id=tid, agent="W1", status="review")
            mcp.tool("kanban_update", id=tid, agent="W1", status="done", report="shipped")

            got = mcp.tool("kanban_get", id=tid)
            self.assertEqual(got["status"], "done")
            self.assertEqual(got["mrs"], "repo!12")
            self.assertEqual(got["report"], "shipped")
            kinds = {e["kind"] for e in got["events"]}
            for kind in ("created", "claimed", "status:in_progress", "heartbeat", "mr", "status:review", "status:done"):
                self.assertIn(kind, kinds)

            listed = mcp.tool("kanban_list", include_closed=True)
            self.assertTrue(any(t["id"] == tid for t in listed))
            agents = mcp.tool("kanban_agents")
            self.assertTrue(any(a["name"] == "W1" for a in agents))

    def test_pause_path(self):
        with McpClient(self.dbpath) as mcp:
            t = mcp.tool("kanban_add", title="pausable via mcp")
            mcp.tool("kanban_claim", agent="W2", id=t["id"])
            paused = mcp.tool("kanban_pause", id=t["id"], agent="W2", until="+1h", note="429")
            self.assertEqual(paused["status"], "paused")
            self.assertIsNotNone(paused["paused_until"])
            self.assertEqual(paused["resume_hint"], "W2")

    def test_claim_next_returns_null_when_empty(self):
        with McpClient(self.dbpath) as mcp:
            self.assertIsNone(mcp.tool("kanban_claim", agent="W1", lane="standin"))


if __name__ == "__main__":
    unittest.main()

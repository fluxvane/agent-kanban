"""MCP tool results are minified JSON with whole-second timestamps; everything else is unchanged.

Only the MCP text changes: the DB, core, CLI `--json` and web API keep float timestamps and indent=2.
"""

import json
import unittest

from agent_kanban import core as k
from agent_kanban.client import mcp_server
from tests.helpers import McpClient, TempDBTestCase

TS_KEYS = mcp_server.TS_KEYS


def floor_timestamps(x):
    """Independent oracle: what an older (indented, float-timestamp) result looks like after integer-second rounding."""
    if isinstance(x, dict):
        return {key: int(v) if key in TS_KEYS and isinstance(v, float) else floor_timestamps(v) for key, v in x.items()}
    if isinstance(x, list):
        return [floor_timestamps(v) for v in x]
    return x


def raw_text(mcp, name, **args):
    res = mcp.request("tools/call", {"name": name, "arguments": args})["result"]
    assert not res.get("isError"), res
    return res["content"][0]["text"]


class TestWholeSeconds(unittest.TestCase):
    def test_only_known_timestamp_keys_are_rounded(self):
        out = mcp_server._whole_seconds(
            {
                "updated_at": 1790790624.9,
                "progress": {"pct": 1.5},
                "events": [{"ts": 1790790624.6, "message": "3.5"}, {"ts": None}],
                "priority": 2.0,
                "lease_expires_at": 1790790624.1,
                "ok": True,
            }
        )
        self.assertEqual(out["updated_at"], 1790790624)
        self.assertIs(type(out["updated_at"]), int)
        self.assertEqual(out["progress"], {"pct": 1.5})
        self.assertEqual(out["events"], [{"ts": 1790790624, "message": "3.5"}, {"ts": None}])
        self.assertEqual(out["priority"], 2.0)
        self.assertEqual(out["lease_expires_at"], 1790790624)
        self.assertIs(out["ok"], True)


class TestMcpWire(TempDBTestCase):
    def setUp(self):
        super().setUp()
        a = k.add_task("first", "some description", repo="r")
        k.claim("W1", task_id=a["id"])
        k.update(a["id"], "W1", status="in_progress", note="coding", mr="r!1")
        k.add_task("second", lane="owner")
        k.heartbeat("W1", a["id"], "alive")
        self.tid = a["id"]

    def test_results_are_minified(self):
        with McpClient(self.dbpath) as mcp:
            for name, args in [
                ("kanban_list", {}),
                ("kanban_list", {"full": True}),
                ("kanban_get", {"id": self.tid}),
                ("kanban_agents", {}),
                ("kanban_context", {}),
                ("kanban_heartbeat", {"agent": "W1"}),
            ]:
                text = raw_text(mcp, name, **args)
                self.assertEqual(text, json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":")), name)

    def test_parsed_results_equal_core_modulo_timestamp_rounding(self):
        expected = {
            "kanban_list": [k.compact_list_item(t) for t in k.list_tasks(board="default")],
            "kanban_get": k.get_task(self.tid, 30),
            "kanban_agents": [k.compact_agent(a) for a in k.agents(board="default") if not k.agent_is_idle(a)],
        }
        calls = {"kanban_list": {}, "kanban_get": {"id": self.tid}, "kanban_agents": {}}
        with McpClient(self.dbpath) as mcp:
            for name, want in expected.items():
                got = json.loads(raw_text(mcp, name, **calls[name]))
                self.assertEqual(got, json.loads(json.dumps(floor_timestamps(want))), name)

    def test_timestamps_are_integers_in_every_shape(self):
        def floats(x, path=""):
            if isinstance(x, dict):
                for key, v in x.items():
                    if key in TS_KEYS:
                        yield from ([] if v is None or type(v) is int else [(f"{path}.{key}", v)])
                    yield from floats(v, f"{path}.{key}")
            elif isinstance(x, list):
                for i, v in enumerate(x):
                    yield from floats(v, f"{path}[{i}]")

        with McpClient(self.dbpath) as mcp:
            results = [
                mcp.tool("kanban_list", full=True),
                mcp.tool("kanban_get", id=self.tid),
                mcp.tool("kanban_agents", full=True),
                mcp.tool("kanban_heartbeat", agent="W1"),
                mcp.tool("kanban_update", id=self.tid, agent="W1", note="n"),
                mcp.tool("kanban_pause", id=self.tid, agent="W1", until="+1h"),
            ]
        for r in results:
            self.assertEqual(list(floats(r)), [])
        self.assertIsInstance(results[3]["ts"], int)
        self.assertIsInstance(results[5]["paused_until"], int)

    def test_db_keeps_float_timestamps(self):
        with McpClient(self.dbpath) as mcp:
            mcp.tool("kanban_heartbeat", agent="W1")
        self.assertIsInstance(k.get_task(self.tid)["updated_at"], float)
        self.assertIn(".", k.dumps(k.get_task(self.tid)["events"][0]["ts"]))

    def test_error_text_unchanged(self):
        with McpClient(self.dbpath) as mcp:
            res = mcp.request("tools/call", {"name": "kanban_claim", "arguments": {"agent": "W9", "id": self.tid}})
        self.assertTrue(res["result"]["isError"])
        self.assertTrue(res["result"]["content"][0]["text"].startswith("error: "))


if __name__ == "__main__":
    unittest.main()

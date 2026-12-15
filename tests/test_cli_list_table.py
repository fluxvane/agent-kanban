"""`agent-kanban list --json --format table` is the MCP table form."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, TempDBTestCase


class TestCliListTable(TempDBTestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "agent_kanban", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )

    def setUp(self):
        super().setUp()
        a = k.add_task("alpha", repo="r", priority=1)["id"]
        k.add_task("beta", lane="owner", depends_on=[a])
        e = k.add_task("epic")["id"]
        k.add_task("child", parent_id=e)

    def test_table_matches_the_mcp_table(self):
        r = self._run("list", "--json", "--format", "table")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)  # minified, not indent=2 per cell
        cli = json.loads(r.stdout)
        with McpClient(self.dbpath) as mcp:
            mcp_table = mcp.tool("kanban_list", format="table")
        self.assertEqual(cli["columns"], mcp_table["columns"])
        self.assertIn("blocked_by", cli["columns"])
        self.assertIn("progress", cli["columns"])
        ts = cli["columns"].index("updated_at")
        strip = lambda rows: [[c for i, c in enumerate(row) if i != ts] for row in rows]  # noqa: E731
        self.assertEqual(strip(cli["rows"]), strip(mcp_table["rows"]))  # MCP rounds timestamps, the CLI keeps floats

    def test_default_json_is_still_a_list(self):
        r = self._run("list", "--json")
        self.assertIsInstance(json.loads(r.stdout), list)
        r = self._run("list", "--json", "--format", "json")
        self.assertEqual(json.loads(r.stdout), json.loads(self._run("list", "--json").stdout))

    def test_full_table(self):
        # A full list pages (#8050): both shapes are envelopes; the table is the `tasks` payload.
        r = self._run("list", "--json", "--full", "--format", "table")
        t = json.loads(r.stdout)
        full = json.loads(self._run("list", "--json", "--full").stdout)
        self.assertEqual(t["total"], full["total"])
        t = t["tasks"]
        self.assertEqual([dict(zip(t["columns"], row)) for row in t["rows"]], full["tasks"])

    def test_empty_board_keeps_columns(self):
        r = self._run("list", "--json", "--format", "table", "--lane", "nothing")
        t = json.loads(r.stdout)
        self.assertEqual(t["rows"], [])
        self.assertEqual(t["columns"][:3], ["id", "status", "priority"])

    def test_text_output_ignores_format(self):
        plain = self._run("list").stdout
        self.assertTrue(plain.startswith("#1"))
        self.assertEqual(self._run("list", "--format", "table").stdout, plain)

    def test_bad_format_is_rejected(self):
        r = self._run("list", "--json", "--format", "yaml")
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()

"""format=table with a `fields` projection: the columns are the projected fields, in the usual column order."""

import json
import os
import subprocess
import sys
import unittest

from agent_kanban import core as k
from tests.helpers import McpClient, McpToolError, TempDBTestCase


class TestCoreTable(unittest.TestCase):
    ITEM = {"id": 1, "status": "todo", "priority": 2, "lane": "worker", "title": "t", "updated_at": 1.0}

    def test_projected_items_without_the_standard_columns(self):
        out = k.list_table(k.project_fields([self.ITEM], ["id"]), False)
        self.assertEqual(out, {"columns": ["id"], "rows": [[1]]})

    def test_fields_name_the_columns_even_when_no_row_has_them(self):
        fields = ["title", " assignee", "id", "title", "description"]
        out = k.list_table(k.project_fields([self.ITEM], fields), False, fields)
        self.assertEqual(out, {"columns": ["id", "assignee", "title", "description"], "rows": [[1, "", "t", None]]})
        self.assertEqual(k.list_table([], False, ["title", "id"]), {"columns": ["id", "title"], "rows": []})
        self.assertEqual(k.list_table([], True, ["id"]), {"columns": ["id"], "rows": []})


class TestTableFields(TempDBTestCase):
    def setUp(self):
        super().setUp()
        a = k.add_task("alpha", "the description")["id"]
        k.add_task("beta", depends_on=[a])
        k.claim("W1", a)

    def both(self, fields, *flags, **args):
        """The same call over MCP and the CLI; asserts that they agree and returns the answer."""
        with McpClient(self.dbpath) as mcp:
            out = mcp.tool("kanban_list", format="table", fields=fields, **args)
        r = subprocess.run(
            [sys.executable, "-m", "agent_kanban", "list", "--json", "--format", "table", "--fields", fields, *flags],
            capture_output=True,
            text=True,
            env={**os.environ, "KANBAN_DATABASE_URL": self.dbpath},
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), out)
        return out

    def test_compact_bare(self):
        self.assertEqual(self.both("title,id"), {"columns": ["id", "title"], "rows": [[1, "alpha"], [2, "beta"]]})
        out = self.both("id,assignee,mrs,blocked_by")
        self.assertEqual(out["columns"], ["id", "assignee", "mrs", "blocked_by"])
        self.assertEqual(out["rows"], [[1, "W1", "", []], [2, "", "", [1]]])

    def test_compact_paged(self):
        out = self.both("title,id", "--limit", "1", limit=1)
        self.assertEqual((out["total"], out["tasks"]), (2, {"columns": ["id", "title"], "rows": [[1, "alpha"]]}))

    def test_full(self):
        out = self.both("lease_secs,title,id,ancestors", "--full", full=True)["tasks"]
        self.assertEqual(out["columns"], ["id", "title", "lease_secs", "ancestors"])
        self.assertEqual([row[:2] for row in out["rows"]], [[1, "alpha"], [2, "beta"]])
        out = self.both("description,id", "--full", "--with-description", full=True, with_description=True)["tasks"]
        self.assertEqual(out, {"columns": ["id", "description"], "rows": [[1, "the description"], [2, ""]]})

    def test_no_match_still_names_the_columns(self):
        self.assertEqual(
            self.both("title,id", "--lane", "owner", lane="owner"), {"columns": ["id", "title"], "rows": []}
        )

    def test_an_unknown_name_is_still_an_error(self):
        with McpClient(self.dbpath) as mcp, self.assertRaisesRegex(McpToolError, r"unknown field\(s\) nope"):
            mcp.tool("kanban_list", format="table", fields="id,nope")


if __name__ == "__main__":
    unittest.main()
